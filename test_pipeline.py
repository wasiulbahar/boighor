"""Self-checks for the parts most likely to break quietly. Run: python test_pipeline.py"""
import pipeline as p


def test_isbn():
    assert p.isbn_ok("9780306406157") and p.isbn_ok("0306406152")
    assert not p.isbn_ok("9780306406158")
    assert p.to_isbn13("0306406152") == "9780306406157"
    assert p.isbn10_of("9780306406157") == "0306406152"
    assert p.isbn10_of("9781892628152") == "1892628155"
    assert p.find_isbns("ISBN: ৯৭৮-০-৩০৬-৪০৬১৫-৭") == ["9780306406157"]   # Bangla digits
    assert p.find_isbns("ISBN 0-306-40615-2 মূল্য ২০০") == ["9780306406157"]
    assert p.find_isbns("ফোন: 01711-123456") == []                           # phone number isn't an ISBN
    assert p.find_isbns("01913 680010") == []                                # trimmed it'd pass ISBN-10
    assert p.find_isbns("ISBN 978-1-892626- 15-2") == []                     # OCR misread fails the check
    assert p.find_isbns("1892628155") == [] and p.find_isbns("ISBN 1892628155") == ["9781892628152"]
    assert p.clean_isbn("৯৭৮-০-৩০৬-৪০৬১৫-৭") == "9780306406157" and p.clean_isbn("123") == ""


def test_fields_and_classify():
    page = "প্রকাশক : অন্যপ্রকাশ\nপ্রথম প্রকাশঃ ফেব্রুয়ারি ২০০৫\nপ্রচ্ছদ: ধ্রুব এষ\nমূল্য : ২৫০ টাকা"
    assert p.parse_fields(page) == {"publisher": "অন্যপ্রকাশ", "first_published": "ফেব্রুয়ারি ২০০৫",
                                    "cover_artist": "ধ্রুব এষ", "price": "২৫০ টাকা", "year": "2005"}
    assert p.classify(page, False) == "details"
    assert p.classify("নক্ষত্রের রাত\nহুমায়ূন আহমেদ", False) == "cover"
    assert p.classify("", True) == "barcode"
    assert p.title_guess("SGA AUT\nদা\nআল কুরআনের অলৌকিকতা") == "আল কুরআনের অলৌকিকতা"
    # Latin-only garbage ("SGA AUT") can't be told from a real English title; such books are still flagged
    assert p.title_guess("The Remains of the Day\nKazuo Ishiguro") == "The Remains of the Day"
    assert p.title_guess("iff\nক্র") == ""                     # too short in either script
    # English cover read with ben+eng: stray Bangla-looking noise must not become the title
    assert p.title_guess("রণ পো\nPRISONERS\nOF GEOGRAPHY\nTEN MAPS THAT TELL YOU") == "PRISONERS"


def test_details_page():
    """A real Bangla imprint page (labels in one column, values in the next), as rebuilt row by row."""
    rows = "\n".join([
        "ঠার : বেদে জনগোষ্ঠীর ভাষা", "হাবিবুর রহমান", "লেখক",
        "প্রকাশক এবং স্বত্বাধিকারীর লিখিত অনুমতি ছাড়া এই বইয়ের কোনো অংশের",
        "প্রকাশক  পাঞ্জেরী পাবলিকেশন্স লি.", "৪৩ শিল্পাচার্য জয়নুল আবেদিন সড়ক",
        "ফোন  ৮৮০ ২ ৪৭১১৭৬৬৮", "প্রকাশকাল  প্রথম প্রকাশ : ফেব্রুয়ারি ২০২২", "প্রচ্ছদ  রাজীব রাজু",
        "অঙ্গসজ্জা  মো. আল-আমিন", "মুদ্রণ  বারতোপা প্রিন্টার্স লি.", "মূল্য  ৮০০ টাকা",
        "Thar: Bede Janagoshthir Bhasha", "by Habibur Rahman", "Cover Design by Rajib Raju",
        "First Published in February 2022", "by Panjeree Publications Ltd.", "MRP : Taka 800 / US $ 40",
        "ISBN : 978-984-634-507-0"])
    f = p.parse_fields(rows)
    assert f == {"publisher": "পাঞ্জেরী পাবলিকেশন্স লি.", "first_published": "ফেব্রুয়ারি ২০২২",
                 "cover_artist": "রাজীব রাজু", "printer": "বারতোপা প্রিন্টার্স লি.", "price": "৮০০ টাকা",
                 "title": "ঠার : বেদে জনগোষ্ঠীর ভাষা", "authors": "হাবিবুর রহমান",
                 "title_en": "Thar: Bede Janagoshthir Bhasha", "authors_en": "Habibur Rahman", "year": "2022"}, f
    # "দ্বিতীয় মুদ্রণ" is an edition, a bare "মুদ্রণ" is the printer; English editions too
    f = p.parse_fields("\n".join(["দ্বিতীয় মুদ্রণ : মার্চ ২০২৩", "মুদ্রণ : সালমানী প্রিন্টার্স", "সম্পাদনা : আনিসুজ্জামান"]))
    assert f["edition"] == "দ্বিতীয় মুদ্রণ: মার্চ ২০২৩" and f["printer"] == "সালমানী প্রিন্টার্স"
    assert f["editor"] == "আনিসুজ্জামান" and f["year"] == "2023"
    assert p.parse_fields("\n".join(["Second Edition: 2019", "Printed by Star Press"]))["edition"] == "Second Edition: 2019"
    # columns: Tesseract reads labels and values as separate lines; positions put them back on one row
    head = ["level", "page", "block", "par", "line", "word", "left", "top", "width", "height", "conf", "text"]
    words = [(5, 1, 1, 1, 1, 1, 100, 500, 80, 30, 90, "প্রকাশক"),
             (5, 1, 1, 1, 2, 1, 100, 560, 90, 30, 90, "মূল্য"),
             (5, 1, 2, 1, 1, 1, 300, 502, 120, 30, 90, "অন্যপ্রকাশ"),
             (5, 1, 2, 1, 2, 1, 300, 561, 60, 30, 90, "২৫০"),
             (5, 1, 2, 1, 2, 2, 370, 561, 60, 30, 90, "টাকা")]
    tsv = "\n".join("\t".join(map(str, r)) for r in [head] + words)
    assert p.rows_from_tsv(tsv) == "\n".join(["প্রকাশক  অন্যপ্রকাশ", "মূল্য  ২৫০ টাকা"])



def test_merge(monkeypatch_reads=None):
    """process_book merge rules without OCR/network: fake the photo reader and web lookup."""
    reads = {
        1: {"kind": "barcode", "barcode_isbns": ["9789844581869"], "text": ""},
        2: {"kind": "details", "barcode_isbns": [],
            "text": "ওমেগা পয়েন্ট\nহুমায়ূন আহমেদ\nপ্রকাশক : অন্যপ্রকাশ\nISBN 978-984-458-186-9"},
    }
    orig_read, orig_lookup = p.read_photo, p.lookup_isbn
    p.read_photo = lambda path, kind=None: {**reads[int(path.name)], **({"kind": kind} if kind else {})}
    p.lookup_isbn = lambda isbn: {"title": "Omega Point", "publisher": "Anyaprokash", "pages": 120, "source": "openlibrary"}
    try:
        # user said photo 2 is a cover: that wins over the guess
        r = p.process_book([{"id": 1, "path": "1"}, {"id": 2, "path": "2", "kind": "cover"}], {}, lambda *a: None)
        assert r["kinds"][2] == "cover"
        r = p.process_book([{"id": 1, "path": "1"}, {"id": 2, "path": "2"}], {}, lambda *a: None)
        b = r["book"]
        assert b["isbn13"] == "9789844581869" and b["isbn_source"] == "barcode"
        assert b["publisher"] == "অন্যপ্রকাশ"            # printed in the book beats web
        assert b["pages"] == 120                          # web fills gaps
        assert b["title"] == "Omega Point" or b["title"] == "ওমেগা পয়েন্ট"
        assert r["kinds"] == {1: "barcode", 2: "details"}
        assert r["problems"] == [], r["problems"]

        # disagreeing ISBNs + duplicate + nothing online
        reads[2]["text"] = "প্রকাশক : অন্যপ্রকাশ\nISBN 978-984-502-000-8"
        p.lookup_isbn = lambda isbn: {}
        r = p.process_book([{"id": 1, "path": "1"}, {"id": 2, "path": "2"}], {}, lambda *a: 7)
        assert "Barcode and details-page ISBNs disagree" in r["problems"]
        assert "Possible duplicate of book #7" in r["problems"]
        assert r["book"]["isbn13"] == "9789844581869"   # barcode wins

        # cover only, no ISBN, no Gemini: title guessed, flagged
        reads.clear()
        reads[3] = {"kind": "cover", "barcode_isbns": [], "text": "প্রীতি উপহার\nফরিদ উদ্দিন খাঁ"}
        r = p.process_book([{"id": 3, "path": "3"}], {}, lambda *a: None)
        assert r["book"]["title"] == "প্রীতি উপহার" and r["book"]["source"] == "ocr"
        assert any("OCR only" in x for x in r["problems"])

        # Gemini hard failure (e.g. bad key) falls back to OCR, never raises
        orig_gem = p.gemini_read
        p.gemini_read = lambda *a: (_ for _ in ()).throw(RuntimeError("HTTP 403: API key not valid"))
        r = p.process_book([{"id": 3, "path": "3"}], {"gemini_key": "x"}, lambda *a: None)
        assert "Gemini failed (HTTP 403: API key not valid); used free OCR" in r["problems"]
        assert r["book"]["title"] == "প্রীতি উপহার"
        # Gemini busy (503): raised so the app retries later; on the last attempt it falls back with a note
        p.gemini_read = lambda *a: (_ for _ in ()).throw(p.GeminiBusy("HTTP 503"))
        try:
            p.process_book([{"id": 3, "path": "3"}], {"gemini_key": "x"}, lambda *a: None)
            raise AssertionError("expected GeminiBusy")
        except p.GeminiBusy:
            pass
        r = p.process_book([{"id": 3, "path": "3"}], {"gemini_key": "x", "offline": True}, lambda *a: None)
        assert any("Gemini was busy (HTTP 503)" in x for x in r["problems"])
        p.gemini_read = orig_gem

        # no internet: process_book raises LookupOffline (app retries); in offline mode it flags instead
        reads[3] = {"kind": "details", "barcode_isbns": [], "text": "ISBN 978-0-306-40615-7"}
        def offline(isbn):
            raise p.LookupOffline()
        p.lookup_isbn = offline
        try:
            p.process_book([{"id": 3, "path": "3"}], {}, lambda *a: None)
            raise AssertionError("expected LookupOffline")
        except p.LookupOffline:
            pass
        r = p.process_book([{"id": 3, "path": "3"}], {"offline": True}, lambda *a: None)
        assert any("no internet" in x for x in r["problems"]) and r["book"]["isbn13"] == "9780306406157"
    finally:
        p.read_photo, p.lookup_isbn = orig_read, orig_lookup


def test_gemini_retry():
    """503 twice then OK -> succeeds; 503 three times -> GeminiBusy. No real network, no waiting."""
    import json as j
    import tempfile
    from pathlib import Path
    from PIL import Image

    class R:
        def __init__(self, code, data=None):
            self.status_code, self.ok, self._d = code, code == 200, data
            self.headers = {"content-type": "application/json"}

        def json(self):
            return self._d or {"error": {"message": "busy"}}

    ok = R(200, {"candidates": [{"content": {"parts": [{"text": j.dumps({"title": "বই"})}]}}]})
    img = Path(tempfile.mkdtemp()) / "a.jpg"
    Image.new("RGB", (50, 50)).save(img)
    orig_post, orig_sleep = p.requests.post, p.time.sleep
    p.time.sleep = lambda s: None
    try:
        urls = []
        def post(url, **k):
            urls.append(url.split("/models/")[1].split(":")[0])
            return replies.pop(0)
        p.requests.post = post
        # chosen model busy, backup model answers straight away (no waiting)
        replies = [R(503), ok]
        assert p.gemini_read([img], "k", "m") == {"title": "বই"}
        assert urls == ["m", "gemini-flash-lite-latest"]
        # both busy, then the chosen model recovers on the next round
        replies = [R(503), R(503), ok]
        assert p.gemini_read([img], "k", "m") == {"title": "বই"}
        # busy on every try -> GeminiBusy (app re-queues the book)
        p.requests.post = lambda *a, **k: R(503)
        try:
            p.gemini_read([img], "k", "m")
            raise AssertionError("expected GeminiBusy")
        except p.GeminiBusy:
            pass
        p.requests.post = lambda *a, **k: R(403)
        try:
            p.gemini_read([img], "k", "m")
            raise AssertionError("expected RuntimeError")
        except RuntimeError as e:
            assert "HTTP 403" in str(e)
    finally:
        p.requests.post, p.time.sleep = orig_post, orig_sleep


def test_grouping():
    """Photos taken earlier, no 'Next book' taps: split them into books."""
    def it(kind, t=None, isbn=None, folder="", split=None):
        return {"kind": kind, "taken": t, "isbn": isbn, "folder": folder, "split": split}
    # 3 books shot ~10 s apart inside a book, 2 minutes between books
    shots = [it("cover", 0), it("details", 10), it("barcode", 20, "9780306406157"),
             it("cover", 140), it("barcode", 150, "9789844581869"),
             it("details", 300), it("cover", 312)]
    assert p.group_photos(shots) == [0, 0, 0, 1, 1, 2, 2]
    # no times at all (e.g. iPhone gallery): a second cover or a different ISBN starts a new book
    shots = [it("cover"), it("details"), it("cover"), it("barcode", isbn="9780306406157"),
             it("barcode", isbn="9789844581869"), it("details")]
    assert p.group_photos(shots) == [0, 0, 1, 1, 2, 2]
    # "every book starts with its cover"
    assert p.group_photos([it("details"), it("cover"), it("details"), it("cover")], cover_first=True) == [0, 1, 1, 2]
    # one folder per book wins over everything else
    shots = [it("cover", 0, folder="a"), it("cover", 999, folder="a"), it("details", 5, folder="b")]
    assert p.group_photos(shots) == [0, 0, 1]
    # everything in ONE folder (e.g. "Books\\") is not one giant book: the normal rules apply inside it
    shots = [it("cover", 0, folder="Books"), it("details", 5, folder="Books"), it("cover", 400, folder="Books")]
    assert p.group_photos(shots) == [0, 0, 1]
    # loose photos next to book folders are still split by the rules
    shots = [it("cover", 0), it("cover", 400), it("cover", 1, folder="a"), it("details", 900, folder="a"),
             it("cover", 2, folder="b")]
    assert p.group_photos(shots) == [0, 1, 2, 2, 3]
    # same ISBN = same book, even with a long pause (or clocks that disagree)
    shots = [it("details", 0, "9780306406157"), it("barcode", 9999, "9780306406157")]
    assert p.group_photos(shots) == [0, 0]
    # the user's fixes: split here / join with previous
    shots = [it("cover", 0), it("details", 5, split="new"), it("cover", 500, split="join")]
    assert p.group_photos(shots) == [0, 1, 1]


def test_photo_time():
    import tempfile
    from datetime import datetime
    from pathlib import Path
    from PIL import Image
    f = Path(tempfile.mkdtemp()) / "a.jpg"
    exif = Image.Exif()
    exif.get_ifd(0x8769)[0x9003] = "2025:03:14 10:20:30"
    Image.new("RGB", (10, 10)).save(f, exif=exif)
    assert p.photo_time(f) == datetime(2025, 3, 14, 10, 20, 30).timestamp()
    Image.new("RGB", (10, 10)).save(f)
    assert p.photo_time(f) is None
    assert [p.kind_from_name(n) for n in ["IMG_1 back.jpg", "feedback.jpg", "book_FRONT.JPG", "details-2.jpg",
                                          "IMG_0042.HEIC", "প্রচ্ছদ.jpg"]] == ["barcode", None, "cover", "details", None, "cover"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
