# Use Hix Converter from an agent

The optional local CLI and MCP run on **Windows x64**, **Intel and Apple Silicon macOS**, and **Linux x86-64**. A Windows agent running in WSL installs the Linux variant. This is separate from the desktop app: it does not replace or launch the graphical app.

## Install

You need 64-bit Python 3.11+ and the Codex or Hermes command available in the same environment where your agent runs. Give the agent this prompt:

```text
install hix converter from https://github.com/hixgame-dev/HixConverter for this agent. check the native operating system and cpu architecture and read agent/README.md. use that system's python launcher to run agent/install.py --plan with this client, then install and verify list_formats and convert_file. keep existing desktop apps and unrelated agent settings unchanged.
```

Alternatively, clone the repository and run the installer from its root:

| Shell | Preview with no writes | Install for Codex |
| --- | --- | --- |
| Windows PowerShell | `py -3 agent/install.py codex --plan` | `py -3 agent/install.py codex` |
| macOS / Linux | `python3 agent/install.py codex --plan` | `python3 agent/install.py codex` |

Replace `codex` with `hermes`, `both`, or `cli` for a standalone CLI. The installer picks the native layout, creates a private virtual environment, installs Python dependencies, and checks the server's tools over stdio before adding it with the client's own MCP command. Managed skills can be updated; custom copies and conflicting MCP entries are left alone. No admin, background service, or listening port is required. In WSL, use the Linux Python and agent CLI, not Windows PowerShell.

FFmpeg is optional for audio/video. Tesseract is optional for OCR, and installed language packs determine which text it can recognize. Install these separately through your platform's package manager if you want those routes, then restart the agent. Examples: Homebrew `brew install ffmpeg tesseract`; Debian/Ubuntu `apt install ffmpeg tesseract-ocr` with the required admin approval; Windows WinGet can install FFmpeg with `winget install --exact --id Gyan.FFmpeg`. On Linux, install the matching Python venv package if your system Python does not include it. No optional system packages are installed silently.

## Try it

Start a new session after installing. Use the agent's MCP tool list, for example `/mcp` in Codex or `hermes mcp test hixconverter` in a Hermes terminal. Try:

- “convert this local png to webp”
- “bu srt dosyasını vtt yap”
- “which formats are available for a tar.gz archive?”

The server exposes `list_formats` for one extension and `convert_file` for a specific authorized local file. It does not fetch URLs or scan folders. Conversion routes that require less constrained desktop-only helpers are not exposed to agents. Output files are new; inputs and existing destinations are not overwritten. If you don't specify a folder, the output is saved beside the input.

For the CLI, use the two paths printed under `cli_command` (the environment's Python executable and `converter_cli.py`), followed by `formats png` or `convert '/absolute/file.png' webp --output-dir '/absolute/output'`. In PowerShell, invoke a quoted executable with `&`. The CLI returns one JSON result with an `ok` field and, on a successful conversion, the new `files`.

For a conflict with an existing Hix Converter MCP entry, the installer does not overwrite it. Leave it in place or review and deliberately remove the old entry with `codex mcp remove hixconverter` or `hermes mcp remove hixconverter` before running setup again. These commands remove the client registration only; they do not delete your environment, skill, or files.

Official client setup references: [Codex MCP](https://learn.chatgpt.com/docs/extend/mcp), [Hermes MCP](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp).
