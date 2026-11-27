"""Prepare the OCR engine for building Boighor (run once on a new machine):

    winget install UB-Mannheim.TesseractOCR
    python setup_ocr.py

Copies tesseract.exe plus only the DLLs it needs into .\\tesseract (about 120 MB instead of 220 MB),
and downloads the Bangla + English language data into .\\tessdata.
"""
import shutil
import urllib.request
from pathlib import Path

import pefile  # comes with PyInstaller

HERE = Path(__file__).parent
SRC = Path(r"C:\Program Files\Tesseract-OCR")


def bundle_tesseract():
    local = {p.name.lower(): p for p in SRC.glob("*.dll")}
    need, todo = set(), ["tesseract.exe"]
    while todo:  # follow the DLL imports of tesseract.exe
        pe = pefile.PE(str(SRC / todo.pop()), fast_load=True)
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]])
        for e in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []):
            n = e.dll.decode().lower()
            if n in local and n not in need:
                need.add(n)
                todo.append(local[n].name)
    out = HERE / "tesseract"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    shutil.copy2(SRC / "tesseract.exe", out)
    for n in need:
        shutil.copy2(local[n], out)
    print(f"tesseract: exe + {len(need)} DLLs")


def get_tessdata():
    d = HERE / "tessdata"
    d.mkdir(exist_ok=True)
    for lang in ("ben", "eng"):
        f = d / f"{lang}.traineddata"
        if not f.exists():
            urllib.request.urlretrieve(f"https://github.com/tesseract-ocr/tessdata_best/raw/main/{lang}.traineddata", f)
        print(f"tessdata: {lang} ({f.stat().st_size // 1_000_000} MB)")


if __name__ == "__main__":
    if not (SRC / "tesseract.exe").exists():
        raise SystemExit("Install Tesseract first: winget install UB-Mannheim.TesseractOCR")
    bundle_tesseract()
    get_tessdata()
