#!/usr/bin/env python3
"""Local, machine-readable command line for the Hix Converter agent tools."""
from __future__ import annotations

import argparse
import errno
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile

WORKER_TIMEOUT = 110
PROBE_TIMEOUT = 75
MAX_ARGUMENT = 4096
MAX_OUTPUTS = 512
_EXTENSION = re.compile(r"[a-z0-9][a-z0-9+_-]*(?:\.[a-z0-9][a-z0-9+_-]*){0,2}")
ENTRY = Path(__file__).resolve()


class RequestError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def failure(code: str, message: str) -> dict:
    return {"ok": False, "error": code, "message": message}


def extension(value: str) -> str:
    normalized = value.strip().lower().removeprefix(".")
    if len(normalized) > 32 or not _EXTENSION.fullmatch(normalized):
        raise RequestError("invalid_format", "Use a file extension such as png, mp4 or tar.gz.")
    return normalized


def local_path(value: str) -> Path:
    if not value or len(value) > MAX_ARGUMENT or any(x in value for x in "\0\r\n"):
        raise RequestError("invalid_path", "Provide one absolute path to a local file or folder.")
    # User-home paths are explicit without depending on the process's current directory.
    expanded = Path(os.path.expanduser(value)) if value.startswith("~/") else Path(value)
    if not expanded.is_absolute() or value.startswith(("//", "\\\\")):
        raise RequestError("invalid_path", "Provide one absolute path instead of a URL or relative path.")
    return expanded.resolve()


def worker_command(*args: str) -> list[str]:
    return [sys.executable, str(ENTRY), "_worker", *args]


def worker_env() -> dict[str, str]:
    # Conversion tools do not need model keys, service tokens or injected Python paths.
    allowed = {"HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PATH", "PATHEXT",
               "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES",
               "TMPDIR", "TMP", "TEMP", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
               "XDG_DATA_HOME"}
    return {key: value for key, value in os.environ.items() if key.upper() in allowed}


def process_options() -> dict:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def stop_tree(process, *, force: bool = False) -> None:
    if process.returncode is not None:
        return
    try:
        if os.name == "nt":
            taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/taskkill.exe"
            subprocess.run(
                [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False,
            )
            if process.returncode is None:
                process.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        try:
            process.kill()
        except OSError:
            pass


def worker_result(raw: str | bytes, status: int | None) -> dict:
    try:
        result = json.loads(raw)
    except (TypeError, ValueError, UnicodeError):
        return failure("invalid_result", "The local conversion process did not return a readable result.")
    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
        return failure("invalid_result", "The local conversion process returned an unexpected result.")
    if result["ok"] != (status == 0):
        return failure("invalid_result", "The local conversion process returned an inconsistent result.")
    return result


def _publish(source: Path, parent: Path) -> Path:
    """Publish a complete file without ever opening an existing destination for writing."""
    fallback = {errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.ENOSYS, errno.EMLINK}
    for n in range(10_000):
        name = source.name if n == 0 else f"{source.stem}-{n}{source.suffix}"
        target = parent / name
        try:
            os.link(source, target)
            return target
        except FileExistsError:
            continue
        except OSError as exc:
            if exc.errno not in fallback:
                raise
        # Filesystems that lack hard links can still reserve an unused name exclusively.
        try:
            output = target.open("xb")
        except FileExistsError:
            continue
        try:
            with output, source.open("rb") as input_file:
                shutil.copyfileobj(input_file, output, length=1024 * 1024)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return target
    raise RequestError("name_conflict", "Could not choose a free output name. Use another folder.")


def _convert(source_path: str, output_format: str, output_dir: str | None) -> dict:
    target = extension(output_format)
    source = local_path(source_path)
    if not source.is_file():
        raise RequestError("source_not_found", "The specified input is not a readable local file.")
    if source.stat().st_size == 0:
        raise RequestError("empty_source", "The input file is empty.")
    destination = local_path(output_dir) if output_dir is not None else source.parent
    if destination.exists() and not destination.is_dir():
        raise RequestError("invalid_output_folder", "The output path is not a folder.")
    import engine

    source_format = engine.full_ext(source)
    accepted = engine.targets_for(source_format, agent=True)
    if target not in accepted and engine.normalize(target) not in accepted:
        raise RequestError("unsupported_conversion", "The requested conversion is not available to the local agent. Check list_formats first.")
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".hixconverter-", dir=destination) as directory:
        stage = Path(directory).resolve()
        try:
            outputs = engine.convert(source, target, stage, agent=True)
        except engine.ConversionError:
            # Backend stderr can contain sensitive local paths or input text. Keep that private.
            raise RequestError("conversion_failed", "The conversion did not succeed. Check the source file and format in Hix Converter.") from None
        if not outputs or len(outputs) > MAX_OUTPUTS:
            raise RequestError("invalid_outputs", "The conversion returned no files or too many files.")
        staged = []
        for candidate in outputs:
            file = Path(candidate)
            resolved = file.resolve()
            if file.is_symlink() or resolved.parent != stage or not resolved.is_file() or resolved.stat().st_size == 0:
                raise RequestError("invalid_outputs", "The conversion produced an unexpected or empty output.")
            if resolved not in staged:
                staged.append(resolved)
        published = []
        try:
            for file in staged:
                published.append(_publish(file, destination))
        except BaseException:
            for file in published:
                file.unlink(missing_ok=True)
            raise
    return {"ok": True, "output_format": engine.normalize(target), "files": [str(path) for path in published]}


def run_worker(args: list[str]) -> dict:
    try:
        if len(args) == 2 and args[0] == "formats":
            fmt = extension(args[1])
            import engine

            return {
                "ok": True,
                "input_format": engine.normalize(fmt),
                "output_formats": engine.targets_for(fmt, agent=True),
            }
        if len(args) in (3, 4) and args[0] == "convert":
            return _convert(args[1], args[2], args[3] if len(args) == 4 else None)
        return failure("invalid_arguments", "Use formats or convert. Run hixconverter --help for details.")
    except RequestError as exc:
        return failure(exc.code, str(exc))
    except KeyboardInterrupt:
        return failure("cancelled", "The local operation was cancelled.")
    except (OSError, ValueError):
        return failure("local_io_error", "The local file or its output folder could not be accessed.")
    except Exception:
        return failure("local_failure", "The local conversion engine could not complete this request.")


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise RequestError("invalid_arguments", "Invalid command arguments. Run hixconverter --help.")


def invoke_worker(args: list[str], timeout: int) -> dict:
    with subprocess.Popen(
        worker_command(*args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, cwd=ENTRY.parent, env=worker_env(), **process_options(),
    ) as process:
        try:
            data, _ = process.communicate(timeout=timeout)
            return worker_result(data, process.returncode)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            stop_tree(process)
            try:
                process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                stop_tree(process, force=True)
                process.communicate()
            if isinstance(exc, KeyboardInterrupt):
                return failure("cancelled", "The local operation was cancelled.")
            return failure("timeout", "The local conversion did not finish before its time limit.")


def main(argv: list[str]) -> dict:
    if argv and argv[0] == "_worker":
        if os.name != "nt":
            def interrupt(_signum, _frame):
                raise KeyboardInterrupt
            signal.signal(signal.SIGTERM, interrupt)
        return run_worker(argv[1:])
    parser = Parser(description=__doc__, prog="hixconverter")
    kinds = parser.add_subparsers(dest="action", required=True)
    formats = kinds.add_parser("formats", help="List agent-compatible targets for one input extension.")
    formats.add_argument("input_extension")
    convert = kinds.add_parser("convert", help="Convert one explicitly selected local file.")
    convert.add_argument("source_path")
    convert.add_argument("output_format")
    convert.add_argument("--output-dir", help="Absolute output directory; default is beside the source.")
    try:
        args = parser.parse_args(argv)
        if args.action == "formats":
            return invoke_worker(["formats", extension(args.input_extension)], PROBE_TIMEOUT)
        values = ["convert", str(local_path(args.source_path)), extension(args.output_format)]
        if args.output_dir is not None:
            values.append(str(local_path(args.output_dir)))
        return invoke_worker(values, WORKER_TIMEOUT)
    except RequestError as exc:
        return failure(exc.code, str(exc))
    except (OSError, ValueError):
        return failure("local_io_error", "Could not start the local conversion tool.")


if __name__ == "__main__":
    response = main(sys.argv[1:])
    print(json.dumps(response, ensure_ascii=True))
    raise SystemExit(0 if response["ok"] else 1)
