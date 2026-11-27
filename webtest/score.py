"""Score out/results.json + out/*.txt against inbox_web/truth.json."""
import difflib
import json
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.stdout.reconfigure(encoding="utf-8")
truth = json.loads((ROOT / "inbox_web/truth.json").read_text(encoding="utf-8"))
res = {r["book"]: r for r in json.loads((ROOT / "out/results.json").read_text(encoding="utf-8"))}
norm = lambda s: unicodedata.normalize("NFC", s or "").replace(" ", "").replace("-", "")


def best(needle, text):
    """Best fuzzy similarity of needle against any window of text of the same length."""
    n, t = norm(needle), norm(text)
    if not n:
        return None
    if n in t:
        return 1.0
    L = len(n)
    return max((difflib.SequenceMatcher(None, n, t[i:i + L]).ratio() for i in range(max(1, len(t) - L + 1))),
               default=0.0)


rows, tally = [], {}
for book, t in truth.items():
    r = res.get(book, {})
    text = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "out").glob(f"{book}_*.txt"))
    isbns = r.get("isbn_barcode", []) + r.get("isbn_ocr", [])
    got = {}
    got["isbn"] = (isbns[:1] == [t["isbn"]]) if t["isbn"] else (not isbns)   # no-ISBN books: must find none
    for f in ("title", "authors"):
        s = best(t.get(f), text)
        got[f] = None if s is None else s >= 0.85                            # text appears somewhere in OCR
    for f in ("publisher", "first_published", "cover_artist", "price"):
        if t.get(f):
            got[f] = (best(t[f], r.get(f, "")) or 0) >= 0.85                 # parsed into the right field
    for f, ok in got.items():
        if ok is not None:
            tally.setdefault(f, [0, 0])
            tally[f][0] += ok
            tally[f][1] += 1
    rows.append((book, got, r.get("photos", [])))

print(f"{'book':5} {'photos':24} " + " ".join(f"{f[:9]:>9}" for f in tally))
for book, got, photos in rows:
    print(f"{book:5} {','.join(photos):24} " + " ".join(
        f"{'-' if got.get(f) is None else ('OK' if got[f] else 'miss'):>9}" for f in tally))
print("\n" + "\n".join(f"{f:16} {a}/{b}" for f, (a, b) in tally.items()))
