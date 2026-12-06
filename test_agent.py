"""Integration smoke test for the local CLI and MCP via real subprocesses."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image


HERE = Path(__file__).resolve().parent
CLI = HERE / "converter_cli.py"
MCP = HERE / "converter_mcp.py"


def run_cli(*args: str) -> tuple[int, dict]:
    result = subprocess.run(
        [sys.executable, str(CLI), *args],
        capture_output=True, text=True, timeout=120, check=False,
    )
    return result.returncode, json.loads(result.stdout)


def payload(result) -> dict:
    if result.structured_content:
        return result.structured_content
    return json.loads(result.content[0].text)


class LocalCLITests(unittest.TestCase):
    def test_formats_preserve_compound_extension(self):
        status, result = run_cli("formats", ".TAR.GZ")
        self.assertEqual(status, 0, result)
        self.assertEqual(result["input_format"], "tar.gz")
        self.assertIn("zip", result["output_formats"])

    def test_rejects_remote_and_relative_paths(self):
        for src in ("https://example.com/sample.png", "relative.png"):
            status, result = run_cli("convert", src, "webp")
            self.assertNotEqual(status, 0, result)
            self.assertEqual(result["error"], "invalid_path")

    def test_real_conversion_never_overwrites(self):
        with tempfile.TemporaryDirectory(prefix="hix-agent-smoke-") as tmp:
            base = Path(tmp)
            original = base / "Sample Çağrı.png"
            occupied = base / "Sample Çağrı.webp"
            Image.new("RGB", (9, 7), "purple").save(original)
            old = original.read_bytes()
            occupied.write_bytes(b"existing destination")
            status, result = run_cli("convert", str(original), "WEBP")
            self.assertEqual(status, 0, result)
            output = Path(result["files"][0])
            self.assertNotEqual(output, occupied)
            self.assertEqual(occupied.read_bytes(), b"existing destination")
            self.assertEqual(original.read_bytes(), old)
            with Image.open(output) as image:
                self.assertEqual((image.format, image.size), ("WEBP", (9, 7)))
            self.assertFalse(list(base.glob(".hixconverter-*")))


class LocalMCPTests(unittest.TestCase):
    def test_real_stdio_discovery_permissions_and_conversion(self):
        async def test():
            config = StdioServerParameters(command=sys.executable, args=[str(MCP)])
            async with Client(stdio_client(config)) as client:
                found = {x.name for x in (await client.list_tools()).tools}
                self.assertEqual(found, {"list_formats", "convert_file"})
                profile = payload(await client.call_tool(
                    "list_formats", {"input_extension": "png"},
                ))
                self.assertTrue(profile["ok"], profile)
                self.assertIn("webp", profile["output_formats"])
                with tempfile.TemporaryDirectory(prefix="hix-mcp-smoke-") as tmp:
                    base = Path(tmp)
                    original = base / "input.png"
                    output_dir = base / "explicit output"
                    Image.new("RGB", (8, 6), "blue").save(original)
                    inputs = {
                        "source_path": str(original), "output_format": "webp",
                        "output_dir": str(output_dir), "authorized": False,
                    }
                    denied = payload(await client.call_tool("convert_file", inputs))
                    self.assertEqual(denied["error"], "authorization_required")
                    self.assertFalse(output_dir.exists())
                    strict = await client.call_tool("convert_file", {**inputs, "authorized": "yes"})
                    self.assertTrue(strict.is_error)
                    result = payload(await client.call_tool("convert_file", {**inputs, "authorized": True}))
                    self.assertTrue(result["ok"], result)
                    path = Path(result["files"][0])
                    self.assertEqual(path.parent, output_dir.resolve())
                    with Image.open(path) as image:
                        self.assertEqual((image.format, image.size), ("WEBP", (8, 6)))
        asyncio.run(test())


if __name__ == "__main__":
    unittest.main()
