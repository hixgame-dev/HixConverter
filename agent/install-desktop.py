#!/usr/bin/env python3
"""Select, verify and install the native HixConverter desktop release."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

REPO = "hixgame-dev/HixConverter"
TAG = "v2.0.0"
LIMIT = 500 * 1024 * 1024
ASSETS = {
    ("Windows", "x86_64"): ("windows-x64.zip", "Hix Converter/Hix Converter.exe"),
    ("Linux", "x86_64"): ("linux-x64.tar.gz", "Hix Converter/Hix Converter"),
    ("Darwin", "x86_64"): ("macos-intel.zip", "Hix Converter.app"),
    ("Darwin", "arm64"): ("macos-apple-silicon.zip", "Hix Converter.app"),
}


def select():
    system = platform.system()
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    if system == "Darwin" and arch == "x86_64":
        # A translated Python process still runs on an Apple Silicon host.
        result = subprocess.run(["/usr/sbin/sysctl", "-n", "hw.optional.arm64"],
                                capture_output=True, text=True, check=False)
        if result.returncode == 0 and result.stdout.strip() == "1":
            arch = "arm64"
    if system == "Linux" and "microsoft" in platform.release().lower():
        raise ValueError("For the Windows desktop app, run this installer in native Windows PowerShell, not WSL.")
    if sys.maxsize <= 2**32 or (system, arch) not in ASSETS:
        raise ValueError(f"No graphical package for {system} {machine}. See the CLI/MCP guide for other options.")
    suffix, launcher = ASSETS[(system, arch)]
    home = Path.home()
    if system == "Darwin":
        parent = home / "Applications/HixConverter-desktop"
    elif system == "Windows":
        parent = Path(os.getenv("LOCALAPPDATA") or home / "AppData/Local") / "HixConverter/desktop"
    else:
        parent = home / ".local/share/HixConverter/desktop"
    return system, arch, f"HixConverter-{TAG}-{suffix}", launcher, parent


@contextlib.contextmanager
def open_url(url):
    # Use the system TLS trust store when curl is available (notably with Python.org macOS builds).
    curl = shutil.which("curl.exe" if os.name == "nt" else "curl")
    if not curl:
        request = urllib.request.Request(url, headers={"User-Agent": "HixConverter-GUI-installer"})
        with urllib.request.urlopen(request, timeout=45) as response:
            yield response
        return
    cmd = [curl, "--fail", "--silent", "--show-error", "--location", "--max-time", "120",
           "--proto", "=https", "--proto-redir", "=https", "--user-agent",
           "HixConverter-GUI-installer", "--", url]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as process:
        try:
            yield process.stdout
        except BaseException:
            if process.poll() is None: process.kill()
            raise
        if process.wait() != 0:
            raise OSError("HTTPS request failed using the system certificate store.")


def verify_download(name, archive):
    with open_url(f"https://api.github.com/repos/{REPO}/releases/tags/{TAG}") as response:
        release = json.loads(response.read(1024 * 1024))
    rows = [a for a in release.get("assets", []) if a.get("name") == name]
    if len(rows) != 1:
        raise ValueError(f"Release {TAG} does not contain this desktop build: {name}")
    asset = rows[0]
    expected = asset.get("digest") or ""
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", expected):
        raise ValueError("GitHub did not publish a SHA-256 digest for this asset.")
    if not 0 < asset["size"] <= LIMIT:
        raise ValueError("Unexpected asset size.")
    digest = hashlib.sha256()
    remaining = asset["size"]
    with open_url(f"https://github.com/{REPO}/releases/download/{TAG}/{name}") as response, archive.open("wb") as out:
        for block in iter(lambda: response.read(1024 * 1024), b""):
            remaining -= len(block)
            if remaining < 0: raise ValueError("Asset exceeded its published size.")
            digest.update(block)
            out.write(block)
    if remaining or f"sha256:{digest.hexdigest()}" != expected:
        raise ValueError("The downloaded asset failed SHA-256 verification.")


def extract(system, archive, out):
    out.mkdir()
    if system == "Darwin":
        # The verified release uses ditto to preserve macOS app symlinks and metadata.
        subprocess.run(["/usr/bin/ditto", "-x", "-k", str(archive), str(out)], check=True)
    elif system == "Windows":
        with zipfile.ZipFile(archive) as z:
            root = out.resolve()
            for name in z.namelist():
                if not (out / name).resolve().is_relative_to(root):
                    raise ValueError("Unexpected archive path.")
            z.extractall(out)
    else:
        if not hasattr(tarfile, "data_filter"):
            raise ValueError("Use an up-to-date Python 3.11+ with tar extraction security filters.")
        with tarfile.open(archive, "r:gz") as z:
            z.extractall(out, filter="data")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--plan", action="store_true", help="Show the matching package without downloading or changing files.")
    args = p.parse_args()
    system, arch, name, launcher, parent = select()
    dest = parent / TAG
    if args.plan:
        print(json.dumps({"os": system, "arch": arch, "asset": name, "launcher": str(dest / launcher)}))
        return
    if (dest / launcher).exists():
        print(f"Already installed: {dest / launcher}")
        return
    if dest.exists():
        raise ValueError(f"An existing folder was left unchanged: {dest}")
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".hix-install-", dir=parent) as tmp:
        archive = Path(tmp) / name
        verify_download(name, archive)
        unpacked = Path(tmp) / "unpacked"
        extract(system, archive, unpacked)
        if not (unpacked / launcher).exists():
            raise ValueError("The archive does not contain the expected application.")
        unpacked.rename(dest)
    print(f"Installed desktop application: {dest / launcher}")
    print("Optional conversion backends are listed in the README.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"Desktop installation not completed: {exc}", file=sys.stderr)
        sys.exit(1)
