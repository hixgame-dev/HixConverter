# Hix Converter

A local desktop file converter for Windows, macOS and Linux. Add files, search for an output format, choose a destination, and convert. Original files are not overwritten. No account or cloud conversion service is required.
## Install CLI + MCP with one prompt

Copy this into Codex or Hermes on the computer where you want to use Hix Converter. No desktop app is needed.

```text
Install the Hix Converter CLI and MCP for me from https://github.com/hixgame-dev/HixConverter. Clone the official repository or reuse a clean checkout of it, detect the OS and CPU where you run, and use native 64-bit Python 3.11 or newer. From the repo root, run agent/install.py with codex or hermes (whichever client I am using), first with --plan and then without it. Run the CLI command printed by the installer with formats png, and verify that the local MCP exposes list_formats and convert_file. Report the result and tell me if I need to restart the client. Do not install the desktop app, use admin privileges, or overwrite unrelated settings.
```


## Download the desktop app

[Get Hix Converter v2.0.0](https://github.com/hixgame-dev/HixConverter/releases/tag/v2.0.0). Extract the entire archive, then run the application inside it.

| Platform | Package |
| --- | --- |
| Windows 10/11 x64 | `HixConverter-v2.0.0-windows-x64.zip` |
| macOS 14 or newer, Intel | `HixConverter-v2.0.0-macos-intel.zip` |
| macOS 14 or newer, Apple Silicon | `HixConverter-v2.0.0-macos-apple-silicon.zip` |
| Linux x86-64 desktop, Ubuntu 22.04 or compatible | `HixConverter-v2.0.0-linux-x64.tar.gz` |

Windows packages are not publisher-signed. macOS builds are ad hoc signed, not notarized. Verify the archive against `SHA256SUMS.txt` before opening. External tools are optional: FFmpeg enables audio/video, Pandoc and LibreOffice enable more document routes, ImageMagick broadens image support, and Tesseract enables OCR. Install only what you need through your operating system's usual package manager.

### Desktop installer for an agent

Copy this prompt into an agent running on the destination computer:

```text
install the Hix Converter desktop app from https://github.com/hixgame-dev/HixConverter. detect my native operating system and processor, run agent/install-desktop.py --plan, then install the matching release package. verify the GitHub asset checksum and do not replace an existing copy.
```

Use Python 3.14+ to run the installer; use `python3` on macOS/Linux or `py -3` on Windows. On Windows, run the desktop installer in native Windows rather than WSL.

## CLI and MCP

[Install the CLI, MCP, and skill for Codex or Hermes](agent/README.md). This is independent of the graphical app. You can ask in your own language, for example, “convert this subtitle to WebVTT and save it next to the original.” The agent only converts explicitly selected local files and does not upload them. The CLI and MCP expose a narrower set of local-file routes than the desktop app.

## Formats

Examples include HEIC/HEIF, WebP, PDF to images, local English/Turkish OCR, SRT/VTT/ASS/TTML, STL/OBJ/PLY/GLB/3MF geometry, CSV/Parquet/Feather/JSONL, MP4/MP3, and ZIP/TAR.ZST. 3D conversion does not copy textures, materials, or slicer profiles. The supported targets depend on both the input and installed conversion backends.

## Build from source

Use Python 3.14 with Tk. Create a virtual environment and install the listed dependencies using that environment's Python:

```sh
python -m pip install --prefer-binary -r requirements-desktop.txt -r requirements-build.txt
python prepare_desktop.py
python -m PyInstaller --noconfirm HixConverter.spec
```

Output is under `dist/`. Build natively on each target. Bundled OCR models are from [Tesseract tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast); their upstream license and third-party notices are included with the installed files.
