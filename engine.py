"""Hix Converter’s local conversion engine.

Backends advertise capabilities; output formats are checked with small sample
conversions where possible. The results are cached until the tools change.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from contextlib import closing

# ---------------------------------------------------------------------------
# Optional dependencies
# ---------------------------------------------------------------------------
def _try(name):
    try:
        return __import__(name)
    except Exception:
        return None


# Importing PIL can succeed even if the compiled Image extension cannot load.
# For example, a native extension may target the wrong CPU architecture.
# Disable just this backend when an optional dependency is broken.
Image = None
PIL_ERROR = None
try:
    from PIL import Image
    PIL = Image
except Exception as _exc:                     # ImportError, OSError, dlopen...
    PIL = None
    PIL_ERROR = str(_exc).split("\n")[0][:180]

pypdf = _try("pypdf")
fitz = _try("fitz")
pandas = _try("pandas")
yaml = _try("yaml")
pdfium = _try("pypdfium2")
pysubs2 = _try("pysubs2")
trimesh = _try("trimesh")
pillow_heif = _try("pillow_heif")
if pillow_heif and PIL:
    pillow_heif.register_heif_opener()


try:
    import tomllib
except ImportError:
    tomllib = None


def _configured_dirs() -> list[Path]:
    """Known executable directories beyond a shell's PATH."""
    home = Path.home()
    if sys.platform == "darwin":
        return [Path("/opt/homebrew/bin"), Path("/usr/local/bin"), Path("/opt/local/bin"),
                Path("/Applications/LibreOffice.app/Contents/MacOS"),
                home / "Applications/LibreOffice.app/Contents/MacOS", home / ".local/bin"]
    if os.name == "nt":
        dirs = []
        if local := os.environ.get("LOCALAPPDATA"):
            local_root = Path(local)
            dirs.extend((local_root / "Microsoft/WinGet/Links", local_root / "Pandoc"))
            # Accept only known package roots and well-known binary subdirectories.
            package_root = local_root / "Microsoft/WinGet/Packages"
            for pattern in ("Gyan.FFmpeg_*", "BtbN.FFmpeg.*", "UB-Mannheim.TesseractOCR_*",
                            "ImageMagick.ImageMagick_*", "JohnMacFarlane.Pandoc_*"):
                for package in sorted(package_root.glob(pattern)):
                    dirs.extend((package, package / "bin"))
                    dirs.extend(root / "bin" for root in sorted(package.glob("ffmpeg-*")))
        if program_files := os.environ.get("ProgramFiles"):
            program_root = Path(program_files)
            dirs.extend((program_root / "LibreOffice/program", program_root / "Tesseract-OCR",
                         program_root / "Pandoc", program_root / "ffmpeg/bin"))
            dirs.extend(sorted(program_root.glob("ImageMagick-*")))
        return dirs
    return [home / ".local/bin", Path("/usr/local/bin"), Path("/usr/bin"),
            Path("/snap/bin"), Path("/bin")]


def _exe(name: str) -> str | None:
    """Locate a real executable on a trusted installation path (never in the CWD)."""
    path = os.pathsep.join(entry for entry in os.environ.get("PATH", "").split(os.pathsep)
                           if entry and Path(entry).is_absolute())
    filename = f"{name}.exe" if os.name == "nt" else name
    candidates = [*(Path(part) for part in path.split(os.pathsep) if part), *_configured_dirs()]
    # Windows also has convert.exe, a disk utility rather than ImageMagick.
    if os.name == "nt" and name == "convert":
        return None
    for root in candidates:
        if not root.is_absolute():
            continue
        candidate = root / filename
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _ensure_path() -> None:
    """Make platform tool locations visible to selected backend subprocesses."""
    cur = [entry for entry in os.environ.get("PATH", "").split(os.pathsep)
           if entry and Path(entry).is_absolute()]
    extra = [str(root) for root in _configured_dirs() if root.is_absolute() and root.is_dir()]
    os.environ["PATH"] = os.pathsep.join(dict.fromkeys(cur + extra))


_ensure_path()


FFMPEG = _exe("ffmpeg")
PANDOC = _exe("pandoc")
SOFFICE = _exe("soffice") or _exe("libreoffice")
MAGICK = _exe("magick") or _exe("convert")
PDFTOPPM = _exe("pdftoppm")
PDFTOTEXT = _exe("pdftotext")
TESSERACT = _exe("tesseract")


class ConversionError(Exception):
    """Conversion error suitable for display."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
ARCHIVE_COMPOUND = ("tar.gz", "tar.bz2", "tar.xz", "tar.zst")


def full_ext(path: Path) -> str:
    """Recognize compound extensions such as .tar.gz."""
    name = path.name.lower()
    for c in ARCHIVE_COMPOUND:
        if name.endswith("." + c):
            return c
    return path.suffix.lower().lstrip(".")


ALIASES = {"jpeg": "jpg", "tif": "tiff", "htm": "html", "tgz": "tar.gz",
           "tbz2": "tar.bz2", "txz": "tar.xz", "yml": "yaml", "mpeg": "mpg",
           "ndjson": "jsonl", "sami": "smi", "dfxp": "ttml", "tzst": "tar.zst"}


def normalize(ext: str) -> str:
    e = ext.lower().lstrip(".")
    return ALIASES.get(e, e)


def unique(path: Path) -> Path:
    if not os.path.lexists(path):
        return path
    i = 1
    while True:
        suffix = "." + full_ext(path) if full_ext(path) else ""
        stem = path.name[:-len(suffix)] if suffix else path.name
        cand = path.parent / f"{stem}-{i}{suffix}"
        if not os.path.lexists(cand):
            return cand
        i += 1


def _run_subprocess(*args, **kwargs):
    """Do not create a console window for each format probe on Windows."""
    if os.name == "nt":
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    return subprocess.run(*args, **kwargs)


def run(cmd: list[str], timeout: int = 900) -> None:
    try:
        p = _run_subprocess(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise ConversionError(f"'{cmd[0]}' was not found.")
    except subprocess.TimeoutExpired:
        raise ConversionError("The operation timed out.")
    if p.returncode != 0:
        lines = [l for l in (p.stderr or "").strip().splitlines() if l.strip()]
        raise ConversionError((lines[-1] if lines else "unknown error")[:180])


def _version(exe: str | None) -> str:
    if not exe:
        return "-"
    try:
        out = _run_subprocess([exe, "-version"], capture_output=True, text=True, timeout=10)
        return (out.stdout or out.stderr).splitlines()[0][:60]
    except Exception:
        return "?"


# ---------------------------------------------------------------------------
# Capability cache
# ---------------------------------------------------------------------------
def _cache_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Caches"
    else:
        path = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        base = path if path.is_absolute() else Path.home() / ".cache"
    d = base / "hix-converter-en"
    d.mkdir(parents=True, exist_ok=True)
    return d / "capabilities.json"


def _fingerprint() -> str:
    parts = [
        "engine-v2.0.1", sys.version.split()[0],
        getattr(PIL, "__version__", "-") if PIL else "-",
        _version(FFMPEG), _version(PANDOC), _version(SOFFICE), _version(MAGICK),
        "pandas" if pandas else "-", "pypdf" if pypdf else "-",
        "fitz" if fitz else "-", "poppler" if PDFTOPPM else "-",
        *(getattr(mod, "__version__", type(mod).__name__) if mod else "-"
          for mod in (pdfium, pysubs2, trimesh, pillow_heif, _try("networkx"), _try("pyarrow"))),
    ]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


_CACHE: dict | None = None


def _load_cache() -> dict:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    fp = _fingerprint()
    try:
        data = json.loads(_cache_path().read_text())
        if data.get("fingerprint") == fp:
            _CACHE = data
            return _CACHE
    except Exception:
        pass
    _CACHE = {"fingerprint": fp}
    return _CACHE


def _save_cache() -> None:
    try:
        path = _cache_path()
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as f:
            json.dump(_CACHE, f, indent=1)
        os.replace(f.name, path)
    except Exception:
        pass


def cached(key: str, compute):
    """Get a cached probe result or compute and store it."""
    c = _load_cache()
    if key not in c:
        c[key] = compute()
        _save_cache()
    return c[key]


def clear_cache() -> None:
    global _CACHE
    _CACHE = None
    try:
        _cache_path().unlink()
    except FileNotFoundError:
        pass


# ===========================================================================
# Backends
# ===========================================================================
@dataclass
class Backend:
    name: str
    priority: int = 50
    _reads: set = field(default_factory=set)
    _writes: set = field(default_factory=set)

    def available(self) -> bool:
        return bool(self._reads and self._writes)

    def reads(self) -> set[str]:
        return self._reads

    def writes(self) -> set[str]:
        return self._writes

    def targets(self, ext: str) -> set[str]:
        """Meaningful targets for a source extension; subclasses may narrow them."""
        return self._writes

    def convert(self, src: Path, target: str, outdir: Path, progress=None) -> list[Path]:
        raise NotImplementedError


# --------------------------------------------------------------- images
class ImageBackend(Backend):
    """Pillow output formats are verified with an in-memory test."""

    def __init__(self):
        super().__init__("Pillow (images)", priority=30)
        if not PIL:
            return
        Image.init()
        exts = Image.registered_extensions()
        # Leave MPG, FLI and FLC video to FFmpeg.
        self._reads = {normalize(e) for e, f in exts.items() if f in Image.OPEN} - {"mpg", "mpeg", "fli", "flc"}
        self._writes = set(cached("pillow_writes", self._probe_writes))

    @staticmethod
    def _probe_writes() -> list[str]:
        Image.init()
        exts = Image.registered_extensions()
        good = []
        for ext, fmt in exts.items():
            for mode, color in (("RGB", "red"), ("RGBA", (255, 0, 0, 128)), ("L", 128)):
                try:
                    Image.new(mode, (8, 8), color).save(io.BytesIO(), fmt)
                    good.append(normalize(ext))
                    break
                except Exception:
                    continue
        return sorted(set(good))

    def convert(self, src, target, outdir, progress=None):
        with Image.open(src) as im:
            frames = getattr(im, "n_frames", 1)
            # Use a white background for formats without transparency.
            if target in ("jpg", "bmp", "pdf", "eps", "ps") and im.mode in ("RGBA", "LA", "P"):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                im = bg
            elif im.mode == "P":
                im = im.convert("RGB")

            out = unique(outdir / f"{src.stem}.{target}")
            fmt = Image.registered_extensions()["." + _pil_ext(target)]
            kw = {}
            if fmt == "JPEG":
                kw = {"quality": 92, "optimize": True}
                if im.mode != "RGB":
                    im = im.convert("RGB")
            elif fmt == "WEBP":
                kw = {"quality": 92}
            elif fmt == "PDF":
                kw = {"resolution": 150}
                im = im.convert("RGB")
            # Preserve multiple frames when the target supports them.
            if frames > 1 and target in ("gif", "webp", "apng", "tiff"):
                kw["save_all"] = True
            try:
                im.save(out, fmt, **kw)
            except (OSError, ValueError) as exc:
                # Retry after converting to RGB when a target rejects the image mode.
                if im.mode != "RGB":
                    try:
                        kw.pop("save_all", None)
                        im.convert("RGB").save(out, fmt, **kw)
                        return [out]
                    except Exception as exc2:
                        raise ConversionError(str(exc2)[:150])
                raise ConversionError(str(exc)[:150])
        return [out]


def _pil_ext(target: str) -> str:
    """Translate normalized extensions to Pillow's spelling."""
    back = {"jpg": "jpg", "tiff": "tiff"}
    return back.get(target, target)


# ------------------------------------------------------------ audio and video
_A_PROFILE = {
    "mp3": ["-vn", "-c:a", "libmp3lame", "-b:a", "192k"],
    "wav": ["-vn", "-c:a", "pcm_s16le"],
    "ogg": ["-vn", "-c:a", "libvorbis", "-q:a", "5"],
    "oga": ["-vn", "-c:a", "libvorbis", "-q:a", "5"],
    "opus": ["-vn", "-c:a", "libopus", "-b:a", "128k"],
    "flac": ["-vn", "-c:a", "flac"],
    "m4a": ["-vn", "-c:a", "aac", "-b:a", "192k"],
    "m4b": ["-vn", "-c:a", "aac", "-b:a", "128k", "-f", "ipod"],
    "m4r": ["-vn", "-c:a", "aac", "-b:a", "192k", "-f", "ipod"],
    "aac": ["-vn", "-c:a", "aac", "-b:a", "192k"],
    "wma": ["-vn", "-c:a", "wmav2", "-b:a", "192k"],
    "aiff": ["-vn", "-c:a", "pcm_s16be"],
    "au": ["-vn", "-c:a", "pcm_s16be"],
    "ac3": ["-vn", "-c:a", "ac3", "-b:a", "192k"],
    "mp2": ["-vn", "-c:a", "mp2", "-b:a", "192k"],
    "mka": ["-vn", "-c:a", "libmp3lame", "-b:a", "192k"],
    "caf": ["-vn", "-c:a", "pcm_s16be"],
    "w64": ["-vn", "-c:a", "pcm_s16le"],
    "voc": ["-vn", "-c:a", "pcm_u8"],
    "spx": ["-vn", "-c:a", "libspeex"],
    "tta": ["-vn", "-c:a", "tta"],
    "wv": ["-vn", "-c:a", "wavpack"],
}
_V_PROFILE = {
    "mp4": ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k"],
    "mkv": ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k"],
    "mov": ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k"],
    "m4v": ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k"],
    "f4v": ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k"],
    "ts":  ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k"],
    "m2ts": ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "ac3"],
    "avi": ["-c:v", "mpeg4", "-qscale:v", "4", "-c:a", "libmp3lame", "-b:a", "192k"],
    "flv": ["-c:v", "flv1", "-qscale:v", "4", "-c:a", "libmp3lame", "-ar", "44100", "-b:a", "128k"],
    "wmv": ["-c:v", "wmv2", "-qscale:v", "4", "-c:a", "wmav2", "-b:a", "128k"],
    "asf": ["-c:v", "wmv2", "-qscale:v", "4", "-c:a", "wmav2", "-b:a", "128k"],
    "webm": ["-c:v", "libvpx-vp9", "-crf", "34", "-b:v", "0", "-c:a", "libopus"],
    "ogv": ["-c:v", "libtheora", "-qscale:v", "6", "-c:a", "libvorbis", "-q:a", "4"],
    "mpg": ["-c:v", "mpeg1video", "-r", "25", "-pix_fmt", "yuv420p", "-c:a", "mp2", "-b:a", "192k"],
    "vob": ["-c:v", "mpeg2video", "-r", "25", "-pix_fmt", "yuv420p", "-c:a", "mp2", "-b:a", "192k"],
    "3gp": ["-c:v", "h263", "-s", "352x288", "-c:a", "aac", "-ar", "8000", "-b:a", "12.2k"],
    "swf": ["-c:v", "flv1", "-qscale:v", "6", "-c:a", "libmp3lame", "-ar", "44100"],
    "gif": ["-vf", "fps=12,scale='min(480,iw)':-2:flags=lanczos", "-loop", "0"],
    "mxf": ["-c:v", "mpeg2video", "-r", "25", "-pix_fmt", "yuv422p", "-c:a", "pcm_s16le", "-ar", "48000"],
    "m2v": ["-an", "-c:v", "mpeg2video", "-r", "25", "-pix_fmt", "yuv420p", "-f", "mpeg2video"],
    "nut": ["-c:v", "ffv1", "-c:a", "pcm_s16le"],
}


class MediaBackend(Backend):
    """Probe FFmpeg targets using the same profiles used for actual conversions."""

    def __init__(self):
        super().__init__("FFmpeg (audio/video)", priority=40)
        if not FFMPEG:
            return
        self.audio_out = set(cached("ffmpeg_audio_v2", lambda: self._probe(_A_PROFILE, "a")))
        self.video_out = set(cached("ffmpeg_video_v2", lambda: self._probe(_V_PROFILE, "v")))
        self.audio_in = set(_A_PROFILE) | {"opus", "oga", "ra", "m4b", "amr", "3ga"}
        self.video_in = set(_V_PROFILE) | {"mpeg", "mts", "divx", "rm", "mxf", "dv", "y4m"}
        self._reads = self.audio_in | self.video_in
        self._writes = self.audio_out | self.video_out

    @staticmethod
    def _probe(profiles: dict, kind: str) -> list[str]:
        """Accept profiles that successfully produce a small test file."""
        good = []
        with tempfile.TemporaryDirectory() as tmp:
            for ext, args in profiles.items():
                out = Path(tmp) / f"t.{ext}"
                cmd = [FFMPEG, "-y", "-v", "error"]
                if kind == "a":
                    cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=0.3"]
                else:
                    cmd += ["-f", "lavfi", "-i", "testsrc=duration=0.4:size=352x288:rate=25",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4", "-shortest"]
                cmd += args + [str(out)]
                try:
                    p = _run_subprocess(cmd, capture_output=True, timeout=60)
                    if p.returncode == 0 and out.exists() and out.stat().st_size > 0:
                        good.append(ext)
                except Exception:
                    pass
        return sorted(good)

    def targets(self, src_ext: str) -> set[str]:
        """Audio can be extracted from video, but audio does not create video."""
        if src_ext in self.video_in:
            return self.video_out | self.audio_out
        if src_ext in self.audio_in:
            return self.audio_out
        return set()

    def convert(self, src, target, outdir, progress=None):
        out = unique(outdir / f"{src.stem}.{target}")
        args = _V_PROFILE.get(target) if target in self.video_out else _A_PROFILE.get(target)
        if args is None:
            raise ConversionError(f"No profile is configured for '{target}'.")
        run([FFMPEG, "-nostdin", "-y", "-v", "error", "-protocol_whitelist", "file,pipe", "-i", str(src), *args, str(out)])
        if not out.exists() or out.stat().st_size == 0:
            raise ConversionError("No output was produced.")
        if progress:
            progress(1.0)
        return [out]


# ------------------------------------------------------------------- PDF
class PdfBackend(Backend):
    def __init__(self):
        super().__init__("PDF (PyMuPDF/poppler/pypdf)", priority=35)
        if not (fitz or pdfium or PDFTOPPM or pypdf or PDFTOTEXT):
            return
        self._reads = {"pdf"}
        w = set()
        if fitz or pdfium or PDFTOPPM:
            w |= {"png", "jpg", "tiff", "ppm"}
        if pdfium and PIL:
            w.add("webp")
        if pypdf or PDFTOTEXT:
            w.add("txt")
        self._writes = w

    def convert(self, src, target, outdir, progress=None):
        if target == "txt":
            return [self._to_text(src, outdir)]
        return self._to_images(src, target, outdir, progress)

    @staticmethod
    def _to_text(src, outdir):
        out = unique(outdir / f"{src.stem}.txt")
        if pypdf:
            r = pypdf.PdfReader(str(src))
            out.write_text("\n\n".join((p.extract_text() or "") for p in r.pages), encoding="utf-8")
        else:
            run([PDFTOTEXT, str(src), str(out)])
        if not out.read_text(encoding="utf-8", errors="replace").strip():
            out.unlink(missing_ok=True)
            raise ConversionError("The PDF has no text layer; OCR will be tried if available.")
        return out

    @staticmethod
    def _to_images(src, target, outdir, progress):
        made = []
        if pdfium and PIL:
            with pdfium.PdfDocument(src) as doc:
                if not len(doc) or len(doc) > 100: raise ConversionError("The PDF page limit is 100.")
                for i, page in enumerate(doc):
                    with closing(page):
                        w, h = page.get_size()
                        scale = 150 / 72
                        if w * h * scale * scale > 50_000_000: raise ConversionError("The PDF page is too large.")
                        with closing(page.render(scale=scale)) as bitmap:
                            name = f"{src.stem}-page{i+1}" if len(doc) > 1 else src.stem
                            out = unique(outdir / f"{name}.{target}")
                            bitmap.to_pil().convert("RGB").save(out)
                            made.append(out)
                    if progress: progress((i+1)/len(doc))
            return made
        if fitz:
            doc = fitz.open(str(src))
            total = len(doc)
            for i, page in enumerate(doc):
                pix = page.get_pixmap(dpi=150)
                sfx = f"-page{i+1}" if total > 1 else ""
                out = unique(outdir / f"{src.stem}{sfx}.{target}")
                if target in ("png", "ppm"):
                    pix.save(out)
                else:
                    pix.pil_save(out, quality=92)
                made.append(out)
                if progress:
                    progress((i + 1) / total)
            doc.close()
            return made

        if not PDFTOPPM:
            raise ConversionError("PDF rasterization requires PDFium, PyMuPDF, or Poppler.")
        flag = {"png": "-png", "jpg": "-jpeg", "tiff": "-tiff", "ppm": None}[target]
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [PDFTOPPM, "-r", "150"]
            if flag:
                cmd.append(flag)
            cmd += [str(src), str(Path(tmp) / "s")]
            run(cmd)
            pages = sorted(Path(tmp).glob("s*"))
            if not pages:
                raise ConversionError("Could not render the PDF pages.")
            multi = len(pages) > 1
            for i, page in enumerate(pages):
                sfx = f"-page{i+1}" if multi else ""
                out = unique(outdir / f"{src.stem}{sfx}.{target}")
                shutil.move(str(page), out)
                made.append(out)
                if progress:
                    progress((i + 1) / len(pages))
        return made


# ------------------------------------------------------- documents (Pandoc)
_PANDOC_EXT = {
    "markdown": "md", "gfm": "md", "commonmark": "md", "html": "html", "html5": "html",
    "latex": "tex", "docx": "docx", "odt": "odt", "epub": "epub", "epub3": "epub",
    "rst": "rst", "org": "org", "rtf": "rtf", "plain": "txt", "asciidoc": "adoc",
    "mediawiki": "wiki", "textile": "textile", "man": "man", "ipynb": "ipynb",
    "typst": "typ", "texinfo": "texi", "docbook": "dbk", "opml": "opml",
    "fb2": "fb2", "jira": "jira", "muse": "muse", "pptx": "pptx", "icml": "icml",
    "tei": "tei", "xwiki": "xwiki", "zimwiki": "zim", "dokuwiki": "dokuwiki",
    "csv": "csv", "tsv": "tsv", "bibtex": "bib", "biblatex": "bib",
}


class PandocBackend(Backend):
    """Pandoc reports its supported input and output formats."""

    def __init__(self):
        super().__init__("Pandoc (documents/markup)", priority=50)
        if not PANDOC:
            return
        ins = cached("pandoc_in", lambda: self._list("--list-input-formats"))
        outs = cached("pandoc_out", lambda: self._list("--list-output-formats"))
        self._reads = {_PANDOC_EXT[f] for f in ins if f in _PANDOC_EXT}
        self._writes = {_PANDOC_EXT[f] for f in outs if f in _PANDOC_EXT}
        self._writes -= {"csv", "tsv"}          # Pandoc only reads these formats.
        # PDF output needs a working PDF toolchain, so test it first.
        if cached("pandoc_pdf", self._probe_pdf):
            self._writes.add("pdf")

    @staticmethod
    def _list(flag: str) -> list[str]:
        try:
            out = _run_subprocess([PANDOC, flag], capture_output=True, text=True, timeout=20)
            return out.stdout.split()
        except Exception:
            return []

    @staticmethod
    def _probe_pdf() -> bool:
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "a.md", Path(tmp) / "a.pdf"
            src.write_text("# t\n\nx\n")
            try:
                p = _run_subprocess([PANDOC, str(src), "-o", str(out)],
                                   capture_output=True, timeout=90)
                return p.returncode == 0 and out.exists() and out.stat().st_size > 0
            except Exception:
                return False

    def convert(self, src, target, outdir, progress=None, *, safe=False):
        if safe and full_ext(src) in {"docx", "odt", "epub"}:
            with zipfile.ZipFile(src) as z:
                _zip_check(z, Path(tempfile.gettempdir()))
        out = unique(outdir / f"{src.stem}.{target}")
        cmd = [PANDOC, *(["--sandbox"] if safe else []), str(src), "-o", str(out)]
        if target in ("epub", "pdf", "docx", "odt"):
            cmd.insert(1, "--standalone")
        run(cmd, timeout=300)
        if not out.exists():
            raise ConversionError("Pandoc did not produce output.")
        return [out]


# ------------------------------------------------ office documents (LibreOffice)
_OFFICE_IN = {"doc", "docx", "odt", "rtf", "xls", "xlsx", "ods", "csv",
              "ppt", "pptx", "odp", "txt", "html", "fodt"}
_OFFICE_OUT = {"pdf", "docx", "odt", "rtf", "txt", "html",
               "xlsx", "ods", "csv", "pptx", "odp", "doc"}

# Convert within each office document class, or to PDF.
_OFFICE_CLASS = {
    "text":   ({"doc", "docx", "odt", "rtf", "txt", "html", "fodt"},
               {"pdf", "docx", "odt", "rtf", "txt", "html", "doc"}),
    "sheet":  ({"xls", "xlsx", "ods", "csv"},
               {"pdf", "xlsx", "ods", "csv", "html"}),
    "slides": ({"ppt", "pptx", "odp"},
               {"pdf", "pptx", "odp"}),
}


class OfficeBackend(Backend):
    """LibreOffice handles office documents and PDF output."""

    def __init__(self):
        super().__init__("LibreOffice (office)", priority=60)
        if not SOFFICE:
            return
        self._reads = set(_OFFICE_IN)
        self._writes = set(_OFFICE_OUT)

    def targets(self, ext: str) -> set[str]:
        for srcs, outs in _OFFICE_CLASS.values():
            if ext in srcs:
                return outs - {ext}
        return set()

    def convert(self, src, target, outdir, progress=None):
        # Stage output in a temporary folder to avoid overwriting existing files.
        with tempfile.TemporaryDirectory() as tmp:
            run([SOFFICE, "--headless", "--norestore", "--convert-to", target,
                 str(src), "--outdir", tmp], timeout=300)
            made = list(Path(tmp).glob(f"*.{target}"))
            if not made:
                raise ConversionError("LibreOffice did not produce output.")
            out = unique(outdir / made[0].name)
            shutil.move(str(made[0]), out)
        return [out]


# ------------------------------------------------------- tables (pandas)
class TableBackend(Backend):
    """pandas handles spreadsheets and tabular data."""

    def __init__(self):
        super().__init__("pandas (tables)", priority=20)
        if not pandas:
            return
        self._reads = set(cached("table_reads", lambda: self._probe()[0]))
        self._writes = set(cached("table_writes", lambda: self._probe()[1]))

    @staticmethod
    def _probe():
        import pandas as pd
        df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
        reads, writes = [], []
        with tempfile.TemporaryDirectory() as tmp:
            for ext in ("csv", "tsv", "json", "jsonl", "xlsx", "ods", "html", "parquet", "feather", "md", "xls"):
                p = Path(tmp) / f"t.{ext}"
                try:
                    TableBackend._write(df, p, ext)
                    if p.exists() and p.stat().st_size > 0:
                        writes.append(ext)
                except Exception:
                    continue
                if ext == "md":
                    continue
                try:
                    TableBackend._read(p, ext)
                    reads.append(ext)
                except Exception:
                    pass
        return sorted(reads), sorted(writes)

    @staticmethod
    def _read(p: Path, ext: str):
        import pandas as pd
        if ext == "csv":
            return pd.read_csv(p)
        if ext == "tsv":
            return pd.read_csv(p, sep="\t")
        if ext == "json":
            return pd.read_json(p)
        if ext in ("xlsx", "xls"):
            return pd.read_excel(p)
        if ext == "ods":
            return pd.read_excel(p, engine="odf")
        if ext == "html":
            return pd.read_html(p)[0]
        if ext == "parquet":
            return pd.read_parquet(p)
        if ext == "feather":
            return pd.read_feather(p)
        if ext == "jsonl":
            return pd.read_json(p, lines=True)
        raise ConversionError(f"Could not read .{ext}.")

    @staticmethod
    def _write(df, p: Path, ext: str):
        if ext == "csv":
            df.to_csv(p, index=False)
        elif ext == "tsv":
            df.to_csv(p, sep="\t", index=False)
        elif ext == "json":
            df.to_json(p, orient="records", force_ascii=False, indent=2)
        elif ext == "xlsx":
            import pandas as pd
            with pd.ExcelWriter(p, engine="openpyxl") as writer:
                df.to_excel(writer, index=False)
                for sheet in writer.book.worksheets:
                    for row in sheet.iter_rows():
                        for cell in row:
                            if cell.data_type == "f": cell.data_type = "s"
        elif ext == "xls":
            df.to_excel(p, index=False)
        elif ext == "ods":
            df.to_excel(p, engine="odf", index=False)
        elif ext == "html":
            p.write_text(df.to_html(index=False), encoding="utf-8")
        elif ext == "parquet":
            df.to_parquet(p, index=False)
        elif ext == "feather":
            df.reset_index(drop=True).to_feather(p)
        elif ext == "jsonl":
            df.to_json(p, orient="records", lines=True, force_ascii=False)
        elif ext == "md":
            p.write_text(df.to_markdown(index=False), encoding="utf-8")
        else:
            raise ConversionError(f"Could not write .{ext}.")

    def convert(self, src, target, outdir, progress=None):
        ext = normalize(src.suffix)
        df = self._read(src, ext)
        out = unique(outdir / f"{src.stem}.{target}")
        self._write(df, out, target)
        return [out]


# ---------------------------------------------- structured data (JSON/YAML/XML)
class DataBackend(Backend):
    """Convert structured data between JSON, YAML, XML, TOML and CSV where supported."""

    def __init__(self):
        super().__init__("Structured data", priority=10)
        self._reads = {"json", "csv"}
        self._writes = {"json", "csv", "txt"}
        if yaml:
            self._reads.add("yaml")
            self._writes.add("yaml")
        if tomllib:
            self._reads.add("toml")
        self._reads.add("xml")
        self._writes.add("xml")

    def _load(self, src: Path):
        ext = normalize(src.suffix)
        raw = src.read_text(encoding="utf-8", errors="replace")
        if ext == "json":
            return json.loads(raw)
        if ext == "yaml":
            return yaml.safe_load(raw)
        if ext == "toml":
            return tomllib.loads(raw)
        if ext == "csv":
            return list(csv.DictReader(io.StringIO(raw)))
        if ext == "xml":
            from defusedxml import ElementTree as ET
            return _xml_to_obj(ET.fromstring(raw, forbid_dtd=True))
        raise ConversionError(f"Could not read .{ext}.")

    def convert(self, src, target, outdir, progress=None):
        data = self._load(src)
        out = unique(outdir / f"{src.stem}.{target}")

        if target == "json":
            out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        elif target == "yaml":
            out.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        elif target == "xml":
            import xml.etree.ElementTree as ET
            root = _obj_to_xml("root", data)
            ET.ElementTree(root).write(out, encoding="utf-8", xml_declaration=True)
        elif target == "csv":
            rows = data if isinstance(data, list) else [data]
            if not rows or not all(isinstance(r, dict) for r in rows):
                raise ConversionError("CSV output needs a list of record objects.")
            keys = list(dict.fromkeys(k for r in rows for k in r))
            with out.open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=keys)
                w.writeheader()
                for r in rows:
                    w.writerow({k: _scalar(r.get(k, "")) for k in keys})
        elif target == "txt":
            out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            raise ConversionError(f"Could not write .{target}.")
        return [out]


def _scalar(v):
    return json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v


def _xml_to_obj(el):
    children = list(el)
    if not children:
        return el.text or ""
    out: dict = {}
    for ch in children:
        val = _xml_to_obj(ch)
        if ch.tag in out:
            if not isinstance(out[ch.tag], list):
                out[ch.tag] = [out[ch.tag]]
            out[ch.tag].append(val)
        else:
            out[ch.tag] = val
    return out


def _obj_to_xml(tag, obj):
    import xml.etree.ElementTree as ET
    el = ET.Element(str(tag))
    if isinstance(obj, dict):
        for k, v in obj.items():
            el.append(_obj_to_xml(k, v))
    elif isinstance(obj, list):
        for item in obj:
            el.append(_obj_to_xml("item", item))
    else:
        el.text = "" if obj is None else str(obj)
    return el


# ------------------------------------------------------------- plain text
class TextBackend(Backend):
    def __init__(self):
        # Use this backend when the preferred Markdown or HTML conversion is unavailable.
        super().__init__("Plain text", priority=55)
        self._reads = {"txt", "md", "html", "log", "ini"}
        self._writes = {"txt", "html", "md"}

    def convert(self, src, target, outdir, progress=None):
        ext = normalize(src.suffix)
        raw = src.read_text(encoding="utf-8", errors="replace")
        out = unique(outdir / f"{src.stem}.{target}")
        if target == "html" and ext != "html":
            from html import escape
            out.write_text(
                f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
                f"<title>{escape(src.stem)}</title></head>\n<body>\n<pre>{escape(raw)}</pre>\n</body></html>\n",
                encoding="utf-8")
        elif ext == "html" and target in ("txt", "md"):
            out.write_text(_strip_html(raw), encoding="utf-8")
        else:
            out.write_text(raw, encoding="utf-8")
        return [out]


def _strip_html(html: str) -> str:
    from html.parser import HTMLParser

    class S(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.buf, self.skip = [], False

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style"):
                self.skip = True
            elif tag in ("p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4"):
                self.buf.append("\n")

        def handle_endtag(self, tag):
            if tag in ("script", "style"):
                self.skip = False

        def handle_data(self, d):
            if not self.skip:
                self.buf.append(d)

    s = S()
    s.feed(html)
    lines = [l.strip() for l in "".join(s.buf).splitlines()]
    return "\n".join(l for l in lines if l) + "\n"


# --------------------------------------------------------------- archives
class ArchiveBackend(Backend):
    """Repack ZIP and TAR archives, including supported compression formats."""

    def __init__(self):
        super().__init__("Archives", priority=80)
        self._reads = {"zip", "tar", "tar.gz", "tar.bz2", "tar.xz"}
        self._writes = {"zip", "tar", "tar.gz", "tar.bz2", "tar.xz"}
        try:
            with tarfile.open(fileobj=io.BytesIO(), mode="w:zst"):
                pass
        except (tarfile.TarError, ImportError, ValueError):
            pass
        else:
            self._reads.add("tar.zst")
            self._writes.add("tar.zst")

    def convert(self, src, target, outdir, progress=None):
        ext = full_ext(src)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if ext == "zip":
                with zipfile.ZipFile(src) as z:
                    _safe_extract_zip(z, root)
            else:
                with tarfile.open(src) as t:
                    _safe_extract_tar(t, root)

            stem = src.name[: -(len(ext) + 1)]
            out = unique(outdir / f"{stem}.{target}")
            if target == "zip":
                with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                    for p in sorted(root.rglob("*")):
                        if p.is_file():
                            z.write(p, p.relative_to(root))
            else:
                mode = {"tar": "w", "tar.gz": "w:gz", "tar.bz2": "w:bz2", "tar.xz": "w:xz", "tar.zst": "w:zst"}[target]
                with tarfile.open(out, mode) as t:
                    for p in sorted(root.rglob("*")):
                        if p.is_file():
                            t.add(p, p.relative_to(root))
        if progress:
            progress(1.0)
        return [out]


def _inside(base: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


_ARCHIVE_BYTES = 512 * 1024**2
_ARCHIVE_ENTRIES = 10_000


def _zip_check(z: zipfile.ZipFile, dest: Path) -> None:
    import stat
    items = z.infolist()
    if len(items) > _ARCHIVE_ENTRIES or sum(m.file_size for m in items) > _ARCHIVE_BYTES:
        raise ConversionError("Archive extraction is limited to 512 MiB and 10,000 entries.")
    for m in items:
        if stat.S_ISLNK(m.external_attr >> 16) or not _inside(dest, dest / m.filename):
            raise ConversionError("The archive contains an unsafe entry and was not extracted.")


def _safe_extract_zip(z: zipfile.ZipFile, dest: Path) -> None:
    _zip_check(z, dest)
    z.extractall(dest)


def _safe_extract_tar(t: tarfile.TarFile, dest: Path) -> None:
    entries, total = [], 0
    for m in t:
        total += m.size
        entries.append(m)
        if len(entries) > _ARCHIVE_ENTRIES or total > _ARCHIVE_BYTES:
            raise ConversionError("Archive extraction is limited to 512 MiB and 10,000 entries.")
        if not (m.isdir() or m.isfile()) or not _inside(dest, dest / m.name):
            raise ConversionError("The archive contains an unsafe entry and was not extracted.")
    t.extractall(dest, members=entries, filter="data")


# --------------------------------------------------- ImageMagick (fallback)
# ImageMagick lists pseudo-formats that are not ordinary files.
# Examples include http, gradient, canvas, null and label. Hide these from the target list.
# Video extensions are handled by FFmpeg.
_MAGICK_PSEUDO = {
    "http", "https", "ftp", "file", "null", "clip", "canvas", "gradient",
    "plasma", "label", "caption", "text", "inline", "pattern", "magick",
    "see", "specified", "data", "stegano", "tile", "fractal", "mask", "map",
    "vid", "video", "x", "xc", "w", "r", "info", "histogram", "preview",
    "thumbnail", "json", "html", "shtml", "raw", "mono", "group4", "fax",
    "hald", "pocketmod", "digital", "scr", "six", "sixel", "msl", "mvg",
    "ycbcr", "ycbcra", "yuv", "uyvy", "gray", "graya", "cmyk", "cmyka",
    "rgb", "rgba", "rgbo", "bgr", "bgra", "bgro", "pal", "isobrl", "isobrl6",
    "ubrl", "ubrl6", "brf", "h", "uil", "matte", "picon", "otf", "ttf",
    "ttc", "pfa", "pfb", "dfont", "pes", "rgf", "art", "avs", "ipl", "txt",
}
_MAGICK_VIDEO = {"3g2", "3gp", "avi", "flv", "m2v", "m4v", "mkv", "mov",
                 "mp4", "mpg", "webm", "wmv", "mng"}


class MagickBackend(Backend):
    """Fallback for specialized images such as RAW, PSD, XCF and DICOM."""

    # Formats ImageMagick can read but not write (e.g. camera RAW).
    _READ_ONLY = {"cr2", "cr3", "crw", "nef", "nrw", "arw", "dng", "orf", "rw2",
                  "raf", "pef", "sr2", "srf", "x3f", "k25", "kdc", "mrw", "erf",
                  "mef", "iiq", "3fr", "dcm", "xcf", "psd", "psb", "cut", "pwp",
                  "rla", "rle", "rmf", "sct", "sfw", "tim", "pix", "mac", "jnx"}
    # PostScript and PDF require Ghostscript for this backend.
    _NEEDS_GS = {"pdf", "pdfa", "epdf", "ps", "ps2", "ps3", "eps", "epi",
                 "epsf", "epsi", "ept", "ept2", "ept3", "ai", "xps", "pcl"}

    def __init__(self):
        super().__init__("ImageMagick (fallback)", priority=70)
        if not MAGICK:
            return
        rw = cached("magick_rw2", self._probe_roundtrip)
        self._reads = set(rw["r"])
        self._writes = set(rw["w"])

    @classmethod
    def _declared(cls):
        try:
            out = _run_subprocess([MAGICK, "-list", "format"], capture_output=True,
                                 text=True, timeout=25).stdout
        except Exception:
            return set(), set()
        r, w = set(), set()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 3 or not parts[0].rstrip("*").isalnum():
                continue
            ext, mode = normalize(parts[0].rstrip("*")), parts[2].lower()
            if "r" in mode:
                r.add(ext)
            if "w" in mode:
                w.add(ext)
        return r, w

    @classmethod
    def _probe_roundtrip(cls):
        """Verify each format by writing and reading back a sample."""
        declared_r, declared_w = cls._declared()
        bad = _MAGICK_PSEUDO | _MAGICK_VIDEO
        cand_w = sorted(declared_w - bad)
        gs = _exe("gs") is not None

        writes, reads = [], []
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            base = d / "seed.png"
            _run_subprocess([MAGICK, "-size", "16x16", "xc:red", str(base)],
                           capture_output=True, timeout=30)
            if not base.exists():
                return {"r": [], "w": []}
            for ext in cand_w:
                t = d / f"t.{ext}"
                try:
                    p = _run_subprocess([MAGICK, str(base), str(t)],
                                       capture_output=True, timeout=25)
                except Exception:
                    continue
                produced = t.exists() and t.stat().st_size > 0
                if not (p.returncode == 0 and produced):
                    continue
                writes.append(ext)
                # Verify that the output can be read back.
                if ext in cls._NEEDS_GS and not gs:
                    continue
                back = d / f"b_{ext}.png"
                try:
                    q = _run_subprocess([MAGICK, str(t), str(back)],
                                       capture_output=True, timeout=25)
                    if q.returncode == 0 and back.exists() and back.stat().st_size > 0:
                        reads.append(ext)
                except Exception:
                    pass

        # Include advertised read-only formats, such as camera RAW.
        extra = (cls._READ_ONLY & declared_r) - bad
        if not gs:
            extra -= cls._NEEDS_GS
        reads = sorted(set(reads) | extra)
        return {"r": reads, "w": sorted(set(writes))}

    def convert(self, src, target, outdir, progress=None):
        out = unique(outdir / f"{src.stem}.{target}")
        run([MAGICK, str(src), str(out)], timeout=180)
        if not out.exists():
            # Multi-page output: name-0.png, name-1.png
            made = sorted(outdir.glob(f"{src.stem}-*.{target}"))
            if made:
                return made
            raise ConversionError("ImageMagick did not produce output.")
        return [out]


class SubtitleBackend(Backend):
    """Text subtitles only. Bitmap VobSub is not converted."""
    formats = {"srt": "srt", "vtt": "vtt", "ass": "ass", "ssa": "ssa",
               "ttml": "ttml", "smi": "sami"}

    def __init__(self):
        super().__init__("Subtitles", priority=15)
        if not pysubs2:
            return
        supported = cached("subtitles_v2", self._probe)
        self._reads = set(supported)
        self._writes = set(supported) | ({"txt"} if supported else set())

    def _probe(self):
        good = []
        with tempfile.TemporaryDirectory() as tmp:
            events = pysubs2.SSAFile()
            events.events.append(pysubs2.SSAEvent(start=100, end=1100, text="test"))
            for ext, fmt in self.formats.items():
                p = Path(tmp) / f"test.{ext}"
                try:
                    events.save(str(p), format_=fmt, encoding="utf-8")
                    if pysubs2.load(str(p), format_=fmt, encoding="utf-8").events:
                        good.append(ext)
                except Exception:
                    continue
        return good

    def convert(self, src, target, outdir, progress=None):
        fmt = self.formats[normalize(src.suffix)]
        # Try UTF-8 (including BOM) and the legacy Turkish CP1254 encoding.
        for enc in ("utf-8-sig", "cp1254"):
            try:
                events = pysubs2.load(str(src), format_=fmt, encoding=enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ConversionError("Could not decode the subtitle character encoding.")
        out = unique(outdir / f"{src.stem}.{target}")
        if target == "txt":
            out.write_text("\n".join(e.plaintext for e in events if not e.is_comment) + "\n", encoding="utf-8")
        else:
            if target in {"srt", "vtt", "ttml", "smi"}: events.remove_miscellaneous_events()
            events.save(str(out), format_=self.formats[target], encoding="utf-8")
        return [out]


class MeshBackend(Backend):
    """3D output contains standalone geometry only; external textures and materials are not copied."""
    formats = {"stl", "obj", "ply", "off", "glb", "3mf"}

    def __init__(self):
        super().__init__("3D geometry", priority=17)
        if not trimesh:
            return
        supported = cached("mesh_v2", self._probe)
        self._reads = set(supported)
        self._writes = set(supported)

    @staticmethod
    def _load(stream, ext):
        # Do not resolve OBJ sidecar files or remote URLs.
        scene = trimesh.load_scene(stream, file_type=ext, resolver={}, allow_remote=False, process=False)
        mesh = scene.to_mesh()
        if not len(mesh.vertices) or not len(mesh.faces):
            raise ConversionError("No convertible triangular geometry was found.")
        return mesh

    def _probe(self):
        good = []
        original = trimesh.creation.box()
        for ext in sorted(self.formats):
            try:
                encoded = original.export(file_type=ext)
                data = encoded.encode("utf-8") if isinstance(encoded, str) else encoded
                self._load(io.BytesIO(data), ext)
                good.append(ext)
            except Exception:
                continue
        return good

    def convert(self, src, target, outdir, progress=None):
        ext = normalize(src.suffix)
        if ext == "3mf":
            with zipfile.ZipFile(src) as z:
                _zip_check(z, Path(tempfile.gettempdir()))
        with src.open("rb") as stream:
            mesh = self._load(stream, ext)
        # Standalone output: don't introduce image/material sidecars.
        mesh.visual = trimesh.visual.ColorVisuals(mesh=mesh)
        out = unique(outdir / f"{src.stem}.{target}")
        kwargs = {"include_texture": False} if target == "obj" else {}
        encoded = mesh.export(file_type=target, **kwargs)
        if isinstance(encoded, str):
            out.write_text(encoded, encoding="utf-8")
        elif isinstance(encoded, (bytes, bytearray)):
            out.write_bytes(encoded)
        else:
            raise ConversionError("This format could not be written as a single file.")
        return [out]


_OCR_IMAGES = {"png", "jpg", "tiff", "bmp", "webp", "heic", "heif", "avif"}


def _ocr_data_options():
    folder = Path(__file__).resolve().parent / "tessdata"
    if (folder / "tur.traineddata").is_file() and (folder / "eng.traineddata").is_file():
        return ["--tessdata-dir", str(folder)]
    return []


def _ocr_language():
    if not TESSERACT:
        return None
    try:
        p = _run_subprocess([TESSERACT, *_ocr_data_options(), "--list-langs"], capture_output=True, text=True, timeout=5)
        found = {line.strip() for line in p.stdout.splitlines()}
        good = [name for name in ("tur", "eng") if name in found]
        return "+".join(good) if good else None
    except (OSError, subprocess.SubprocessError):
        return None


def _ocr_text(image, tmp, lang):
    path = tmp / "ocr-input.png"
    image.convert("RGB").save(path, "PNG")
    cmd = [TESSERACT, str(path), "stdout", *_ocr_data_options(), "-l", lang]
    try:
        p = _run_subprocess(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=45, check=True)
    except subprocess.SubprocessError:
        raise ConversionError("OCR could not finish.") from None
    return p.stdout.strip()


class OcrBackend(Backend):
    """Use local Tesseract to extract text from images and scanned PDFs."""
    def __init__(self):
        super().__init__("OCR (image to text)", priority=36)
        self.lang = _ocr_language()
        if not (self.lang and PIL):
            return
        Image.init()
        image_inputs = {normalize(ext) for ext, fmt in Image.registered_extensions().items() if fmt in Image.OPEN}
        self._reads = _OCR_IMAGES & image_inputs
        if pdfium:
            self._reads.add("pdf")
        self._writes = {"txt"}

    def convert(self, src, target, outdir, progress=None):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            if full_ext(src) == "pdf":
                texts = []
                with pdfium.PdfDocument(src) as doc:
                    if len(doc) > 25: raise ConversionError("Scanned PDF OCR is limited to 25 pages.")
                    for i, page in enumerate(doc):
                        with closing(page):
                            w, h = page.get_size()
                            if w * h * 9 > 48_000_000: raise ConversionError("The PDF page is too large for OCR.")
                            with closing(page.render(scale=3)) as bitmap:
                                texts.append(_ocr_text(bitmap.to_pil(), tmp, self.lang))
                        if progress: progress((i+1)/len(doc))
                body = "\n\n".join(texts)
            else:
                with Image.open(src) as im:
                    if im.width * im.height > 48_000_000: raise ConversionError("The image is too large for OCR.")
                    body = _ocr_text(im, tmp, self.lang)
        if not body.strip():
            raise ConversionError("No readable text was found in the image.")
        out = unique(outdir / f"{src.stem}.{target}")
        out.write_text(body + "\n", encoding="utf-8")
        return [out]


# ===========================================================================
# Backend registry and public API
# ===========================================================================
def _build_backends() -> list[Backend]:
    cands = [DataBackend(), TextBackend(), TableBackend(), ImageBackend(),
             PdfBackend(), OcrBackend(), MediaBackend(), SubtitleBackend(), MeshBackend(), PandocBackend(), OfficeBackend(),
             MagickBackend(), ArchiveBackend()]
    return sorted([b for b in cands if b.available()], key=lambda b: b.priority)


_BACKENDS: list[Backend] | None = None


def backends() -> list[Backend]:
    global _BACKENDS
    if _BACKENDS is None:
        _BACKENDS = _build_backends()
    return _BACKENDS


_LOCAL_IMAGE_FORMATS = {
    "png", "jpg", "webp", "gif", "tiff", "bmp", "ico", "icns", "avif", "heic", "heif",
    "qoi", "tga", "pcx", "ppm", "pgm", "pbm", "jp2", "apng", "pdf",
}
_SAFE_TABLE_FORMATS = {"csv", "tsv", "json", "jsonl", "xlsx", "xls", "ods", "parquet", "feather", "md"}
_SAFE_MEDIA_INPUTS = {"mp4", "mkv", "mov", "avi", "webm", "wmv", "flv", "m4v", "mpg", "mxf", "dv", "y4m",
                      "wav", "mp3", "m4a", "m4b", "m4r", "flac", "aac", "opus", "ogg", "aiff", "caf", "wma", "ac3"}


def _agent_route(backend, ext, target):
    if isinstance(backend, ImageBackend):
        return ext in _LOCAL_IMAGE_FORMATS - {"pdf"} and target in _LOCAL_IMAGE_FORMATS
    if isinstance(backend, TableBackend):
        return ext in _SAFE_TABLE_FORMATS and target in _SAFE_TABLE_FORMATS
    if isinstance(backend, MediaBackend):
        return ext in _SAFE_MEDIA_INPUTS
    if isinstance(backend, TextBackend):
        return target in {"txt", "md"}
    if isinstance(backend, PandocBackend):
        safe_docs = {"md", "txt", "html", "docx", "odt", "rst", "org", "rtf"}
        return ext in safe_docs and target in safe_docs
    return isinstance(backend, (DataBackend, SubtitleBackend, MeshBackend, PdfBackend, OcrBackend, ArchiveBackend))


def _routes(ext: str, *, agent=False) -> list[tuple[Backend, str]]:
    out = []
    for b in backends():
        if ext not in b.reads():
            continue
        for target in b.targets(ext):
            if target != ext and (not agent or _agent_route(b, ext, target)):
                out.append((b, target))
    return out


def targets_for(ext: str, *, agent=False) -> list[str]:
    return sorted({t for _, t in _routes(normalize(ext), agent=agent)})


def backends_for(ext: str, target: str, *, agent=False) -> list[Backend]:
    ext, target = normalize(ext), normalize(target)
    return [b for b, t in _routes(ext, agent=agent) if t == target]


def _publish(source: Path, desired: Path) -> Path:
    """Publish complete files atomically and never overwrite, including concurrent calls."""
    import errno
    while True:
        out = unique(desired)
        try:
            os.link(source, out)
            return out
        except FileExistsError:
            continue
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EXDEV, errno.EACCES, errno.EMLINK):
                raise
        try:
            with out.open("xb") as dst:
                try:
                    with source.open("rb") as src:
                        shutil.copyfileobj(src, dst, 1024 * 1024)
                except BaseException:
                    out.unlink(missing_ok=True)
                    raise
            return out
        except FileExistsError:
            continue


def convert(src, target: str, outdir, progress=None, *, agent=False) -> list[Path]:
    """Convert locally, use verified routes and keep originals unchanged."""
    src, outdir, target = Path(src), Path(outdir), normalize(target)
    if not src.is_file():
        raise ConversionError("File not found.")
    ext = normalize(full_ext(src))
    chain = backends_for(ext, target, agent=agent)
    if not chain:
        raise ConversionError(f"Conversion from .{ext} to .{target} is not supported.")
    if agent:
        size_limit = (2 * 1024**3 if ext in _SAFE_MEDIA_INPUTS else 256 * 1024**2)
        if src.stat().st_size > size_limit:
            raise ConversionError("The file exceeds the agent conversion size limit. Use the desktop app.")
    outdir.mkdir(parents=True, exist_ok=True)
    outdir = outdir.resolve()

    errors = []
    for b in chain:
        with tempfile.TemporaryDirectory(prefix=".hix-stage-", dir=outdir) as tmp:
            stage = Path(tmp).resolve()
            try:
                if agent and isinstance(b, PandocBackend):
                    made = b.convert(src.resolve(), target, stage, progress, safe=True)
                else:
                    made = b.convert(src.resolve(), target, stage, progress)
                if (not made or any(not item.is_file() or item.is_symlink() or
                                    item.resolve().parent != stage for item in made)):
                    raise ConversionError("No valid output was produced.")
            except (OSError, ValueError, ConversionError) as exc:
                errors.append(f"{b.name}: {exc}")
                continue
            except Exception as exc:
                errors.append(f"{b.name}: {type(exc).__name__}: {exc}")
                continue
            final = []
            try:
                for item in made:
                    final.append(_publish(item, outdir / item.name))
            except BaseException:
                for item in final: item.unlink(missing_ok=True)
                raise
            return final
    raise ConversionError(" | ".join(errors)[:300])


# --------------------------------------------------------- batch operations
def images_to_single_pdf(sources, outdir, name="combined.pdf") -> Path:
    if not PIL:
        raise ConversionError("Pillow is required.")
    paths = [Path(p) for p in sources]
    if len(paths) < 1:
        raise ConversionError("No images selected.")
    pages = []
    for p in paths:
        with Image.open(p) as im:
            pages.append(im.convert("RGB").copy())
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    out = unique(outdir / name)
    pages[0].save(out, "PDF", resolution=150, save_all=True, append_images=pages[1:])
    return out


def merge_pdfs(sources, outdir, name="combined.pdf") -> Path:
    if not pypdf:
        raise ConversionError("pypdf is required (pip install pypdf).")
    paths = [Path(p) for p in sources]
    if len(paths) < 2:
        raise ConversionError("At least two PDFs are required.")
    w = pypdf.PdfWriter()
    for p in paths:
        for page in pypdf.PdfReader(str(p)).pages:
            w.add_page(page)
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    out = unique(outdir / name)
    with out.open("wb") as fh:
        w.write(fh)
    return out


# ------------------------------------------------------------- reporting
FAMILIES = {
    "Images": ImageBackend,
    "Audio / Video": MediaBackend,
    "PDF": PdfBackend,
    "Documents": PandocBackend,
    "OCR": OcrBackend,
    "Subtitles": SubtitleBackend,
    "3D geometry": MeshBackend,
    "Office": OfficeBackend,
    "Tables": TableBackend,
    "Data": DataBackend,
    "Text": TextBackend,
    "Archives": ArchiveBackend,
    "Specialized images": MagickBackend,
}


def report() -> str:
    lines = ["Active backends and verified formats", "=" * 46, ""]
    active = {type(b): b for b in backends()}
    total_in, total_out = set(), set()
    for label, cls in FAMILIES.items():
        b = active.get(cls)
        if not b:
            lines.append(f"[ ] {label}: unavailable")
            continue
        total_in |= b.reads()
        total_out |= b.writes()
        lines.append(f"[x] {label} — {b.name}")
        lines.append(f"      reads ({len(b.reads())}): {' '.join(sorted(b.reads()))}")
        lines.append(f"      writes ({len(b.writes())}): {' '.join(sorted(b.writes()))}")
        lines.append("")
    lines.append(f"Total: {len(total_in)} readable, {len(total_out)} writable extensions.")
    if missing_hints():
        lines.append("")
        lines.append("To enable more formats:")
        lines += ["  " + h for h in missing_hints()]
    return "\n".join(lines)


def missing_hints() -> list[str]:
    h = []
    if PIL_ERROR:
        h.append(f"Pillow is installed but could not load → {PIL_ERROR}")
        if "architecture" in PIL_ERROR or "mach-o" in PIL_ERROR:
            h.append("  Architecture mismatch. Reinstall with the Python interpreter you are using:")
            h.append("  python3 -m pip install --force-reinstall --no-cache-dir pillow")
    elif not PIL:
        h.append("pip install pillow            → images")
    if not pandas:
        h.append("pip install pandas openpyxl odfpy  → spreadsheets")
    if not pypdf:
        h.append("pip install pypdf             → PDF text and merging")
    if not (fitz or pdfium or PDFTOPPM):
        h.append("pip install pypdfium2          → PDF rasterization")
    if not yaml:
        h.append("pip install pyyaml            → YAML")
    if not FFMPEG:
        h.append("install ffmpeg                  → audio and video (ffmpeg.org)")
    if not PANDOC:
        h.append("install pandoc                  → documents and markup (pandoc.org)")
    if not SOFFICE:
        h.append("install LibreOffice             → Word/Excel/PowerPoint")
    return h


# ------------------------------------------------------------------- CLI
def _cli(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(report())
        print("\nUsage:")
        print("  python engine.py                       capability report")
        print("  python engine.py --targets input.png   list output formats")
        print("  python engine.py input.png jpg [-o folder]")
        return 0

    if argv[0] == "--targets":
        src = Path(argv[1])
        ts = targets_for(full_ext(src) if full_ext(src) in ARCHIVE_COMPOUND else src.suffix)
        print(f"{src.name} → {len(ts)} targets: {' '.join(ts) if ts else '(none)'}")
        return 0

    if argv[0] == "--clear-cache":
        clear_cache()
        print("The capability cache was cleared.")
        return 0

    if len(argv) < 2:
        print("Missing arguments. Try --help.", file=sys.stderr)
        return 2

    src, target = Path(argv[0]), argv[1]
    outdir = Path(argv[argv.index("-o") + 1]) if "-o" in argv else src.parent
    try:
        made = convert(src, target, outdir)
    except ConversionError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    for p in made:
        print(f"✓ {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
