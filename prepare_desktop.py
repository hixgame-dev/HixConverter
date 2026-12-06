"""Prepare the app icon, third-party notices, and pinned local OCR data."""
from pathlib import Path
import hashlib
import importlib.metadata
import shutil
import subprocess
from PIL import Image, ImageDraw

D = Path("assets")
D.mkdir(exist_ok=True)
im = Image.new("RGBA", (512, 512))
d = ImageDraw.Draw(im)
d.rounded_rectangle((44, 44, 468, 468), radius=96, fill="#181428")
d.arc((143, 143, 369, 369), start=140, end=390, width=26, fill="#8b5cff")
d.polygon([(352, 168), (406, 196), (348, 230)], fill="#8b5cff")
d.polygon([(160, 344), (106, 316), (164, 282)], fill="#3ee08a")
d.arc((143, 143, 369, 369), start=25, end=178, width=26, fill="#3ee08a")
im.save(D / "HixConverter.ico", sizes=[(16,16),(32,32),(48,48),(64,64),(128,128),(256,256)])
im.save(D / "HixConverter.icns")

notices = Path("third_party_notices")
notices.mkdir(exist_ok=True)
for dist in importlib.metadata.distributions():
    name = dist.metadata.get("Name", "")
    if not name or not all(c.isalnum() or c in "._-" for c in name):
        continue
    for f in dist.files or ():
        if f.name.upper().startswith(("LICENSE", "LICENCE", "COPYING", "NOTICE")) and ".dist-info" in str(f):
            source = Path(dist.locate_file(f))
            if source.is_file():
                dest = notices / name
                dest.mkdir(exist_ok=True)
                shutil.copyfile(source, dest / f.name)
models = Path("tessdata")
models.mkdir(exist_ok=True)
base = "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/87416418657359cb625c412a48b6e1d6d41c29bd"
digests = {
    "eng.traineddata": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
    "tur.traineddata": "7393381111e1152420fc4092cb44eef4237580d21b92bf30d7d221aad192c6b7",
}
curl = shutil.which("curl.exe") or shutil.which("curl")
if curl is None:
    raise RuntimeError("curl is needed to fetch the official OCR models.")
for filename, sha in digests.items():
    path = models / filename
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != sha:
        subprocess.run([curl, "-fsSL", "--proto", "=https", "--proto-redir", "=https",
                        "--max-time", "60", f"{base}/{filename}", "-o", str(path)], check=True)
    if hashlib.sha256(path.read_bytes()).hexdigest() != sha:
        raise RuntimeError(f"OCR model did not match its published digest: {filename}")
subprocess.run([curl, "-fsSL", "--max-time", "60", f"{base}/LICENSE", "-o", str(models / "LICENSE")], check=True)
(models / "NOTICE.txt").write_text("Tesseract fast English and Turkish models. Upstream: " + base + "\n", encoding="utf-8")
