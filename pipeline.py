"""Photo -> book data. Barcode + Tesseract OCR first, web lookup for gaps, Gemini (optional) for covers."""
import base64
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

import numpy  # noqa: F401  load first: zxingcpp's C++ runtime DLL is found via numpy's DLL folder in the exe
import requests

try:  # iPhone photos copied to a PC are often HEIC
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass

HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))  # also works when bundled as an exe later
TESSDATA = HERE / "tessdata"
BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
BENGALI = re.compile(r"[\u0980-\u09FF]")
HTTP_TIMEOUT = 20

# Labels printed on details (imprint) pages, Bangla and English. A Bangla label must end there:
# "প্রকাশক" (publisher) must not match "প্রকাশকাল" (publication date). Order matters: edition before printer,
# because "দ্বিতীয় মুদ্রণ" is an edition but a bare "মুদ্রণ" is the printer.
BN_END = r"(?![\u0980-\u0982\u0984-\u09FF])"  # next char isn't a Bangla letter (\u0983 U+0983 is used as a colon)
ORDINAL = r"(?:দ্বিতীয়|তৃতীয়|চতুর্থ|পঞ্চম|ষষ্ঠ|সপ্তম|অষ্টম|নবম|দশম|[০-৯0-9]+\s*(?:তম|ম|য়|র্থ|ষ্ঠ)?)"
LABELS = {
    "edition": (rf"{ORDINAL}\s*(?:মুদ্রণ|সংস্করণ|প্রকাশ){BN_END}|পুনর্মুদ্রণ{BN_END}|সংস্করণ{BN_END}"
                r"|(?:Second|Third|Fourth|Fifth|Sixth|\d+(?:st|nd|rd|th))\s+(?:edition|printing|print|impression)\b"
                r"|Reprint(?:ed)?\b"),
    "first_published": rf"প্রকাশকাল{BN_END}|প্রথম প্রকাশ{BN_END}|First published(?: in)?\b|First edition\b",
    "publisher": rf"প্রকাশক{BN_END}|প্রকাশনায়{BN_END}|প্রকাশনা{BN_END}|Publisher\b|Published by\b",
    "printer": rf"মুদ্রণ{BN_END}|মুদ্রক{BN_END}|মুদ্রাকর{BN_END}|Printed (?:at|by)\b|Printer\b",
    "cover_artist": (rf"প্রচ্ছদ(?:\s*(?:পরিকল্পনা|শিল্পী|ও অলংকরণ))?{BN_END}"
                     r"|Cover (?:design(?:ed)?\s*by|design|by|artist)\b"),
    "price": rf"মূল্য{BN_END}|দাম{BN_END}|Price\b|MRP\b",
    "translator": rf"অনুবাদক?{BN_END}|Translat(?:or|ed by)\b",
    "editor": rf"সম্পাদনা{BN_END}|সম্পাদক{BN_END}|Edited by\b|Editor\b",
}
ANY_LABEL = re.compile("|".join(f"(?:{v})" for v in LABELS.values()) + r"|©|স্বত্ব|ISBN|আইএসবিএন", re.I)


def nfc(s):
    return unicodedata.normalize("NFC", s) if isinstance(s, str) else s


# ---------- ISBN ----------
def isbn_ok(s: str) -> bool:
    if len(s) == 13 and s.isdigit():
        return sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(s)) % 10 == 0
    if len(s) == 10 and s[:9].isdigit() and (s[9].isdigit() or s[9] in "Xx"):
        return sum((10 - i) * (10 if c in "Xx" else int(c)) for i, c in enumerate(s)) % 11 == 0
    return False


def to_isbn13(s: str) -> str:
    if len(s) == 13:
        return s
    core = "978" + s[:9]
    return core + str((10 - sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core)) % 10) % 10)


def isbn10_of(isbn13: str) -> str:
    if not isbn13.startswith("978"):
        return ""
    core = isbn13[3:12]
    c = (11 - sum((10 - i) * int(d) for i, d in enumerate(core)) % 11) % 11
    return core + ("X" if c == 10 else str(c))


ISBN_LABEL = re.compile(r"ISBN|আইএসবিএন", re.I)


def find_isbns(text: str) -> list[str]:
    """Valid ISBNs (as ISBN-13) in text, Bangla digits allowed, in order, no repeats.

    13-digit: must start 978/979. 10-digit: only on a line with an ISBN label, because
    random 10-digit numbers (e.g. trimmed phone numbers) pass the ISBN-10 check 1 time in 11.
    """
    found = []
    for line in text.translate(BN_DIGITS).splitlines():
        for m in re.finditer(r"[0-9][0-9\-– ]{8,20}[0-9Xx]", line):
            digits = re.sub(r"[^0-9Xx]", "", m.group()).upper()
            cands = [digits[i:i + 13] for i in range(len(digits) - 12) if digits[i:i + 3] in ("978", "979")]
            if len(digits) == 10 and ISBN_LABEL.search(line):
                cands.append(digits)
            for c in cands:
                if isbn_ok(c) and to_isbn13(c) not in found:
                    found.append(to_isbn13(c))
                    break
    return found


def clean_isbn(s: str) -> str:
    """User/Gemini-typed ISBN -> valid ISBN-13 or ''."""
    d = re.sub(r"[^0-9Xx]", "", (s or "").translate(BN_DIGITS)).upper()
    return to_isbn13(d) if isbn_ok(d) else ""


# ---------- text fields ----------
def _year(text: str) -> str | None:
    m = re.search(r"(?<!\d)(19\d\d|20\d\d)(?!\d)", (text or "").translate(BN_DIGITS))
    return m.group(1) if m else None


def parse_fields(text: str) -> dict:
    """Facts printed on a details page: publisher, dates, edition, printer, cover artist, price, translator,
    editor, plus the title/author printed at the top and the English block ("Title / by Author / ...")."""
    out = {}
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    # pass 1: label then a column gap or ":" (a real "label  value" row); pass 2: plain space, short values only,
    # so a sentence like "প্রকাশক এবং স্বত্বাধিকারীর লিখিত অনুমতি ছাড়া..." isn't taken as the publisher
    for strict in (True, False):
        for line in lines:
            for field, label in LABELS.items():
                if field in out:
                    continue
                sep = r"(?:\s{2,}|\s*[:ঃ\-–—]\s*)" if strict else r"\s+"
                m = re.match(rf"(?:{label}){sep}(.*)", line, re.I)
                if not m or (not strict and len(m.group(1).split()) > 6):
                    continue
                val = m.group(1).strip(" :ঃ-–—")
                again = re.match(rf"(?:{label})\s*[:ঃ\-–—]?\s*(.*)", val, re.I)  # "প্রকাশকাল  প্রথম প্রকাশ : ..."
                if again:
                    val = again.group(1).strip(" :ঃ-–—")
                if field == "edition":  # keep which edition it is: "দ্বিতীয় মুদ্রণ: মার্চ ২০২৩"
                    val = (m.group(0)[: m.start(1)].strip(" :ঃ-–—") + (": " + val if val else "")).strip()
                if val and re.search(r"[\w\u0980-\u09FF]{2}", val):
                    out[field] = val
                break  # one label per line

    # Bangla title and author printed at the top, above the first label / © line
    top = []
    for line in lines:
        if ANY_LABEL.match(line) or line.startswith("("):
            break
        top.append(line)
    base = lambda l: len(re.findall(r"[\u0985-\u09B9\u09DC-\u09DF]", l))
    bangla = [l for l in top if base(l) >= 3 and len(BENGALI.findall(l)) / max(1, len(l.replace(" ", ""))) >= 0.7
              and not re.search(r"[0-9০-৯]{3}", l)]
    if bangla:
        out["title"] = bangla[0]
        if len(bangla) > 1 and len(bangla[1].split()) <= 6 and ":" not in bangla[1]:
            out["authors"] = bangla[1]

    # English block: "Thar: Bede Janagoshthir Bhasha" / "by Habibur Rahman" / "First Published in February 2022"
    for i, line in enumerate(lines):
        m = re.match(r"by\s+(.{3,})", line, re.I)
        if m and i and "authors_en" not in out:
            prev = lines[i - 1]
            if len(re.findall(r"[A-Za-z]", prev)) >= 4 and not BENGALI.search(prev) and not ANY_LABEL.match(prev):
                out["title_en"], out["authors_en"] = prev.strip(), m.group(1).strip()
        m = re.search(r"First published(?: in)?\s+(.+)", line, re.I)
        if m and "first_published" not in out:
            out["first_published"] = m.group(1).strip()
        m = re.match(r"by\s+(.+(?:Publication|Publisher|Prokash|Prokashoni|Books|Press|Ltd)\.?.*)", line, re.I)
        if m and "publisher" not in out:
            out["publisher"] = m.group(1).strip()

    year = _year(out.get("first_published", "")) or _year(out.get("edition", ""))
    if year:
        out["year"] = year
    return out


def text_lines(text: str) -> list[str]:
    return [l.strip() for l in text.splitlines() if len(l.strip()) > 2]


def title_guess(text: str) -> str:
    """First line that looks like real words, in the photo's main script. On a Bangla photo,
    decorative-font garbage like 'SGA AUT' is skipped; on an English photo, Bangla-looking
    noise (from reading English with the Bangla OCR model) is skipped."""
    lines = text_lines(text)
    base = lambda l: len(re.findall(r"[অ-হড়-য়]", l))  # Bangla letters, not vowel signs
    if len(BENGALI.findall(text)) > len(re.findall(r"[A-Za-z]", text)):
        bangla = [l for l in lines if base(l) >= 3 and len(BENGALI.findall(l)) / len(l.replace(" ", "")) >= 0.7]
        return bangla[0] if bangla else ""
    latin = [l for l in lines if len(re.findall(r"[A-Za-z]", l)) >= 4 and re.search(r"[aeiouAEIOU]{1}", l)
             and len(re.findall(r"[A-Za-z ]", l)) / len(l) >= 0.85]
    return latin[0] if latin else ""


def classify(text: str, has_barcode: bool) -> str:
    """barcode / details / cover, from what was found on the photo."""
    if has_barcode:
        return "barcode"
    if any(k in LABELS for k in parse_fields(text)) or find_isbns(text) or len(text_lines(text)) >= 10:
        return "details"
    return "cover"


# ---------- image -> text / barcode ----------
def tesseract_exe() -> str:
    for exe in (HERE / "tesseract" / "tesseract.exe", shutil.which("tesseract"),
                r"C:\Program Files\Tesseract-OCR\tesseract.exe"):
        if exe and Path(exe).exists():
            return str(exe)
    raise RuntimeError("Tesseract OCR is not installed")


def load_variants(path: Path) -> dict:
    """Grayscale photo + a 'flattened' copy with uneven phone lighting divided out."""
    import cv2
    import numpy as np
    from PIL import Image, ImageOps
    rgb = ImageOps.exif_transpose(Image.open(path)).convert("RGB")  # phone photos carry rotation in EXIF
    gray = cv2.cvtColor(np.array(rgb), cv2.COLOR_RGB2GRAY)
    flat = cv2.divide(gray, cv2.GaussianBlur(gray, (0, 0), 25), scale=255)
    return {"gray": gray, "flat": flat}


def ocr(img) -> str:
    """Text in reading order, rebuilt row by row from word positions, so a label in one column and its
    value in the next column end up on the same line ("প্রকাশক  পাঞ্জেরী পাবলিকেশন্স লি."), as on the page."""
    import cv2
    with tempfile.TemporaryDirectory() as tmp:
        png = Path(tmp) / "p.png"
        cv2.imwrite(str(png), img)
        r = subprocess.run(
            [tesseract_exe(), str(png), "stdout", "--tessdata-dir", str(TESSDATA), "-l", "ben+eng",
             "-c", "tessedit_create_tsv=1", "-c", "tessedit_create_txt=0"],  # no config file needed
            capture_output=True, text=True, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    return nfc(rows_from_tsv(r.stdout))


def rows_from_tsv(tsv: str) -> str:
    lines = {}
    for row in tsv.splitlines()[1:]:
        f = row.split("\t")
        if len(f) < 12 or f[0] != "5" or not f[11].strip():
            continue
        key = (f[2], f[3], f[4])  # block, paragraph, line: Tesseract's own line (robust to a slight tilt)
        x, y, w, h = map(int, f[6:10])
        ln = lines.setdefault(key, {"x0": x, "y0": y, "x1": x + w, "y1": y + h, "words": []})
        ln["x0"], ln["y0"] = min(ln["x0"], x), min(ln["y0"], y)
        ln["x1"], ln["y1"] = max(ln["x1"], x + w), max(ln["y1"], y + h)
        ln["words"].append((x, f[11]))
    rows = []  # lines from different columns that sit at the same height become one row
    for ln in sorted(lines.values(), key=lambda l: (l["y0"] + l["y1"]) / 2):
        for row in rows:
            ov = min(row["y1"], ln["y1"]) - max(row["y0"], ln["y0"])
            h = min(row["y1"] - row["y0"], ln["y1"] - ln["y0"])
            side = all(ln["x0"] >= o["x1"] or ln["x1"] <= o["x0"] for o in row["lines"])
            if h > 0 and ov >= 0.5 * h and side:
                row["lines"].append(ln)
                row["y0"], row["y1"] = min(row["y0"], ln["y0"]), max(row["y1"], ln["y1"])
                break
        else:
            rows.append({"y0": ln["y0"], "y1": ln["y1"], "lines": [ln]})
    out = []
    for row in sorted(rows, key=lambda r: r["y0"]):
        parts = [" ".join(t for _, t in sorted(l["words"])) for l in sorted(row["lines"], key=lambda l: l["x0"])]
        out.append("  ".join(parts))
    return "\n".join(out)


def barcode_isbns(variants: dict) -> list[str]:
    import zxingcpp
    for img in variants.values():  # first variant that decodes wins
        hits = [b.text for b in zxingcpp.read_barcodes(img)]
        ok = [to_isbn13(h) for h in hits if isbn_ok(h) and (len(h) == 10 or h.startswith(("978", "979")))]
        if ok:
            return ok
    return []


def read_photo(path: Path, kind: str | None = None) -> dict:
    """One photo -> {kind, barcode_isbns, text}. kind: type the user chose (beats the guess).
    Barcode photos skip OCR unless the user said it's a cover/details page."""
    v = load_variants(path)
    bc = barcode_isbns(v)
    # ponytail: OCR both variants (2x time); pick one if speed matters
    text = "" if bc and kind in (None, "barcode") else "\n".join(ocr(img) for img in v.values())
    guess = classify(text, bool(bc) and kind in (None, "barcode"))
    return {"kind": kind if kind in ("cover", "details", "barcode") else guess, "barcode_isbns": bc, "text": text}


# ---------- web lookup ----------
class LookupOffline(Exception):
    """No book source could be reached (no internet). The book should be retried later, not called 'not found'."""


class GeminiBusy(LookupOffline):
    """Gemini is overloaded / rate-limited (429, 5xx) or unreachable. Retried later like an offline lookup."""


def lookup_isbn(isbn: str) -> dict:
    """Open Library then Google Books; returns whatever fields were found ({} if the book isn't online).
    Raises LookupOffline when neither source answered."""
    out, answered = {}, False
    try:
        r = requests.get("https://openlibrary.org/api/books", timeout=HTTP_TIMEOUT,
                         params={"bibkeys": f"ISBN:{isbn}", "format": "json", "jscmd": "data"}).json()
        answered = True
        d = r.get(f"ISBN:{isbn}") or {}
        if d:
            out.update(title=d.get("title"), subtitle=d.get("subtitle"),
                       authors=", ".join(a["name"] for a in d.get("authors", [])),
                       publisher=", ".join(p["name"] for p in d.get("publishers", [])),
                       year=(re.findall(r"\d{4}", d.get("publish_date", "")) or [None])[0],
                       pages=d.get("number_of_pages"),
                       categories=", ".join(s["name"] for s in d.get("subjects", [])[:5]),
                       cover_url=(d.get("cover") or {}).get("large"), source="openlibrary")
    except (requests.RequestException, ValueError):
        pass
    try:
        resp = requests.get("https://www.googleapis.com/books/v1/volumes", timeout=HTTP_TIMEOUT,
                            params={"q": f"isbn:{isbn}"})
        answered = answered or resp.status_code < 500  # 429 (keyless daily quota used up) still means we're online
        r = resp.json() if resp.ok else {}
        v = (r.get("items") or [{}])[0].get("volumeInfo", {})
        g = dict(title=v.get("title"), subtitle=v.get("subtitle"), authors=", ".join(v.get("authors", [])),
                 publisher=v.get("publisher"), year=(v.get("publishedDate") or "")[:4] or None,
                 pages=v.get("pageCount"), categories=", ".join(v.get("categories", [])),
                 description=v.get("description"), language=v.get("language"),
                 cover_url=(v.get("imageLinks") or {}).get("thumbnail"))
        for k, val in g.items():
            if val and not out.get(k):
                out[k] = val
        if v and "source" not in out:
            out["source"] = "google"
    except (requests.RequestException, ValueError):
        pass
    if not answered:
        raise LookupOffline()
    return {k: nfc(v) for k, v in out.items() if v}


# ---------- Gemini ----------
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
# Tried (in order) when the chosen model is busy. The lite model is far less in demand on the free tier.
FALLBACK_MODELS = ["gemini-flash-lite-latest"]
GEMINI_PROMPT = """These are photos of one printed book (front cover and/or the copyright/details page).
Most books are Bangla. Read the printed text exactly as printed (keep Bangla in Bangla script) and return JSON with keys:
title, subtitle, authors (comma-separated), translator, editor, publisher, edition, first_published, price,
isbn, cover_artist, title_en, authors_en.
title_en / authors_en: the title and authors romanized in common English spelling (e.g. "Humayun Ahmed").
Use "" for anything not visible. Do not guess."""


def gemini_check_key(key: str) -> tuple[bool, str]:
    try:
        r = requests.get(f"{GEMINI_URL}/models", headers={"x-goog-api-key": key}, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        return False, f"Could not reach Google: {e.__class__.__name__}"
    if r.ok:
        return True, "Key works"
    return False, (r.json().get("error", {}).get("message") or f"HTTP {r.status_code}")[:200]


def gemini_read(paths: list[Path], key: str, model: str) -> dict:
    """Send photos to Gemini; returns parsed fields. Raises on failure (caller falls back)."""
    from PIL import Image, ImageOps
    import io
    parts = [{"text": GEMINI_PROMPT}]
    for p in paths:
        img = ImageOps.exif_transpose(Image.open(p)).convert("RGB")
        img.thumbnail((1600, 1600))  # enough to read; keeps the request small
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(buf.getvalue()).decode()}})
    body = {"contents": [{"parts": parts}], "generationConfig": {"responseMimeType": "application/json", "temperature": 0}}
    models = [model] + [m for m in FALLBACK_MODELS if m != model]
    for wait in (5, 15, None):  # "high demand" usually passes in seconds; meanwhile try the backup model
        for m in models:
            try:
                r = requests.post(f"{GEMINI_URL}/models/{m}:generateContent", headers={"x-goog-api-key": key},
                                  json=body, timeout=90)
            except requests.RequestException as e:
                r, err = None, e
            if r is not None and r.status_code not in (429, 500, 502, 503, 504):
                break
        else:
            if wait is None:
                raise GeminiBusy(f"HTTP {r.status_code}" if r is not None else err.__class__.__name__)
            time.sleep(wait)
            continue
        break
    if not r.ok:  # e.g. bad key (400/403) or unknown model (404): say what Google said
        msg = (r.json().get("error", {}).get("message", "") if "json" in r.headers.get("content-type", "") else "")
        raise RuntimeError(f"HTTP {r.status_code}: {msg[:90]}")
    text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
    data = json.loads(text)
    if isinstance(data, list):
        data = data[0] if data else {}
    return {k: nfc(str(v)).strip() for k, v in data.items() if v not in (None, "")}


# ---------- one book ----------
def norm_key(s: str) -> str:
    return re.sub(r"[\s\-–:ঃ.,'\"]", "", nfc(s or "")).lower()


def process_book(photos: list[dict], settings: dict, find_duplicate) -> dict:
    """photos: [{id, path}] -> {"book": fields, "kinds": {photo_id: kind}, "problems": [...]}.

    find_duplicate(isbn13, title, authors) -> other book id or None.
    """
    reads = {p["id"]: read_photo(Path(p["path"]), p.get("kind")) for p in photos}
    for p in photos:  # a type the user chose on the PC beats the guess
        if p.get("kind") in ("cover", "details", "barcode"):
            reads[p["id"]]["kind"] = p["kind"]
    kinds = {pid: r["kind"] for pid, r in reads.items()}
    problems, book = [], {}

    bc = [i for r in reads.values() for i in r["barcode_isbns"]]
    det_text = "\n".join(r["text"] for r in reads.values() if r["kind"] == "details")
    cov_text = "\n".join(r["text"] for r in reads.values() if r["kind"] == "cover")
    ocr_isbns = find_isbns(det_text) or find_isbns(cov_text)

    if bc and ocr_isbns and bc[0] != ocr_isbns[0]:
        problems.append("Barcode and details-page ISBNs disagree")
    isbn = (bc or ocr_isbns or [""])[0]
    book["isbn_source"] = "barcode" if bc else "details" if ocr_isbns else ""

    book.update(parse_fields(det_text))  # gray-image text comes first, so its values win

    try:
        web = lookup_isbn(isbn) if isbn else {}  # LookupOffline propagates: the app retries the book later
    except LookupOffline:
        if not settings.get("offline"):
            raise
        web = {}
        problems.append("Couldn't check online (no internet). Use 'Read photos again' later")
    photo_is_bangla = bool(BENGALI.search(det_text + cov_text))
    web_title_latin = bool(web.get("title")) and not BENGALI.search(web["title"])

    gem = {}
    key = settings.get("gemini_key")
    # Gemini when nothing is online, or when online only has an English-spelling title of a Bangla book
    if key and (not web.get("title") or (web_title_latin and photo_is_bangla)):
        paths = [Path(p["path"]) for p in photos if kinds[p["id"]] != "barcode"]
        if paths:
            try:
                gem = gemini_read(paths, key, settings.get("gemini_model") or "gemini-flash-latest")
                book["read_by"] = "gemini"
            except GeminiBusy as e:
                if not settings.get("offline"):
                    raise  # the app puts the book back in the queue and tries again in a minute
                problems.append(f"Gemini was busy ({e}); used free OCR. Try 'Read photos again' later")
            except Exception as e:  # bad key, bad JSON...: fall back to OCR, never lose the book
                problems.append(f"Gemini failed ({e}); used free OCR" if str(e) else
                                f"Gemini failed ({e.__class__.__name__}); used free OCR")
        if not isbn and gem.get("isbn"):
            isbn = clean_isbn(gem["isbn"])
            book["isbn_source"] = "gemini" if isbn else ""
            web = lookup_isbn(isbn) if isbn else {}

    # merge: own copy beats web for printed facts (Gemini's reading beats Tesseract's); web fills the rest
    book.update({k: v for k, v in gem.items() if k != "isbn"})
    for k, v in web.items():
        if k == "cover_url":
            book["cover_url"] = v
            continue
        if k in ("title", "authors", "subtitle") and v and not BENGALI.search(v) and book.get(k) and BENGALI.search(book[k]):
            book.setdefault(f"{k}_en", v)  # web has a romanized title of a Bangla book
            continue
        if not book.get(k):
            book[k] = v
    if web:
        book["source"] = web.get("source", "web")
    elif gem:
        book["source"] = "gemini"
    else:
        book["source"] = "ocr"

    if not book.get("title"):
        guess = title_guess(cov_text) or title_guess(det_text)
        if guess:
            book["title"] = guess
    if not gem and any(r["kind"] != "barcode" and len(text_lines(r["text"])) < 2 for r in reads.values()):
        problems.append("Couldn't read text on a photo (decorative cover font or blurry photo)")
    if not book.get("title"):
        problems.append("No title found")
    elif not isbn and book["source"] == "ocr":
        problems.append("No ISBN; title read by OCR only, please check")
    elif book["source"] == "ocr":
        problems.append("Book not found online; details read by OCR only")

    if isbn:
        book["isbn13"], book["isbn10"] = isbn, isbn10_of(isbn)
    if BENGALI.search(book.get("title", "")):
        book.setdefault("language", "bn")

    dup = find_duplicate(book.get("isbn13", ""), book.get("title", ""), book.get("authors", ""))
    if dup:
        book["duplicate_of"] = dup
        problems.append(f"Possible duplicate of book #{dup}")
    return {"book": {k: nfc(v) if isinstance(v, str) else v for k, v in book.items()}, "kinds": kinds,
            "problems": problems}


# ---------- straighten (crop the book out of the photo) ----------
def _order(pts):
    import numpy as np
    pts = np.asarray(pts, np.float32).reshape(4, 2)
    s, d = pts.sum(1), np.diff(pts, axis=1).ravel()
    return np.float32([pts[s.argmin()], pts[d.argmin()], pts[s.argmax()], pts[d.argmax()]])  # tl, tr, br, bl


def _quad_edges(bgr):
    """Method A: strongest 4-sided outline from edges."""
    import cv2
    import numpy as np
    k = 900 / max(bgr.shape[:2])
    small = cv2.resize(bgr, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
    total, best = small.shape[0] * small.shape[1], None
    for lo, hi in ((30, 100), (60, 180), (10, 50)):
        e = cv2.dilate(cv2.Canny(gray, lo, hi), np.ones((3, 3), np.uint8), iterations=2)
        cs, _ = cv2.findContours(e, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for c in sorted(cs, key=cv2.contourArea, reverse=True)[:5]:
            if cv2.contourArea(c) < 0.15 * total:
                break
            hull = cv2.convexHull(c)
            ap = cv2.approxPolyDP(hull, 0.02 * cv2.arcLength(hull, True), True)
            a = cv2.contourArea(ap)
            if len(ap) == 4 and a < 0.97 * total and (best is None or a > best[0]):
                best = (a, ap)
    return None if best is None else _order(best[1]) / k


def _quad_grabcut(bgr):
    """Method B: separate the (roughly centred) book from the background, fit 4 corners."""
    import cv2
    import numpy as np
    k = 500 / max(bgr.shape[:2])
    small = cv2.resize(bgr, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    sh, sw = small.shape[:2]
    mask = np.zeros((sh, sw), np.uint8)
    cv2.grabCut(small, mask, (int(sw * .04), int(sh * .04), int(sw * .92), int(sh * .92)),
                np.zeros((1, 65)), np.zeros((1, 65)), 5, cv2.GC_INIT_WITH_RECT)
    fg = np.where((mask == 1) | (mask == 3), 255, 0).astype(np.uint8)
    fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))   # drop thin bits (fingers)
    fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, np.ones((15, 15), np.uint8))
    cs, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cs:
        return None
    c = max(cs, key=cv2.contourArea)
    hull = cv2.convexHull(c)
    q = None
    for eps in np.linspace(0.01, 0.08, 15):
        ap = cv2.approxPolyDP(hull, eps * cv2.arcLength(hull, True), True)
        if len(ap) == 4:
            q = _order(ap)
            break
        if len(ap) < 4:
            break
    if q is None:
        q = _order(cv2.boxPoints(cv2.minAreaRect(c)))
    if not 0.2 * sh * sw < cv2.contourArea(q) < 0.95 * sh * sw:
        return None
    return q / k


def _iou(a, b, shape):
    import cv2
    import numpy as np
    ma, mb = np.zeros(shape[:2], np.uint8), np.zeros(shape[:2], np.uint8)
    cv2.fillConvexPoly(ma, a.astype(np.int32), 1)
    cv2.fillConvexPoly(mb, b.astype(np.int32), 1)
    return (ma & mb).sum() / max(1, (ma | mb).sum())


def find_book_corners(path) -> tuple[list | None, bool]:
    """-> (corners [[x,y]*4] in photo pixels or None, confident).
    Confident only when two independent methods agree; otherwise it's just a starting guess for manual cropping."""
    import cv2
    import numpy as np
    from PIL import Image, ImageOps
    bgr = cv2.cvtColor(np.array(ImageOps.exif_transpose(Image.open(path)).convert("RGB")), cv2.COLOR_RGB2BGR)
    a, b = _quad_edges(bgr), _quad_grabcut(bgr)
    if a is not None and b is not None and _iou(a, b, bgr.shape) > 0.85:
        return a.round(1).tolist(), True
    guess = b if b is not None else a
    return (guess.round(1).tolist() if guess is not None else None), False


def straighten(path, corners, out_path):
    """Warp the 4-corner area of the photo into a flat rectangle and save it."""
    import cv2
    import numpy as np
    from PIL import Image, ImageOps
    bgr = cv2.cvtColor(np.array(ImageOps.exif_transpose(Image.open(path)).convert("RGB")), cv2.COLOR_RGB2BGR)
    tl, tr, br, bl = q = _order(corners)
    W = int(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl)))
    H = int(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr)))
    if W < 50 or H < 50:
        raise ValueError("crop too small")
    M = cv2.getPerspectiveTransform(q, np.float32([[0, 0], [W, 0], [W, H], [0, H]]))
    cv2.imwrite(str(out_path), cv2.warpPerspective(bgr, M, (W, H)), [cv2.IMWRITE_JPEG_QUALITY, 92])



# ---------- import: many photos without "Next book" taps ----------
W = r"(?<![A-Za-z]){}(?![A-Za-z])"  # whole word, so "feedback" isn't "back"
NAME_HINTS = [("cover", "cover|" + W.format("front") + "|প্রচ্ছদ"),
              ("details", "detail|copyright|imprint|" + W.format("info")),
              ("barcode", "barcode|isbn|" + W.format("back"))]


def kind_from_name(name: str) -> str | None:
    """User-named files (e.g. 'IMG_0012 cover.jpg') say what they are."""
    for kind, pat in NAME_HINTS:
        if re.search(pat, name or "", re.I):
            return kind
    return None


def photo_time(path) -> float | None:
    """When the photo was taken (EXIF), as a timestamp. None if the photo doesn't say."""
    from datetime import datetime
    from PIL import Image
    try:
        ex = Image.open(path).getexif()
        raw = ex.get_ifd(0x8769).get(0x9003) or ex.get(0x0132)  # DateTimeOriginal, else DateTime
        return datetime.strptime(str(raw).strip("\x00 "), "%Y:%m:%d %H:%M:%S").timestamp() if raw else None
    except Exception:
        return None


def quick_read(path) -> dict:
    """Fast first look for grouping: {kind, isbn}. One small OCR pass (the full reading happens later)."""
    import cv2
    v = load_variants(path)
    bc = barcode_isbns(v)
    if bc:
        return {"kind": "barcode", "isbn": bc[0]}
    g = v["gray"]
    k = min(1.0, 1800 / max(g.shape[:2]))
    text = ocr(cv2.resize(g, None, fx=k, fy=k, interpolation=cv2.INTER_AREA) if k < 1 else g)
    return {"kind": classify(text, False), "isbn": (find_isbns(text) or [None])[0]}


def group_photos(items: list[dict], gap: float = 90, cover_first: bool = False) -> list[int]:
    """Split a stream of photos into books. items (already in shooting order) have:
    kind, isbn, taken (timestamp or None), folder, split ('new' | 'join' | None = decide).
    Returns a group number per item.

    A new book starts when the user says so, or the folder changes (several folders = one book each;
    loose photos or a single shared folder are split by the rules below), or there's a long
    pause between shots, or a second cover / a different ISBN turns up. cover_first: every cover starts a book."""
    per_folder = len({it.get("folder") for it in items if it.get("folder")}) > 1  # several named folders: 1 each
    out, g, cur = [], -1, None
    for it in items:
        new = cur is None
        if not new and it.get("split") in ("new", "join"):
            new = it["split"] == "new"
        elif not new and (it.get("folder") or "") != cur["folder"]:
            new = True
        elif not new and per_folder and cur["folder"]:
            new = False
        elif not new:
            t, last = it.get("taken"), cur["last"]
            same_isbn = bool(it.get("isbn") and it["isbn"] == cur["isbn"])  # same book, whatever the clock says
            new = not same_isbn and ((t is not None and last is not None and t - last > gap)
                                     or (it["kind"] == "cover" and (cover_first or "cover" in cur["kinds"]))
                                     or bool(it.get("isbn") and cur["isbn"] and it["isbn"] != cur["isbn"]))
        if new:
            g += 1
            cur = {"folder": it.get("folder") or "", "kinds": set(), "isbn": None, "last": None}
        cur["kinds"].add(it["kind"])
        cur["isbn"] = cur["isbn"] or it.get("isbn")
        cur["last"] = it.get("taken") if it.get("taken") is not None else cur["last"]
        out.append(g)
    return out
