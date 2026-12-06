# -*- mode: python ; coding: utf-8 -*-
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

mac = sys.platform == "darwin"
win = sys.platform == "win32"
name = "Hix Converter"
icon = "assets/HixConverter.icns" if mac else ("assets/HixConverter.ico" if win else None)
packages = ["PIL", "pillow_heif", "pypdf", "pypdfium2", "pandas", "yaml", "pysubs2",
            "trimesh", "networkx", "pyarrow", "openpyxl", "odf", "tabulate", "defusedxml", "lxml.etree"]
datas = collect_data_files("tkinterdnd2") + collect_data_files("pypdfium2_raw")
for directory in ("tessdata", "third_party_notices"):
    if Path(directory).is_dir():
        datas.append((directory, directory))
hidden = packages + collect_submodules("pysubs2.formats")
binary = collect_dynamic_libs("pypdfium2_raw")
a = Analysis(["app.py"], pathex=[], binaries=binary, datas=datas, hiddenimports=hidden,
             hookspath=[], runtime_hooks=[], excludes=["pytest", "IPython", "matplotlib", "scipy", "notebook"],
             noarchive=False, optimize=0)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name=name, console=False,
          upx=False, strip=False, icon=icon, target_arch=None, codesign_identity=None)
coll = COLLECT(exe, a.binaries, a.datas, name=name, strip=False, upx=False)
if mac:
    app = BUNDLE(coll, name=name + ".app", icon=icon, version="2.0.0",
                 bundle_identifier="dev.hixgame.hixconverter.english",
                 info_plist={"CFBundleDisplayName": name, "LSMinimumSystemVersion": "14.0"})
