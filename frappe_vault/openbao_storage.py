# Copyright (c) 2026, AgriTheory and contributors
# For license information, please see license.txt

"""Migrate an OpenBao instance from "file" storage, removed in OpenBao 2.7, to Raft."""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import tempfile
from datetime import datetime

from frappe_vault.openbao_binary import get_bao_version

RAFT_NODE_ID = "frappe-vault-1"

# "bao operator migrate" can still read "file" storage in 2.7, but not from 2.8.0 on.
FILE_MIGRATION_REMOVED_IN = (2, 8, 0)

# Written by "bao operator init". An interrupted init can leave only some of them.
INITIALIZED_FILES = ("_keyring", "_seal-config")

FILE_STORAGE_BLOCK = re.compile(r'^[ \t]*storage\s+"file"\s*\{([^}]*)\}', flags=re.MULTILINE)
LISTENER_ADDRESS = re.compile(
	r'^[ \t]*listener\s+"tcp"\s*\{[^}]*?^[ \t]*address\s*=\s*"([^"]+)"', flags=re.MULTILINE
)


class StorageMigrationError(Exception):
	pass


def uses_file_storage(config: str) -> bool:
	return bool(FILE_STORAGE_BLOCK.search(config))


def get_file_storage_path(config: str) -> str:
	block = FILE_STORAGE_BLOCK.search(config)
	path = (
		re.search(r'^\s*path\s*=\s*"([^"]+)"', block.group(1), flags=re.MULTILINE) if block else None
	)
	if not path or not os.path.isabs(path.group(1)):
		raise StorageMigrationError('could not find an absolute path in the storage "file" block')
	return os.path.normpath(path.group(1))


def get_listener_address(config: str) -> tuple[str, int]:
	match = LISTENER_ADDRESS.search(config)
	host, _, port = (match.group(1) if match else "127.0.0.1:8200").rpartition(":")
	if not host or not port.isdigit():
		raise StorageMigrationError("could not read the listener address")
	return host.strip("[]"), int(port)


def is_listening(host: str, port: int) -> bool:
	try:
		with socket.create_connection((host, port), timeout=2):
			return True
	except OSError:
		return False


def build_raft_config(config: str, data_path: str, cluster_port: int) -> str:
	"""Return the config with Raft storage, leaving everything else as it is."""
	raft_block = f'storage "raft" {{\n  path    = "{data_path}"\n  node_id = "{RAFT_NODE_ID}"\n}}'
	config = FILE_STORAGE_BLOCK.sub(lambda match: raft_block, config, count=1)
	if not re.search(r"^[ \t]*cluster_addr\s*=", config, flags=re.MULTILINE):
		config = f'{config.rstrip()}\n\ncluster_addr = "http://127.0.0.1:{cluster_port}"\n'
	return config


def run_operator_migrate(bao_bin: str, source: str, target: str, work_dir: str, port: int) -> None:
	migrate_config = os.path.join(work_dir, "migrate.hcl")
	with open(migrate_config, "w") as f:
		f.write(
			f'storage_source "file" {{\n  path = "{source}"\n}}\n\n'
			f'storage_destination "raft" {{\n  path    = "{target}"\n  node_id = "{RAFT_NODE_ID}"\n}}\n\n'
			f'cluster_addr = "http://127.0.0.1:{port}"\n'
		)
	result = subprocess.run(
		[bao_bin, "operator", "migrate", f"-config={migrate_config}"], capture_output=True, text=True
	)
	if result.returncode != 0:
		output = (result.stderr or result.stdout).strip()
		raise StorageMigrationError(f"'bao operator migrate' failed:\n{output}")


def migrate_file_storage_to_raft(bao_bin: str, config_path: str) -> tuple[str, str]:
	"""
	Move the data of a stopped OpenBao from "file" to Raft storage and update its config.

	The migration works on a copy. The original data and config are only renamed, once
	it has succeeded, and are kept as backups.

	Returns:
	    The paths of the config backup and the data backup
	"""
	with open(config_path) as f:
		config = f.read()

	data_path = get_file_storage_path(config)
	if not os.path.isdir(data_path):
		raise StorageMigrationError(f"data directory not found: {data_path}")
	# Migrating a store that was never initialized creates a Raft cluster that cannot be initialized.
	if not all(os.path.isfile(os.path.join(data_path, "core", name)) for name in INITIALIZED_FILES):
		raise StorageMigrationError(
			f"{data_path} was never fully initialized, so there are no secrets to migrate. "
			"Run 'bench setup-openbao --reset' to delete it and start again"
		)

	version = get_bao_version(bao_bin)
	if version is None:
		raise StorageMigrationError(f"could not determine the version of {bao_bin}")
	if version >= FILE_MIGRATION_REMOVED_IN:
		raise StorageMigrationError(
			'OpenBao 2.8 and later cannot read "file" storage. Run this command with OpenBao 2.7'
		)

	host, port = get_listener_address(config)
	if is_listening(host, port):
		raise StorageMigrationError(
			f"something is listening on {host}:{port}. Stop OpenBao first: stop 'bench start' or run "
			"'sudo supervisorctl stop openbao', then check with 'pgrep -af \"bao server\"'"
		)

	timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
	config_backup = f"{config_path}.{timestamp}.bak"
	data_backup = f"{data_path}-file.{timestamp}.bak"

	# Next to the data, so that the final renames stay on one filesystem. Mode is 0700.
	with tempfile.TemporaryDirectory(
		prefix="openbao-migrate-", dir=os.path.dirname(data_path)
	) as work_dir:
		source = os.path.join(work_dir, "source")
		target = os.path.join(work_dir, "target")
		shutil.copytree(data_path, source)
		os.mkdir(target, mode=0o700)
		run_operator_migrate(bao_bin, source, target, work_dir, port + 1)

		new_config = f"{config_path}.new"
		try:
			# The config can contain the seal key, so keep the backup private.
			shutil.copy2(config_path, config_backup)
			os.chmod(config_backup, 0o600)
			shutil.copy2(config_path, new_config)
			with open(new_config, "w") as f:
				f.write(build_raft_config(config, data_path, port + 1))

			os.rename(data_path, data_backup)
			os.rename(target, data_path)
			os.replace(new_config, config_path)
		except OSError:
			if os.path.exists(data_backup):
				if os.path.exists(data_path):
					os.rename(data_path, target)
				os.rename(data_backup, data_path)
			for leftover in (new_config, config_backup):
				if os.path.exists(leftover):
					os.remove(leftover)
			raise

	return config_backup, data_backup
