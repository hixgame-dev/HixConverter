---
name: hix-converter
description: Convert an explicitly selected local file to another format, or check which outputs are available for one file extension. Use for natural-language conversion requests in any language, including lowercase, accents, abbreviations and informal phrasing.
---

# Hix Converter

Recognize intent, not keywords: “bunu webp'ye çevir”, “şu srt'yi vtt yap”, “convert this to mp3”, “wandle diese datei in png um”, and “convierte esto a csv” are examples, not a language list. Reply in the user's language. Preserve the exact case of file names and paths.

1. Use the explicit absolute local source path or a provided attachment you can access as a local file. Never scan folders, download a URL, or infer a sensitive file from vague wording. Clarify if the target or file is ambiguous.
2. Prefer the local Hix Converter MCP. If the user wants possible formats or the requested conversion is uncertain, call `list_formats` with the source extension, preserving compound extensions such as `tar.gz`. Call `convert_file` with `source_path`, `output_format`, and `authorized: true` only for a conversion the user actually requested or approved. Pass `output_dir` only when the user selected a different folder; the default is beside the source.
3. If MCP is unavailable, use the Python executable and `converter_cli.py` paths displayed by the local installer (`python agent/install.py cli --plan`). If the checkout is no longer present, the install directory is `~/Library/Application Support/HixConverter/agent` on macOS, `$XDG_DATA_HOME/hixconverter/agent` (default `~/.local/share/hixconverter/agent`) on Linux, or `%LOCALAPPDATA%\Hix Converter\agent` on Windows. Use `venv/bin/python` on macOS/Linux or `venv\Scripts\python.exe` on Windows, then `converter_cli.py` from that same install directory. Pass arguments `formats png` or `convert '/absolute/input.png' webp --output-dir '/absolute/output'` after the script path. Use an argument array or safe quoting for the current shell. Omit the folder option when saving beside the source.
4. Use the tool's verified `files` array to report results. Do not claim success based on an attempted conversion. Existing files and originals are not overwritten; a collision receives a new name. If the format is unavailable to the agent, explain the result without falling back to an unrestricted tool. Do not upload files elsewhere unless requested.
