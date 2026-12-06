#!/usr/bin/env python3
"""Install the optional Hix Converter CLI, local MCP server, and agent skill."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import venv

REPO = Path(__file__).resolve().parent.parent
NAME = "hixconverter"
LABEL = "Hix Converter"
FILES = ("converter_cli.py", "converter_mcp.py", "engine.py", "requirements.txt")
SUPPORTED = {
    ("Windows", "x86_64"), ("Linux", "x86_64"),
    ("Darwin", "x86_64"), ("Darwin", "arm64"),
}
SMOKE_MCP = """
import asyncio, sys
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
async def check():
    params = StdioServerParameters(command=sys.executable, args=[sys.argv[1]])
    async with Client(stdio_client(params)) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
        if not {"list_formats", "convert_file"} <= names:
            raise RuntimeError("expected tools were not discovered")
asyncio.run(check())
"""


class InstallError(Exception):
    pass


def native_target() -> tuple[str, str, bool]:
    system = platform.system()
    raw = platform.machine().lower()
    arch = {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64"}.get(raw, raw)
    wsl = system == "Linux" and (
        bool(os.environ.get("WSL_DISTRO_NAME")) or "microsoft" in platform.release().lower()
    )
    if system == "Darwin" and arch == "x86_64":
        try:
            r = subprocess.run(["/usr/sbin/sysctl", "-in", "sysctl.proc_translated"],
                               capture_output=True, text=True, timeout=3, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
        else:
            if r.stdout.strip() == "1":
                raise InstallError("This Python runs through Rosetta. Use a native Apple Silicon Python and rerun.")
    if (system, arch) not in SUPPORTED or sys.maxsize <= (1 << 32):
        raise InstallError(f"No 64-bit agent installation for {system} {raw}.")
    return system, arch, wsl


def install_directory(system: str) -> Path:
    home = Path.home()
    if system == "Windows":
        return Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local") / LABEL / "agent"
    if system == "Darwin":
        return home / "Library/Application Support/HixConverter/agent"
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    if not data.is_absolute():
        data = home / ".local/share"
    return data / "hixconverter" / "agent"


def client_home(client: str) -> Path:
    home = Path.home()
    key = "CODEX_HOME" if client == "codex" else "HERMES_HOME"
    default = home / f".{client}"
    configured = os.environ.get(key)
    return Path(os.path.expanduser(configured)).resolve() if configured else default


def skill_file(client: str) -> Path:
    base = client_home(client) / "skills"
    if client == "hermes":
        base /= "media"
    return base / "hix-converter" / "SKILL.md"


def find_program(name: str) -> str | None:
    found = shutil.which(name)
    if found is not None:
        return found
    home = Path.home()
    extra = [home / ".local/bin"]
    if sys.platform == "darwin":
        extra += [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    if os.name == "nt":
        extra.append(Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local") / "Microsoft/WinGet/Links")
    for path in extra:
        found = shutil.which(name, path=str(path))
        if found is not None:
            return found
    return None


def run(args, **options) -> subprocess.CompletedProcess:
    argv = [str(arg) for arg in args]
    # Windows may interpret arguments to batch shims using cmd.exe. Reject
    # shell metacharacters rather than trying to reinterpret a local path.
    if os.name == "nt" and Path(argv[0]).suffix.lower() in (".cmd", ".bat"):
        if any(re.search(r"[%!&|^<>\r\n]", arg) for arg in argv):
            raise InstallError("Use a native agent executable rather than a batch shim with shell-special paths.")
    try:
        return subprocess.run(argv, timeout=options.pop("timeout", 40),
                              encoding="utf-8", errors="replace", **options)
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallError(f"{Path(argv[0]).name} did not finish successfully ({type(exc).__name__}).") from None


def copy_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".hix-", dir=path.parent, delete=False) as fh:
            tmp = Path(fh.name)
            fh.write(data)
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def install_skill(client: str) -> None:
    source = (REPO / "agent" / "SKILL.md").read_bytes()
    dest = skill_file(client)
    state = dest.with_name(".hix-managed-sha256")
    if dest.is_symlink() or state.is_symlink():
        print(f"Existing linked {client} skill left untouched.")
        return
    if dest.exists():
        if not dest.is_file():
            print(f"Existing {client} skill path left untouched.")
            return
        saved = dest.read_bytes()
        managed = state.is_file() and state.read_text(encoding="ascii").strip() == checksum(saved)
        if saved != source and not managed:
            print(f"Existing customized {client} skill left untouched: {dest}")
            return
    copy_atomic(dest, source)
    copy_atomic(state, (checksum(source) + "\n").encode("ascii"))


def python_path(dest: Path, system: str) -> Path:
    relative = "venv/Scripts/python.exe" if system == "Windows" else "venv/bin/python"
    return dest / relative


def codex_servers(bin_path: str) -> list[dict]:
    result = run([bin_path, "mcp", "list", "--json"], capture_output=True)
    if result.returncode != 0:
        raise InstallError("Could not inspect the Codex MCP list. Update or sign in to Codex first.")
    try:
        rows = json.loads(result.stdout)
    except ValueError:
        raise InstallError("Codex returned an unexpected MCP list; existing settings were not overwritten.") from None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise InstallError("Codex returned an unexpected MCP list; existing settings were not overwritten.")
    return rows


def same_registration(record, python: Path, entry: Path) -> bool:
    if not isinstance(record, dict):
        return False
    config = record.get("transport")
    if not isinstance(config, dict):
        config = record
    args = config.get("args")
    if not isinstance(args, list) or len(args) != 1 or record.get("enabled", True) is False:
        return False
    # Case-insensitive Windows paths compare correctly without inspecting arbitrary files.
    normalize_path = lambda value: os.path.normcase(os.path.normpath(str(value)))
    return (
        normalize_path(config.get("command", "")) == normalize_path(python)
        and normalize_path(args[0]) == normalize_path(entry)
    )


def codex_check(bin_path: str, python: Path, entry: Path) -> bool:
    rows = [row for row in codex_servers(bin_path) if row.get("name") == NAME]
    if not rows:
        return False
    if len(rows) == 1 and same_registration(rows[0], python, entry):
        return True
    raise InstallError("Codex already has a different or disabled hixconverter entry. It was left unchanged.")


def hermes_check(bin_path: str, python: Path, entry: Path) -> bool:
    # Ask Hermes to read the active profile. Inspect just the named matching
    # entry from its YAML only if we need to decide whether an upgrade is safe.
    result = run([bin_path, "mcp", "list"], capture_output=True)
    if result.returncode != 0:
        raise InstallError("Could not inspect Hermes MCP settings. Update or sign in to Hermes first.")
    listing = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    shown = re.search(r"(?m)^\s*[\u2502|*+-]?\s*hixconverter(?:\s|[:(])", listing) is not None
    config = client_home("hermes") / "config.yaml"
    if config.is_file():
        probe = """
import json, sys, yaml
from pathlib import Path
config = yaml.safe_load(Path(sys.argv[1]).read_text(encoding='utf-8'))
items = config.get('mcp_servers', {}) if isinstance(config, dict) else {}
item = items.get(sys.argv[2]) if isinstance(items, dict) else None
print(json.dumps({k: item[k] for k in ('command', 'args', 'enabled') if k in item}
                 if isinstance(item, dict) else (None if item is None else {})))
"""
        result = run([python, "-c", probe, config, NAME], capture_output=True)
        if result.returncode != 0:
            raise InstallError("Could not validate the existing Hermes profile; it was left unchanged.")
        try:
            existing = json.loads(result.stdout)
        except ValueError:
            raise InstallError("Could not validate the existing Hermes profile; it was left unchanged.") from None
        if existing is not None:
            if same_registration(existing, python, entry):
                return True
            raise InstallError("Hermes already has a different or disabled hixconverter entry. It was left unchanged.")
    if shown or re.search(r"\bhixconverter\b", listing, re.IGNORECASE):
        raise InstallError("Hermes reports an existing hixconverter entry in an unfamiliar profile. It was left unchanged.")
    return False


def verify_server(python: Path, entry: Path) -> None:
    result = run([python, "-c", SMOKE_MCP, entry], timeout=30, capture_output=True)
    if result.returncode != 0:
        raise InstallError("The local server did not expose list_formats and convert_file; agent registration was not attempted.")


def register(client: str, bin_path: str, python: Path, entry: Path) -> None:
    if client == "codex":
        if not codex_check(bin_path, python, entry):
            result = run([bin_path, "mcp", "add", NAME, "--", python, entry], capture_output=True)
            if result.returncode != 0 or not codex_check(bin_path, python, entry):
                raise InstallError("Codex MCP registration could not be verified.")
    else:
        if not hermes_check(bin_path, python, entry):
            # The official CLI may ask whether to enable the two tools. A
            # user who selected Hermes in the installer already opted in.
            result = run([bin_path, "mcp", "add", NAME, "--command", python, "--args", entry],
                         input="y\n", capture_output=True)
            if result.returncode != 0 or not hermes_check(bin_path, python, entry):
                raise InstallError("Hermes MCP registration could not be verified.")
        tested = run([bin_path, "mcp", "test", NAME], capture_output=True)
        if tested.returncode != 0:
            raise InstallError("Hermes registered the server, but its tool connection test failed.")
    install_skill(client)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", nargs="?", choices=("cli", "codex", "hermes", "both"), default="cli")
    parser.add_argument("--plan", "--dry-run", action="store_true",
                        help="Show platform, paths and prerequisites; do not install or edit anything.")
    opts = parser.parse_args()
    if sys.version_info < (3, 11):
        raise InstallError("Use Python 3.11 or newer.")
    system, arch, wsl = native_target()
    dest = install_directory(system)
    python = python_path(dest, system)
    entry = dest / "converter_mcp.py"
    cli = dest / "converter_cli.py"
    clients = ("codex", "hermes") if opts.client == "both" else (() if opts.client == "cli" else (opts.client,))
    executables = {key: find_program(key) for key in clients}
    if opts.plan:
        print(json.dumps({
            "os": system, "arch": arch, "wsl": wsl, "install_dir": str(dest),
            "cli_command": [str(python), str(cli)], "server_entry": str(entry),
            "clients": {client: {"command_found": bool(executables[client]), "skill": str(skill_file(client))}
                        for client in clients},
            "optional": {tool: bool(find_program(tool)) for tool in ("ffmpeg", "tesseract")},
        }, indent=2))
        return
    if any(not (REPO / name).is_file() for name in FILES) or not (REPO / "agent/SKILL.md").is_file():
        raise InstallError("Run this script from a complete HixConverter repository checkout.")
    missing = [client for client in clients if not executables[client]]
    if missing:
        raise InstallError("Required agent command not found: " + ", ".join(missing) + ". Install it in this same environment.")
    state = dest / ".hixconverter-agent"
    if dest.is_symlink() or state.is_symlink() or (dest.exists() and not state.is_file()):
        raise InstallError(f"An unfamiliar installation directory was left untouched: {dest}")
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not state.exists():
        copy_atomic(state, b"Hix Converter agent installation\n")
    if (dest / "venv").is_symlink():
        raise InstallError("The virtual environment is a symbolic link. It was left untouched.")
    if not python.is_file():
        try:
            venv.EnvBuilder(with_pip=True).create(dest / "venv")
        except (OSError, subprocess.SubprocessError):
            raise InstallError("Could not create the private virtual environment. Ensure Python venv and pip are available.") from None
    print("Installing Python dependencies in the private Hix Converter environment.", flush=True)
    run([python, "-m", "pip", "--disable-pip-version-check", "install", "--prefer-binary",
         "-r", REPO / "requirements.txt"], timeout=720, check=True)
    for name in FILES:
        copy_atomic(dest / name, (REPO / name).read_bytes())
    run([python, cli, "--help"], check=True, stdout=subprocess.DEVNULL)
    if clients:
        verify_server(python, entry)
        # Check both for conflicts before registering either.
        for client in clients:
            if client == "codex":
                codex_check(executables[client], python, entry)
            else:
                hermes_check(executables[client], python, entry)
        for client in clients:
            register(client, executables[client], python, entry)
    print(f"Installed {LABEL} agent tools for {system} {arch}" + (" (WSL)." if wsl else "."))
    print("CLI command arguments:", json.dumps([str(python), str(cli)]))
    if clients:
        print("Restart your agent session to use the connected tools.")


if __name__ == "__main__":
    try:
        main()
    except (InstallError, OSError, ValueError) as exc:
        raise SystemExit(f"Installation not completed: {exc}") from None
