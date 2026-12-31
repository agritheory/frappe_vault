# Copyright (c) 2025, AgriTheory and contributors
# For license information, please see license.txt

"""OpenBao binary discovery and installation for install hooks and bench commands."""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

# Pinned so that a new OpenBao release cannot change what gets installed.
# When bumping, copy the hashes from the checksums.txt asset of the release.
OPENBAO_VERSION = "2.7.4"
OPENBAO_SHA256 = {
	"amd64": "07da74902ea02b35acf06dd5e446e02fd8dd982f82ca06a0ae6c4e27a38d0cd4",
	"arm64": "983ce6e4c9bc431d2f8767f72286bb4989859c3526ecc30c529d2c36a7c098b8",
}
MACHINE_TO_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}

BAO_INSTALL_PATH = "/usr/local/bin/bao"

FILE_STORAGE_REMOVED_IN = (2, 7, 0)


def check_openbao_installed() -> bool:
	"""Return True when the bao binary exists or OpenBao responds on the default port."""
	if shutil.which("bao") is not None:
		return True
	for candidate in ("/usr/local/bin/bao", "/usr/bin/bao", "/opt/openbao/bin/bao"):
		if os.path.isfile(candidate):
			return True
	try:
		import frappe

		vault_url = frappe.conf.get("vault_url", "http://localhost:8200")
		with urllib.request.urlopen(f"{vault_url}/v1/sys/health", timeout=2) as response:
			return response.status in (200, 429, 472, 473, 501, 503)
	except Exception:
		return False


def ensure_bao_binary(*, required: bool = True) -> str | None:
	"""Return the path to bao, downloading from GitHub releases when absent."""
	bao = shutil.which("bao")
	if not bao:
		for candidate in ("/usr/local/bin/bao", "/usr/bin/bao", "/opt/openbao/bin/bao"):
			if os.path.isfile(candidate):
				bao = candidate
				break

	if bao:
		return bao

	print(f"'bao' not found. Downloading OpenBao {OPENBAO_VERSION} from GitHub releases...")
	try:
		install_bao_binary()
	except Exception as error:
		message = f"Could not install OpenBao automatically: {error}"
		if required:
			raise RuntimeError(message) from error
		print(message)
		print("Install manually: https://openbao.org/docs/install")
		return None

	print(f"OpenBao {OPENBAO_VERSION} installed to {BAO_INSTALL_PATH}.")
	return BAO_INSTALL_PATH


def get_release_arch() -> str:
	"""Return the architecture name OpenBao uses in its release assets."""
	if sys.platform != "linux":
		raise RuntimeError(f"automatic install only supports Linux, not {sys.platform}")
	machine = platform.machine().lower()
	if machine not in MACHINE_TO_ARCH:
		raise RuntimeError(f"no pinned OpenBao build for architecture {machine}")
	return MACHINE_TO_ARCH[machine]


def install_bao_binary() -> None:
	"""Download the pinned release, verify its checksum and install the bao binary."""
	arch = get_release_arch()
	tar_name = f"openbao_{OPENBAO_VERSION}_linux_{arch}.tar.gz"
	url = f"https://github.com/openbao/openbao/releases/download/v{OPENBAO_VERSION}/{tar_name}"

	with tempfile.TemporaryDirectory(prefix="openbao-") as work_dir:
		tar_path = os.path.join(work_dir, tar_name)
		print(f"Downloading {tar_name} ...")
		with urllib.request.urlopen(url, timeout=60) as response, open(tar_path, "wb") as target:
			shutil.copyfileobj(response, target)

		verify_sha256(tar_path, OPENBAO_SHA256[arch])

		binary_path = os.path.join(work_dir, "bao")
		with tarfile.open(tar_path, "r:gz") as archive:
			source = archive.extractfile("bao")
			if source is None:
				raise RuntimeError(f"'bao' is not a regular file in {tar_name}")
			with source, open(binary_path, "wb") as target:
				shutil.copyfileobj(source, target)

		subprocess.run(["sudo", "install", "-m", "0755", binary_path, BAO_INSTALL_PATH], check=True)


def verify_sha256(path: str, expected: str) -> None:
	digest = hashlib.sha256()
	with open(path, "rb") as f:
		for chunk in iter(lambda: f.read(1024 * 1024), b""):
			digest.update(chunk)
	if digest.hexdigest() != expected:
		raise RuntimeError(
			f"checksum mismatch for {os.path.basename(path)}: "
			f"expected {expected}, got {digest.hexdigest()}"
		)


def get_bao_version(bao_bin: str) -> tuple[int, ...] | None:
	"""Return the version of a bao binary as (major, minor, patch), or None if unknown."""
	try:
		result = subprocess.run([bao_bin, "version"], capture_output=True, text=True, timeout=10)
	except (OSError, subprocess.SubprocessError):
		return None
	match = re.search(r"OpenBao v(\d+)\.(\d+)\.(\d+)", result.stdout)
	return tuple(int(part) for part in match.groups()) if match else None


def uses_unsupported_file_storage(bao_bin: str, config_path: str) -> bool:
	"""Return True when the config uses "file" storage and this bao version no longer has it."""
	with open(config_path) as f:
		if not re.search(r'^\s*storage\s+"file"', f.read(), flags=re.MULTILINE):
			return False
	version = get_bao_version(bao_bin)
	return version is not None and version >= FILE_STORAGE_REMOVED_IN
