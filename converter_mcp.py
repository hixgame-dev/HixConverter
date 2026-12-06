#!/usr/bin/env python3
"""Local stdio MCP adapter for Hix Converter. It does not expose a network port."""
from __future__ import annotations

import asyncio
import os
import signal
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field, StrictBool

from converter_cli import (
    ENTRY,
    MAX_ARGUMENT,
    PROBE_TIMEOUT,
    WORKER_TIMEOUT,
    RequestError,
    extension,
    failure,
    local_path,
    process_options,
    stop_tree,
    worker_command,
    worker_env,
    worker_result,
)

server = MCPServer(
    "hixconverter",
    version="2.0.0",
    instructions=(
        "Accept file-conversion requests in the user's language. Use list_formats for a single extension when unsure. "
        "Invoke convert_file only for a local file expressly identified by the user and a requested conversion. "
        "Set authorized to true only when the user authorized that conversion; never scan directories or fetch URLs. "
        "If successful, report the returned file paths. Conversions create new files and never overwrite the original. "
        "When an output folder is not provided, new files are saved beside the input."
    ),
)
busy = asyncio.Lock()
active: set[asyncio.subprocess.Process] = set()

InputExtension = Annotated[str, Field(min_length=1, max_length=64, description="One file extension, e.g. PNG, srt, or tar.gz.")]
AbsoluteFile = Annotated[str, Field(min_length=1, max_length=MAX_ARGUMENT, description="The selected file's absolute local path.")]
AbsoluteDirectory = Annotated[str, Field(min_length=1, max_length=MAX_ARGUMENT, description="An optional output folder explicitly selected by the user.")]
Authorization = Annotated[StrictBool, Field(description="True only if the user authorized converting this explicitly selected file.")]


async def _stop(process) -> None:
    if process.returncode is None:
        stop_tree(process)
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except asyncio.TimeoutError:
            stop_tree(process, force=True)
            await process.wait()


async def invoke(args: list[str], timeout: int) -> dict:
    if busy.locked():
        return failure("busy", "Another conversion is still running in this agent session.")
    async with busy:
        try:
            process = await asyncio.create_subprocess_exec(
                *worker_command(*args),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, cwd=ENTRY.parent, env=worker_env(), **process_options(),
            )
        except OSError:
            return failure("local_io_error", "Could not start the local conversion engine.")
        active.add(process)
        try:
            raw, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
            return worker_result(raw, process.returncode)
        except asyncio.TimeoutError:
            return failure("timeout", "The local conversion did not finish before its time limit.")
        finally:
            try:
                if process.returncode is None:
                    await asyncio.shield(_stop(process))
            finally:
                active.discard(process)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def list_formats(input_extension: InputExtension) -> dict:
    """List agent-compatible targets for one extension. Does not inspect or scan files."""
    try:
        fmt = extension(input_extension)
    except RequestError as exc:
        return failure(exc.code, str(exc))
    return await invoke(["formats", fmt], PROBE_TIMEOUT)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def convert_file(
    source_path: AbsoluteFile, output_format: InputExtension, authorized: Authorization,
    output_dir: AbsoluteDirectory | None = None,
) -> dict:
    """Convert an explicitly selected local file into a new file. Returns verified output paths."""
    if authorized is not True:
        return failure("authorization_required", "Ask the user before converting this file.")
    try:
        args = ["convert", str(local_path(source_path)), extension(output_format)]
        if output_dir is not None:
            args.append(str(local_path(output_dir)))
    except RequestError as exc:
        return failure(exc.code, str(exc))
    except (OSError, ValueError):
        return failure("invalid_path", "The local path could not be resolved.")
    return await invoke(args, WORKER_TIMEOUT)


def terminate(_signum, _frame):
    for process in tuple(active):
        stop_tree(process)
    raise SystemExit(0)


if __name__ == "__main__":
    if os.name != "nt":
        signal.signal(signal.SIGTERM, terminate)
    server.run(transport="stdio")
