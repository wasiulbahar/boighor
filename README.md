# Boighor (বইঘর)

Catalog your home library by photographing your books with your phone. Boighor runs on a Windows PC,
reads each book from its photos (barcode, cover, details page), looks it up online, and builds a catalog
you can search, review and export to Excel. Made for Bangla books first, and it works for English books too.

**[Download for Windows](https://github.com/wasiulbahar/boighor/releases/latest/download/Boighor-Setup.exe)** (free, Windows 10 and 11)

## How it works

1. Install and open Boighor on the PC. A QR code appears.
2. Scan it with your phone (same Wi-Fi). For each book, take one or more photos: cover, details page,
   barcode, in any order. Tap **Next book** and carry on; the PC reads the books in the background.
3. Check the books that need a look, fix anything, and export to Excel.

Photos taken earlier, without Boighor running, can be imported in bulk. Boighor sorts them into books
by when they were taken, by barcode and by cover, and you confirm the grouping before anything is added.

## Features

- Phone page: the phone's own camera, gallery picks, an optional live barcode scanner, add to home screen
- Reads Bangla and English with Tesseract OCR (offline, free); barcodes with zxing-cpp
- Looks up ISBNs on Open Library and Google Books
- Optional Gemini API key (pasted in Settings) for much better reading of decorative covers
- Review queue: check every book, or only the ones with problems
- Crop and straighten covers; choose each photo's type (cover / details / barcode)
- Every photo is also kept in `Pictures\Boighor\0001 - Title\cover.jpg, details.jpg, barcode.jpg`
- Excel export (Bangla text intact)
- Updates keep your library: data lives in `%LOCALAPPDATA%\Boighor`, never next to the program

## Privacy

Everything stays on your PC and your home network. Book details are looked up by ISBN on Open Library and
Google Books. If you add a Gemini key, only cover / details photos of books that weren't found online are
sent to Google to be read.

## Build from source

Requires Windows, Python 3.11, and:

```powershell
pip install flask requests pillow pillow-heif opencv-python zxing-cpp openpyxl cryptography pystray pyinstaller
winget install UB-Mannheim.TesseractOCR
winget install JRSoftware.InnoSetup
python setup_ocr.py
```

- Run from source: `python app.py`
- Tests: `python test_pipeline.py` and `python test_app.py`
- Build the exe and installer: `powershell -ExecutionPolicy Bypass -File build.ps1`
  (runs the tests first; output in `release\`)

`PLAN.md` has the design notes and the history of each version. Test photos and their sources are listed in `inbox_web/ATTRIBUTION.md`.
