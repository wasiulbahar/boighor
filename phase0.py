"""Phase 0: how well does free OCR read our (mostly Bangla) books?

Usage:
    python phase0.py inbox        # inbox/<book>/cover.jpg, details.jpg, barcode.jpg (any subset)

Writes out/report.md, out/results.json and out/<book>_<photo>.txt (raw OCR text).
"""
import json
import sys
from pathlib import Path

from pipeline import LABELS, barcode_isbns, find_isbns, load_variants, ocr, parse_fields, text_lines

HERE = Path(__file__).parent
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}


def kind_of(photo: Path) -> str:
    name = photo.stem.lower()
    return "cover" if "cover" in name else "barcode" if "barcode" in name else "details"


def run(inbox: Path):
    out_dir = HERE / "out"
    out_dir.mkdir(exist_ok=True)
    rows = []
    for book in sorted(p for p in inbox.iterdir() if p.is_dir()):
        r = {"book": book.name, "photos": [], "isbn_barcode": [], "isbn_ocr": [], "title_guess": ""}
        for photo in sorted(p for p in book.iterdir() if p.suffix.lower() in IMG_EXT):
            kind = kind_of(photo)
            r["photos"].append(kind)
            v = load_variants(photo)
            r["isbn_barcode"] += [i for i in barcode_isbns(v) if i not in r["isbn_barcode"]]
            if kind == "barcode":
                continue
            text = "\n".join(ocr(img) for img in v.values())
            (out_dir / f"{book.name}_{kind}.txt").write_text(text, encoding="utf-8")
            r["isbn_ocr"] += [i for i in find_isbns(text) if i not in r["isbn_ocr"]]
            if kind == "details":
                r.update(parse_fields(text))
            elif not r["title_guess"]:
                r["title_guess"] = (text_lines(text) or [""])[0]
        rows.append(r)
        print(f"{book.name}: barcode={r['isbn_barcode']} ocr={r['isbn_ocr']}")

    cols = ["book", "photos", "isbn_barcode", "isbn_ocr", "title_guess", *LABELS]
    fmt = lambda v: ", ".join(v) if isinstance(v, list) else str(v or "").replace("|", "/")
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join(fmt(r.get(c)) for c in cols) + " |" for r in rows]
    isbn_any = sum(bool(r["isbn_barcode"] or r["isbn_ocr"]) for r in rows)
    summary = [f"# Phase 0 OCR report ({len(rows)} books)", "",
               f"- ISBN found: {isbn_any}/{len(rows)}",
               *[f"- {f} found: {sum(f in r for r in rows)}/{len(rows)}" for f in LABELS], ""]
    (out_dir / "report.md").write_text("\n".join(summary + lines) + "\n", encoding="utf-8")
    (out_dir / "results.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nReport: {out_dir / 'report.md'}")


if __name__ == "__main__":
    run(Path(sys.argv[1])) if len(sys.argv) == 2 else print(__doc__)
