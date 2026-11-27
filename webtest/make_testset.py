"""Build inbox_web/ for Phase 0: real covers (Wikimedia) + synthetic Bangla details pages & barcodes
made to look like phone photos. Ground truth goes to inbox_web/truth.json.

Synthetic pages use real ISBNs of Bangladeshi books (from Internet Archive metadata);
publishers/dates on them are made up for testing only.
"""
import json
import random
import shutil
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np
import zxingcpp
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "webtest_raw"
OUT = ROOT / "inbox_web"
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
BN = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")
rng = random.Random(7)

REAL = {  # folder: (raw file, truth)
    "r01": ("c01.jpg", {"title": "আল কুরআনের অলৌকিকতা", "authors": "মুফতী সুলতান মাহমুদ আশরাফী"}),
    "r02": ("c02.jpg", {"title": "শাহেরা খাতুন স্মারক গ্রন্থ", "authors": "অনুপ সাদি"}),
    "r03": ("c03.jpg", {"title": "সোজন বাদিয়ার ঘাট", "authors": "জসীমউদ্‌দীন"}),
    "r04": ("c04.jpg", {"title": "টুনটুনির বই", "authors": "উপেন্দ্রকিশোর রায়চৌধুরী"}),
    "r05": ("c06.jpg", {"title": "বলবিদ্যা ও বিচ্ছিন্ন গণিত", "authors": "আফসার উজ-জামান"}),
    "r06": ("c07.jpg", {"title": "অণুকথন কাব্যগ্রন্থ", "authors": "নাজমুল আহসান মুছলিমী"}),
    "r07": ("c08.jpg", {"title": "প্রীতি উপহার", "authors": "ফরিদ উদ্দিন খাঁ"}),
}

# Synthetic details pages. isbn_style: how the ISBN is printed.
SYN = [
    dict(id="s01", title="ওমেগা পয়েন্ট", authors="হুমায়ূন আহমেদ", isbn="9789844581869", publisher="অন্যপ্রকাশ",
         first_published="ফেব্রুয়ারি ১৯৯৭", cover_artist="ধ্রুব এষ", price="১৫০ টাকা", font="Nirmala UI", sep=":",
         isbn_style="latin_hyphen", barcode=True, harsh=False),
    dict(id="s02", title="ফাউন্টেনপেন", authors="হুমায়ূন আহমেদ", isbn="9789845020008", publisher="অন্যপ্রকাশ",
         first_published="ফেব্রুয়ারি ২০০৫", cover_artist="মাসুম রহমান", price="১২০ টাকা", font="Kalpurush", sep="ঃ",
         isbn_style="bangla", barcode=False, harsh=False),
    dict(id="s03", title="নক্ষত্রের রাত", authors="হুমায়ূন আহমেদ", isbn="9789848682562", publisher="সময় প্রকাশন",
         first_published="একুশে বইমেলা ২০০৮", cover_artist="সমর মজুমদার", price="২৫০ টাকা", font="Siyam Rupali", sep=":",
         isbn_style="latin_space", barcode=True, harsh=True),
    dict(id="s04", title="একাত্তরের চিঠি", authors="", isbn="9789848765005", publisher="প্রথমা প্রকাশন",
         first_published="মার্চ ২০০৯", cover_artist="কাইয়ুম চৌধুরী", price="৩০০ টাকা", font="Nirmala UI", sep="ঃ",
         isbn_style="bangla", barcode=False, harsh=True),
    dict(id="s05", title="রক্তেভেজা একাত্তর", authors="মেজর হাফিজ উদ্দিন আহমদ", isbn="9789844651241",
         publisher="সাহিত্য প্রকাশ", first_published="ডিসেম্বর ১৯৯৭", cover_artist="ধ্রুব এষ", price="২০০ টাকা",
         font="Kalpurush", sep=":", isbn_style="latin_hyphen", barcode=True, harsh=True),
    dict(id="s06", title="নদীর নাম মধুমতী", authors="রফিক আজাদ", isbn="", publisher="মুক্তধারা",
         first_published="বৈশাখ ১৩৮২", cover_artist="হাশেম খান", price="৬ টাকা", font="Siyam Rupali", sep=":",
         isbn_style="none", barcode=False, harsh=False),  # old book: no ISBN, has a phone-like number
]


def isbn_text(b):
    i = b["isbn"]
    hy = f"{i[:3]}-{i[3:6]}-{i[6:9]}-{i[9:12]}-{i[12]}"
    return {"latin_hyphen": f"ISBN {hy}", "latin_space": f"ISBN : {i[:3]} {i[3:6]} {i[6:12]} {i[12]}",
            "bangla": f"আইএসবিএন {b['sep']} {hy.translate(BN)}", "none": ""}[b["isbn_style"]]


def page_html(b):
    s = b["sep"]
    rows = [f"প্রথম প্রকাশ {s} {b['first_published']}",
            f"প্রকাশক {s} {b['publisher']}<br>৩৮/২ক বাংলাবাজার, ঢাকা ১১০০<br>ফোন {s} ০১৭১১-৫৪৩২১০",
            "স্বত্ব : লেখক",
            f"প্রচ্ছদ {s} {b['cover_artist']}",
            "মুদ্রণ : সালমানী প্রিন্টার্স, ঢাকা",
            f"মূল্য {s} {b['price']}"]
    if b["isbn"]:
        rows.append(isbn_text(b))
    body = "".join(f"<p>{r}</p>" for r in rows)
    by = f"<h2>{b['authors']}</h2>" if b["authors"] else ""
    return f"""<html><head><meta charset="utf-8"><style>
      body {{ margin:0; width:900px; height:1300px; background:#f7f2e7; font-family:'{b['font']}'; color:#222;
              display:flex; flex-direction:column; justify-content:flex-end; padding:0 110px 140px; box-sizing:border-box; }}
      h1 {{ font-size:40px; margin:0 0 6px }} h2 {{ font-size:26px; font-weight:normal; margin:0 0 50px }}
      p {{ font-size:21px; margin:0 0 14px; line-height:1.45 }}
    </style></head><body><h1>{b['title']}</h1>{by}{body}</body></html>"""


def render(html, png):
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / "p.html"
        f.write_text(html, encoding="utf-8")
        subprocess.run([EDGE, "--headless=new", "--disable-gpu", "--hide-scrollbars", f"--screenshot={png}",
                        "--window-size=900,1300", f.as_uri()], check=True, capture_output=True, timeout=60)


def barcode_png(isbn, png):
    img = zxingcpp.write_barcode_to_image(zxingcpp.create_barcode(isbn, zxingcpp.BarcodeFormat.EAN13), scale=4)
    bc = Image.fromarray(np.array(img)).convert("RGB")
    back = Image.new("RGB", (900, 1300), (40, 90, 120))  # coloured back cover
    pad = Image.new("RGB", (bc.width + 40, bc.height + 60), "white")
    pad.paste(bc, (20, 20))
    back.paste(pad, (450 - pad.width // 2, 950))
    back.save(png)


def phone_photo(src, dst, harsh):
    """Make a clean render look like a handheld phone photo."""
    img = cv2.imread(str(src))
    h, w = img.shape[:2]
    # put the page on a table and warp the perspective
    canvas = np.full((int(h * 1.25), int(w * 1.3), 3), (70, 95, 120), np.uint8)
    oy, ox = (canvas.shape[0] - h) // 2, (canvas.shape[1] - w) // 2
    canvas[oy:oy + h, ox:ox + w] = img
    j = (0.06 if harsh else 0.03) * w
    srcq = np.float32([[ox, oy], [ox + w, oy], [ox + w, oy + h], [ox, oy + h]])
    dstq = srcq + np.float32([[rng.uniform(-j, j), rng.uniform(-j, j)] for _ in range(4)])
    out = cv2.warpPerspective(canvas, cv2.getPerspectiveTransform(srcq, dstq), canvas.shape[1::-1],
                              borderValue=(70, 95, 120))
    # uneven light
    yy, xx = np.mgrid[0:out.shape[0], 0:out.shape[1]]
    shade = 1 - (0.35 if harsh else 0.15) * (xx / out.shape[1]) * (yy / out.shape[0])
    out = np.clip(out * shade[..., None], 0, 255).astype(np.uint8)
    out = cv2.GaussianBlur(out, (0, 0), 1.6 if harsh else 0.8)
    out = np.clip(out + np.random.default_rng(1).normal(0, 9 if harsh else 4, out.shape), 0, 255).astype(np.uint8)
    cv2.imwrite(str(dst), out, [cv2.IMWRITE_JPEG_QUALITY, 60 if harsh else 82])


def main():
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir()
    truth = {}
    for k, (f, t) in REAL.items():
        (OUT / k).mkdir()
        shutil.copy(RAW / f, OUT / k / "cover.jpg")
        truth[k] = {**t, "isbn": ""}
    # Code Swaraj: real CC0 book, cover + details page (clean scan) and a phone-style copy
    for k, harsh in (("r08", None), ("r09", True)):
        (OUT / k).mkdir()
        shutil.copy(RAW / "cs_p1.jpg", OUT / k / "cover.jpg")
        if harsh is None:
            shutil.copy(RAW / "cs_p4.jpg", OUT / k / "details.jpg")
        else:
            phone_photo(RAW / "cs_p4.jpg", OUT / k / "details.jpg", harsh)
        truth[k] = {"title": "কোড স্বরাজ", "authors": "কার্ল মালামুদ", "isbn": "9781892628152",
                    "publisher": "Public.Resource.Org"}
    with tempfile.TemporaryDirectory() as tmp:
        for b in SYN:
            d = OUT / b["id"]
            d.mkdir()
            clean = Path(tmp) / f"{b['id']}.png"
            render(page_html(b), clean)
            phone_photo(clean, d / "details.jpg", b["harsh"])
            if b["barcode"]:
                bc = Path(tmp) / f"{b['id']}_bc.png"
                barcode_png(b["isbn"], bc)
                phone_photo(bc, d / "barcode.jpg", b["harsh"])
            truth[b["id"]] = {k: b[k] for k in ("title", "authors", "isbn", "publisher", "first_published",
                                                "cover_artist", "price")}
    (OUT / "truth.json").write_text(json.dumps(truth, ensure_ascii=False, indent=1), encoding="utf-8")
    print("built", len(truth), "books in", OUT)


if __name__ == "__main__":
    main()
