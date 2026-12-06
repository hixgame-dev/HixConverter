"""Representative real-file tests for the new format families."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import wave
import zipfile

import engine as e
from PIL import Image, ImageDraw, ImageFont
import openpyxl
import pandas as pd
import pysubs2
import trimesh


class NewFormats(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hix-formats-")
        self.root = Path(self.temp.name)
        self.out = self.root / "out"

    def tearDown(self):
        self.temp.cleanup()

    def convert(self, src, dest):
        files = e.convert(src, dest, self.out, agent=True)
        self.assertTrue(all(f.is_file() and f.stat().st_size for f in files), files)
        return files[0]

    def test_heic_and_pdf_webp(self):
        picture = Image.new("RGB", (620, 200), "white")
        ImageDraw.Draw(picture).text((45, 61), "HELLO HIX CONVERTER", font=ImageFont.load_default(size=38), fill="black")
        png, pdf = self.root / "text.png", self.root / "scan.pdf"
        picture.save(png)
        picture.save(pdf)
        heic = self.convert(png, "heic")
        restored = self.convert(heic, "png")
        with Image.open(restored) as decoded:
            self.assertEqual(decoded.size, picture.size)
        webp = self.convert(pdf, "webp")
        with Image.open(webp) as decoded:
            self.assertEqual(decoded.format, "WEBP")
    @unittest.skipUnless(e._ocr_language(), "optional Tesseract language data unavailable")
    def test_image_and_pdf_ocr(self):
        picture = Image.new("RGB", (620, 200), "white")
        ImageDraw.Draw(picture).text((45, 61), "HELLO HIX CONVERTER", font=ImageFont.load_default(size=38), fill="black")
        png, pdf = self.root / "text.png", self.root / "scan.pdf"
        picture.save(png)
        picture.save(pdf)
        for path in (png, pdf):
            self.assertIn("HELLO", self.convert(path, "txt").read_text(encoding="utf-8").upper())

    def test_subtitle_timing_round_trip(self):
        path = self.root / "film.srt"
        path.write_text("1\n00:00:01,200 --> 00:00:03,400\nUnicode subtitles: Çağrı.\n\n", encoding="utf-8")
        for target in ("vtt", "ass", "ttml", "srt"):
            path = self.convert(path, target)
            line = pysubs2.load(str(path), encoding="utf-8").events[0]
            self.assertEqual((line.start, line.end), (1200, 3400))
            self.assertIn("Çağrı", line.plaintext)

    def test_geometry_3mf_and_glb(self):
        path = self.root / "piece.stl"
        trimesh.creation.box(extents=[2, 4, 8]).export(path)
        for target in ("3mf", "glb", "obj", "ply"):
            path = self.convert(path, target)
            model = trimesh.load_scene(path, allow_remote=False).to_mesh()
            self.assertTrue(all(abs(a-b) < 0.001 for a,b in zip(model.extents, [2,4,8])))
            self.assertEqual(len(model.faces), 12)

    def test_table_formats_and_literal_xlsx(self):
        src = self.root / "table.csv"
        src.write_text("name,value\nÇağrı,42\n", encoding="utf-8")
        pq = self.convert(src, "parquet")
        self.assertEqual(pd.read_parquet(pq).iloc[0]["name"], "Çağrı")
        feather = self.convert(pq, "feather")
        lines = self.convert(feather, "jsonl")
        self.assertEqual(json.loads(lines.read_text(encoding="utf-8").splitlines()[0]), {"name":"Çağrı","value":42})
        formula = self.root / "literal.csv"
        formula.write_text("a\n=1+2\n", encoding="utf-8")
        xlsx = self.convert(formula, "xlsx")
        book = openpyxl.load_workbook(xlsx, read_only=True)
        self.assertEqual(book.active["A2"].data_type, "s")
        book.close()

    def test_archive_zstd_and_no_overwrite(self):
        src = self.root / "archive.zip"
        with zipfile.ZipFile(src,"w") as z: z.writestr("folder/note.txt","preserved")
        original = src.read_bytes()
        zstd = self.convert(src, "tar.zst")
        new = self.convert(zstd, "zip")
        repeated = self.convert(src, "tar.zst")
        self.assertNotEqual(zstd, repeated)
        self.assertEqual(src.read_bytes(), original)
        with zipfile.ZipFile(new) as z: self.assertEqual(z.read("folder/note.txt"), b"preserved")

    @unittest.skipUnless(e.FFMPEG and e._exe("ffprobe"), "optional FFmpeg and FFprobe unavailable")
    def test_audiobook_and_ringtone(self):
        src = self.root / "sample.wav"
        with wave.open(str(src), "wb") as w:
            w.setparams((1,2,44100,0,"NONE","not compressed"))
            w.writeframes(b"\0\0" * 44000)
        ffprobe = e._exe("ffprobe")
        for target in ("m4b","m4r"):
            out = self.convert(src, target)
            result = subprocess.check_output([ffprobe,"-v","error","-show_entries","stream=codec_name","-of","csv=p=0",str(out)], text=True)
            self.assertIn("aac", result)
    @unittest.skipUnless(e.PANDOC, "optional Pandoc unavailable")
    def test_document(self):
        md = self.root / "text.md"
        md.write_text("# Hix Converter\n\nUnicode document: Çağrı.\n", encoding="utf-8")
        txt = self.convert(self.convert(md, "docx"), "txt")
        self.assertIn("Unicode document: Çağrı.", txt.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
