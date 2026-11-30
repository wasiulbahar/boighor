"""End-to-end check through the same HTTP API the phone uses. Run: python test_app.py

Uses a throwaway data folder, uploads inbox_web/ books (if present), processes them, checks
review flow, Excel export, and that an upgrade (new VERSION) keeps the data and makes a backup.
"""
import io
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

tmp = tempfile.mkdtemp(prefix="boighor-test-")
os.environ["BOIGHOR_DATA"] = tmp
import app as A  # noqa: E402  (must come after BOIGHOR_DATA is set)

sys.stdout.reconfigure(encoding="utf-8")
HERE = Path(__file__).parent


def main():
    # an "old version" database missing most columns, with one finished book in it
    Path(tmp).mkdir(exist_ok=True)
    with sqlite3.connect(A.DB) as c:
        c.execute("CREATE TABLE books (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, status TEXT)")
        c.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("INSERT INTO books (title, status) VALUES ('পুরনো বই', 'final')")
        c.execute("INSERT INTO settings VALUES ('app_version', '0.0.9')")
    A.init_db()
    A.set_setting("photos_folder", str(Path(tmp) / "Pictures-Boighor"))  # never touch the real Pictures folder
    assert A.q("SELECT title FROM books WHERE id=1", one=True)["title"] == "পুরনো বই", "old data lost"
    assert list((Path(tmp) / "backups").glob("library-before-*.db")), "no backup before upgrade"
    assert {"isbn13", "shelf", "problems"} <= {r[1] for r in A.q("PRAGMA table_info(books)")}
    print("ok upgrade keeps data + backup")

    c = A.app.test_client()
    inbox = HERE / "inbox_web"
    truth = json.loads((inbox / "truth.json").read_text(encoding="utf-8"))
    ids = {}
    for name in sorted(truth):
        bid = c.get("/api/current").json["id"]
        for f in sorted((inbox / name).glob("*.jpg")):
            r = c.post(f"/api/books/{bid}/photos", data={"photo": (io.BytesIO(f.read_bytes()), "p.jpg")})
            assert r.status_code == 200, r.data
        assert c.post(f"/api/books/{bid}/close").status_code == 200
        ids[name] = bid
    # empty book can't be closed; non-image rejected
    bid = c.get("/api/current").json["id"]
    assert c.post(f"/api/books/{bid}/close").status_code == 400
    assert c.post(f"/api/books/{bid}/photos", data={"photo": (io.BytesIO(b"nope"), "x.jpg")}).status_code == 400
    print("ok uploads", len(ids), "books")

    while (row := A.q("SELECT id FROM books WHERE status='queued' ORDER BY id LIMIT 1", one=True)):
        A.run("UPDATE books SET status='processing' WHERE id=?", (row["id"],))
        A.process_one(row["id"])

    print(f"\n{'book':5} {'status':7} {'isbn':14} title / problems")
    hits = 0
    for name, bid in ids.items():
        b = A.q("SELECT * FROM books WHERE id=?", (bid,), one=True)
        t = truth[name]
        isbn_ok = (b["isbn13"] or "") == t["isbn"]
        hits += isbn_ok
        print(f"{name:5} {b['status']:7} {(b['isbn13'] or '-'):14} {b['title'] or '-'}  {json.loads(b['problems'])}"
              f"{'' if isbn_ok else '  <-- ISBN expected ' + (t['isbn'] or 'none')}")
        assert b["status"] in ("review", "final")
        kinds = [p["kind"] for p in A.photos_of(bid)]
        assert all(kinds), "every photo classified"
    print(f"\nISBN right: {hits}/{len(ids)}")

    # review flow: finalise first review book, it disappears from review
    r = c.get("/review")
    if "/book/" in r.location:
        rid = int(r.location.split("/book/")[1].split("?")[0])
        c.post(f"/book/{rid}", data={"action": "finalise_next", "review": "1", "title": "ঠিক করা নাম", "rating": "4"})
        b = A.q("SELECT * FROM books WHERE id=?", (rid,), one=True)
        assert b["status"] == "final" and b["title"] == "ঠিক করা নাম" and b["rating"] == "4"
        A.process_one(rid)  # "Read photos again" must keep the user's title
        assert A.q("SELECT title FROM books WHERE id=?", (rid,), one=True)["title"] == "ঠিক করা নাম"
        print("ok review finalise; re-reading keeps user edits")

    # reopen a book to add a photo, then it gets requeued on close
    first = list(ids.values())[0]
    j = c.post(f"/api/books/{first}/reopen").json
    assert j["id"] == first
    assert c.post(f"/api/books/{first}/close").status_code == 200
    assert A.q("SELECT status FROM books WHERE id=?", (first,), one=True)["status"] == "queued"
    print("ok reopen")

    # pages render, export works
    for url in ["/", "/phone", "/settings", f"/book/{first}", "/?q=হুমায়ূন", "/qr.png", "/manifest.json",
                "/icon-180.png", "/icon-512.png", "/favicon.ico"]:
        assert c.get(url).status_code == 200, url
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(c.get("/export.xlsx").data))
    rows = list(wb.active.values)
    assert rows[0][:2] == ("id", "title") and len(rows) >= len(ids)
    assert any(r[1] == "পুরনো বই" for r in rows[1:]), "Bangla text intact in Excel"
    print("ok pages + Excel export,", len(rows) - 1, "rows")

    # live barcode scan: a barcode photo decodes, a non-barcode photo doesn't
    if (inbox / "s01" / "barcode.jpg").exists():
        assert c.post("/api/scan", data=(inbox / "s01" / "barcode.jpg").read_bytes()).json["isbn"] == "9789844581869"
        assert c.post("/api/scan", data=(inbox / "r02" / "cover.jpg").read_bytes()).json["isbn"] is None
    assert c.post("/api/scan", data=b"junk").status_code == 400
    print("ok live barcode scan")

    # a just-uploaded (unprocessed) book already shows its photo as the cover
    bid = c.get("/api/current").json["id"]
    c.post(f"/api/books/{bid}/photos", data={"photo": (io.BytesIO((inbox / "r02" / "cover.jpg").read_bytes()), "p.jpg")})
    assert c.get(f"/cover/{bid}").status_code == 302
    print("ok cover before processing")

    # no internet: the book is retried later, not marked "not found"
    import pipeline
    orig = pipeline.lookup_isbn
    pipeline.lookup_isbn = lambda isbn: (_ for _ in ()).throw(pipeline.LookupOffline())
    try:
        A.run("UPDATE books SET status='processing' WHERE id=?", (ids["s02"],))
        A.process_one(ids["s02"])
        b = A.q("SELECT status, attempts, retry_at FROM books WHERE id=?", (ids["s02"],), one=True)
        assert b["status"] == "queued" and b["attempts"] == "1" and float(b["retry_at"]) > __import__("time").time()
    finally:
        pipeline.lookup_isbn = orig
    A.process_one(ids["s02"])
    assert A.q("SELECT status FROM books WHERE id=?", (ids["s02"],), one=True)["status"] in ("review", "final")
    print("ok offline retry")

    # straighten: auto on the clean synthetic page; manual crop + "don't crop"; Pictures folder follows along
    s03 = A.photos_of(ids["s03"])
    det = next(p for p in s03 if p["kind"] == "details")
    assert det["crop_by"] == "auto" and det["crop"], "clean page should be straightened automatically"
    r02 = A.photos_of(ids["r02"])[0]
    assert c.post(f"/photo/{r02['id']}/crop", json={"corners": [[10, 10], [500, 12], [505, 700], [8, 690]]}).status_code == 200
    p = A.q("SELECT * FROM photos WHERE id=?", (r02["id"],), one=True)
    from PIL import Image
    assert p["crop_by"] == "user" and Image.open(A.PHOTOS / p["crop"]).size[0] in range(480, 505)
    assert c.post(f"/photo/{r02['id']}/crop", json={"corners": "x"}).status_code == 400
    A.process_one(ids["r02"])  # re-reading must keep the user's crop
    assert A.q("SELECT crop_by FROM photos WHERE id=?", (r02["id"],), one=True)["crop_by"] == "user"
    folder = A.photos_folder()
    d = next(folder.glob(f"{ids['r02']:04d} - *"))
    assert (d / "cover.jpg").exists() and (d / "cover (straightened).jpg").exists()
    assert os.stat(d / "cover.jpg").st_nlink == 2, "should be a hard link (no extra space)"
    c.post(f"/photo/{r02['id']}/crop", json={"off": True})
    assert not (d / "cover (straightened).jpg").exists()
    # title change renames the folder; deleting the book removes it
    c.post(f"/book/{ids['r02']}", data={"action": "save", "title": "নতুন: নাম/?"})
    assert (folder / f"{ids['r02']:04d} - নতুন_ নাম__").is_dir()
    c.post(f"/book/{ids['r02']}", data={"action": "delete"})
    assert not list(folder.glob(f"{ids['r02']:04d} - *"))
    print("ok straighten + Pictures folder")

    # rotate / flip: the photo itself turns, crop is reset, the book is read again
    ph = A.photos_of(ids["s04"])[0]
    from PIL import Image
    w0, h0 = Image.open(A.PHOTOS / ph["file"]).size
    assert c.post(f"/photo/{ph['id']}/rotate", json={"op": "left"}).status_code == 200
    ph2 = A.q("SELECT * FROM photos WHERE id=?", (ph["id"],), one=True)
    assert Image.open(A.PHOTOS / ph2["file"]).size == (h0, w0) and ph2["file"] != ph["file"] and not ph2["crop"]
    assert not (A.PHOTOS / ph["file"]).exists(), "old file removed"
    assert c.post(f"/photo/{ph['id']}/rotate", json={"op": "sideways"}).status_code == 400
    assert A.q("SELECT status FROM books WHERE id=?", (ids["s04"],), one=True)["status"] == "queued"
    A.process_one(ids["s04"])
    print("ok rotate / flip")

    # choosing a photo's type on the PC sticks through re-reading
    s05 = A.photos_of(ids["s05"])
    det = next(p for p in s05 if p["kind"] == "details")
    assert c.post(f"/photo/{det['id']}/kind", json={"kind": "cover"}).status_code == 200
    assert c.post(f"/photo/{det['id']}/kind", json={"kind": "nonsense"}).status_code == 400
    assert c.get(f"/api/book/{ids['s05']}/status").json["status"] == "queued"
    A.process_one(ids["s05"])
    p = A.q("SELECT kind, kind_by FROM photos WHERE id=?", (det["id"],), one=True)
    assert (p["kind"], p["kind_by"]) == ("cover", "user")
    d = next(A.photos_folder().glob(f"{ids['s05']:04d} - *"))
    assert (d / "cover.jpg").exists()
    print("ok choose photo type")

    # import: photos taken earlier, all in one go, no "Next book" taps -> grouped into books by time
    books_before = A.q("SELECT COUNT(*) n FROM books", one=True)["n"]
    picks = ["s01", "s02", "s03", "r08"]
    t0 = 1_700_000_000_000  # ms; ~10 s between a book's photos, 5 minutes between books
    for bi, name in enumerate(picks):
        for pi, f in enumerate(sorted((inbox / name).glob("*.jpg"))):
            r = c.post("/api/import/upload", data={"photo": (io.BytesIO(f.read_bytes()), f"IMG_{bi}{pi}.jpg"),
                                                   "mtime": str(t0 + bi * 300_000 + pi * 10_000)})
            assert r.status_code == 200 and not r.json.get("dup"), r.data
    again = c.post("/api/import/upload", data={"photo": (io.BytesIO((inbox / "s02/details.jpg").read_bytes()), "x.jpg")})
    assert again.json.get("dup"), "same photo twice must be skipped"
    assert c.post("/api/import/upload", data={"photo": (io.BytesIO(b"nope"), "x.jpg")}).status_code == 400
    assert c.post("/api/import/commit").status_code == 409, "must wait until photos are looked at"
    while A.import_step():
        pass
    st = c.get("/api/import/state").json
    assert [len(g) for g in st["groups"]] == [2, 1, 2, 2], st["groups"]
    assert st["groups"][0][1]["isbn"] == "9789844581869" or st["groups"][0][0]["isbn"] == "9789844581869"
    # user fixes: split the first book, then join it back
    second = st["groups"][0][1]["id"]
    c.post(f"/api/import/item/{second}", json={"split": "new"})
    assert len(c.get("/api/import/state").json["groups"]) == 5
    c.post(f"/api/import/item/{second}", json={"split": None})
    assert c.get("/import").status_code == 200
    made = c.post("/api/import/commit").json["books"]
    assert made == 4 and A.q("SELECT COUNT(*) n FROM books", one=True)["n"] == books_before + 4
    assert not c.get("/api/import/state").json["groups"], "staging emptied after adding"
    again = c.post("/api/import/upload", data={"photo": (io.BytesIO((inbox / "s01/details.jpg").read_bytes()), "y.jpg")})
    assert again.json.get("dup"), "photos already added are never imported twice"
    print("ok import: 4 books from 7 loose photos")

    # Telegram bot (Telegram itself faked): linking, album = one book, loose photos + Next, results, commands
    sent, real_tg, real_dl = [], A.tg, A.tg_download

    def fake_tg(method, token=None, files=None, _timeout=30, **params):
        sent.append((method, params, files))
        return {"username": "test_bot"} if method == "getMe" else {}
    pics = {"cov": inbox / "r02" / "cover.jpg", "det": inbox / "s01" / "details.jpg"}
    A.tg, A.tg_download = fake_tg, lambda fid: pics[fid].read_bytes()
    try:
        A.set_setting("telegram_token", "1:fake")
        A.set_setting("telegram_bot", "test_bot")
        A.set_setting("telegram_code", "abc123")

        def msg(chat, **m):
            return {"update_id": 1, "message": {"chat": {"id": chat}, "from": {"first_name": "Rafi"}, **m}}
        A.tg_handle(msg(555, text="hello"))
        assert "private" in sent[-1][1]["text"] and not A.tg_chats(), "strangers can't use the bot"
        A.tg_handle(msg(555, photo=[{"file_id": "cov"}]))
        assert not A.q("SELECT 1 FROM books WHERE tg_chat='555'", one=True), "strangers' photos ignored"
        A.tg_handle(msg(777, text="/start abc123"))
        assert A.tg_chats() == {"777": "Rafi"} and A.get_settings()["telegram_code"] != "abc123", "linked; code used up"
        assert A.tg_link().startswith("https://t.me/test_bot?start=")
        assert c.get("/qr.png?for=telegram").status_code == 200
        # album: two photos, one book, closed a few seconds after the last one
        for fid in ("cov", "det"):
            A.tg_handle(msg(777, photo=[{"file_id": "x"}, {"file_id": fid}], media_group_id="G1"))
        album = A.q("SELECT * FROM books WHERE tg_group='G1'", one=True)
        assert album["status"] == "capturing" and len(A.photos_of(album["id"])) == 2
        A.tg_tick()
        assert A.q("SELECT status FROM books WHERE id=?", (album["id"],), one=True)["status"] == "capturing", "too soon"
        A.run("UPDATE books SET updated_at='2020-01-01T00:00:00' WHERE id=?", (album["id"],))
        A.tg_tick()
        assert A.q("SELECT status FROM books WHERE id=?", (album["id"],), one=True)["status"] == "queued"
        A.run("UPDATE books SET status='processing' WHERE id=?", (album["id"],))
        A.process_one(album["id"])
        sent.clear()
        A.tg_tick()
        res = [s for s in sent if s[0] in ("sendPhoto", "sendMessage") and str(s[1].get("chat_id")) == "777"]
        assert res and "9789844581869" in (res[0][1].get("caption") or res[0][1].get("text")), sent
        sent.clear()
        A.tg_tick()
        assert not sent, "result is sent once"
        # loose photos: caption sets the type, the Next book button closes it
        A.tg_handle(msg(777, document={"file_id": "det", "mime_type": "image/jpeg"}, caption="Details"))
        loose = A.tg_open_book(777)
        assert (A.photos_of(loose)[0]["kind"], A.photos_of(loose)[0]["kind_by"]) == ("details", "user")
        assert sent[-1][1].get("reply_markup"), "Next book button offered"
        A.tg_handle({"update_id": 2, "callback_query": {"id": "q", "data": "next", "message": {"chat": {"id": 777}}}})
        assert A.q("SELECT status FROM books WHERE id=?", (loose,), one=True)["status"] == "queued"
        A.run("UPDATE books SET status='final' WHERE id=?", (loose,))
        # search, stats, excel
        A.tg_handle(msg(777, text="97898445818"))  # search: both copies of the book listed
        assert f"/b{album['id']}" in sent[-1][1]["text"], sent[-1]
        A.tg_handle(msg(777, text=f"/b{album['id']}"))  # tap the number: the book's card
        card = sent[-1]
        assert card[0] == "sendPhoto" and f"#{album['id']}" in card[1]["caption"], card
        uid = A.tg_uid(album["id"])
        buttons = [b["callback_data"] for row in card[1]["reply_markup"]["inline_keyboard"] for b in row]
        assert f"dl:{uid}" in buttons and f"ad:{uid}" in buttons and f"rr:{uid}" in buttons, buttons

        def press(data, photo=True):
            sent.clear()
            A.tg_handle({"update_id": 3, "callback_query": {"id": "q", "data": data, "message": {
                "chat": {"id": 777}, "message_id": 50, **({"photo": [{}]} if photo else {})}}})
            return sent
        # ✏️ Fix -> field buttons -> Title -> reply with the new title
        assert press(f"ed:{uid}")[0][0] == "editMessageCaption"
        press(f"ef:{uid}:title")
        assert sent[0][1]["reply_markup"].get("force_reply")
        sent.clear()
        A.tg_handle(msg(777, text="ওমেগা পয়েন্ট (সংশোধিত)"))
        b = A.q("SELECT title, edited FROM books WHERE id=?", (album["id"],), one=True)
        assert b["title"] == "ওমেগা পয়েন্ট (সংশোধিত)" and "title" in b["edited"], "saved as the user's edit"
        assert not A.tg_pending(), "edit finished"
        # shelf + rating, then ✅ Looks right
        press(f"sh:{uid}:Reading")
        press(f"rt:{uid}:4")
        b = A.q("SELECT shelf, rating FROM books WHERE id=?", (album["id"],), one=True)
        assert (b["shelf"], b["rating"]) == ("Reading", "4")
        assert "⭐⭐⭐⭐" in sent[0][1]["caption"]
        A.run("UPDATE books SET status='review', problems='[\"x\"]' WHERE id=?", (album["id"],))
        press(f"ok:{uid}")
        assert A.q("SELECT status FROM books WHERE id=?", (album["id"],), one=True)["status"] == "final"
        # 🖼 Turn cover: the photo turns and the book is read again, result to this chat
        press(f"tc:{uid}:right")
        assert A.q("SELECT status, tg_notified FROM books WHERE id=?", (album["id"],), one=True)["status"] == "queued"
        A.run("UPDATE books SET status='final' WHERE id=?", (album["id"],))
        # 📷 Add photos: the book reopens in this chat; ✅ Done closes it again
        press(f"ad:{uid}")
        assert A.tg_open_book(777) == album["id"]
        press("next", photo=False)
        assert A.q("SELECT status FROM books WHERE id=?", (album["id"],), one=True)["status"] == "queued"
        A.run("UPDATE books SET status='final' WHERE id=?", (album["id"],))
        # menu buttons, /b12 links, /check
        A.tg_handle(msg(777, text="📚 Recent"))
        assert f"/b{album['id']}" in sent[-1][1]["text"]
        A.tg_handle(msg(777, text=f"/b{album['id']}"))
        assert sent[-1][0] == "sendPhoto"
        A.tg_handle(msg(777, text="⚠️ To check"))
        assert "to check" in (sent[-1][1].get("caption") or sent[-1][1].get("text"))
        # 🗑 Delete asks first; a card for a later book keeps working after numbers shift
        later = A.q("SELECT id FROM books WHERE status='final' AND id>? ORDER BY id LIMIT 1", (album["id"],), one=True)
        if later:
            later_uid, later_title = A.tg_uid(later["id"]), A.q("SELECT title FROM books WHERE id=?", (later["id"],), one=True)["title"]
        press(f"dl:{uid}")
        assert A.q("SELECT 1 FROM books WHERE id=?", (album["id"],), one=True), "not deleted before Yes"
        press(f"dy:{uid}")
        assert not A.q("SELECT 1 FROM books WHERE uid=?", (uid,), one=True)
        if later:
            press(f"sh:{later_uid}:Read")
            r = A.q("SELECT id, title, shelf FROM books WHERE uid=?", (later_uid,), one=True)
            assert r["title"] == later_title and r["shelf"] == "Read", "right book after renumbering"
        press(f"ok:{uid}")
        assert "isn't in your catalog" in [s for s in sent if s[0] == "answerCallbackQuery"][-1][1].get("text", "")
        A.tg_handle(msg(777, text="/stats"))
        assert "books in your catalog" in sent[-1][1]["text"]
        A.tg_handle(msg(777, text="/excel"))
        assert sent[-1][0] == "sendDocument" and sent[-1][2]["document"][1][:2] == b"PK"

        # no internet while downloading: the error goes up to the poller, which keeps the message for later
        def offline(fid):
            raise A.TgError("ConnectionError", network=True)
        A.tg_download = offline
        try:
            A.tg_handle(msg(777, photo=[{"file_id": "cov"}]))
            raise AssertionError("should raise")
        except A.TgError as e:
            assert e.network
        # settings page shows the bot (never the token); unlinking and removing work
        page = c.get("/settings").get_data(as_text=True)
        assert "@test_bot" in page and "Rafi" in page and "1:fake" not in page
        c.post("/settings", data={"action": "tg_unlink:777"})
        assert A.tg_chats() == {}
        c.post("/settings", data={"action": "remove_bot"})
        assert not A.get_settings().get("telegram_token")
    finally:
        A.tg, A.tg_download = real_tg, real_dl
    A.run("UPDATE books SET status='final' WHERE status IN ('queued','processing') AND tg_chat IS NOT NULL")
    print("ok telegram bot")

    # cloud backup: a full mirror (library, photos, spreadsheet) into a synced folder
    cloud = Path(tmp) / "MyDrive"
    cloud.mkdir()
    c.post("/settings", data={"review_mode": "problems", "gemini_model": "", "backup_folder": str(cloud)})
    assert A.get_settings()["backup_folder"] == str(cloud)
    r = c.post("/settings/backup-now").json
    assert r["ok"], r
    bk = cloud / A.BACKUP_NAME
    nbooks = A.q("SELECT COUNT(*) n FROM books WHERE status<>'capturing'", one=True)["n"]
    b = sqlite3.connect(bk / "library.db")
    assert b.execute("SELECT COUNT(*) FROM books WHERE status<>'capturing'").fetchone()[0] == nbooks
    b.close()
    nfiles = len([p for p in A.PHOTOS.rglob("*") if p.is_file()])
    assert len([p for p in (bk / "photos").rglob("*") if p.is_file()]) == nfiles
    assert (bk / "Boighor catalog.xlsx").exists()
    assert 'value="restore"' not in c.get("/settings").get_data(as_text=True), "no restore over a full library"
    print("ok cloud backup")

    # Telegram backup (Telegram faked, but it keeps what's posted): channel picked up, photos + library posted
    store = {"files": {}, "pinned": {}, "msgs": {}, "n": 0, "posts": 0}

    def fake_tg2(method, token=None, files=None, _timeout=30, **p):
        if method in ("sendMessage", "sendDocument"):
            store["n"] += 1
            mid, res = store["n"], {"message_id": store["n"]}
            if files:
                store["posts"] += 1
                res["document"] = {"file_id": f"f{mid}"}
                store["files"][f"f{mid}"] = files["document"][1]
            store["msgs"][(str(p["chat_id"]), mid)] = {"message_id": mid, "text": p.get("text"),
                                                       **({"document": res["document"]} if files else {})}
            return res
        if method == "pinChatMessage":
            store["pinned"][str(p["chat_id"])] = store["msgs"][(str(p["chat_id"]), p["message_id"])]
        if method == "deleteMessage":
            store["msgs"].pop((str(p["chat_id"]), p["message_id"]), None)
        if method == "getChat":
            return {"title": "Boighor backup", "pinned_message": store["pinned"].get(str(p["chat_id"]))}
        return {}
    A.tg, A.tg_download, A.TG_POST_GAP = fake_tg2, lambda fid: store["files"][fid], 0
    A.set_setting("telegram_token", "1:fake")
    A.set_setting("telegram_bot", "test_bot")
    A.set_setting("telegram_chats", '{"777": "Rafi"}')
    A.set_setting("gemini_key", "AIza-secret")

    def added(by, status="administrator"):
        return {"update_id": 9, "my_chat_member": {"chat": {"id": -100555, "type": "channel", "title": "Boighor backup"},
                                                   "from": {"id": by}, "new_chat_member": {"status": status}}}
    A.tg_handle(added(999))
    assert not A.get_settings().get("telegram_backup_chat"), "a stranger's channel is never used"
    A.tg_handle(added(777))
    assert A.get_settings()["telegram_backup_chat"] == "-100555"
    assert A.POINTER_RE.search(store["pinned"]["777"]["text"]), "pointer pinned in the user's chat"
    A.tg_backup_now()  # does the work, or returns at once if the automatic upload is already running...
    while A.TG_BACKUP_LOCK.locked():  # ...then wait for that one to finish
        __import__("time").sleep(0.2)
    nfiles = len([p for p in A.PHOTOS.rglob("*") if p.is_file()])
    assert A.q("SELECT COUNT(*) n FROM tg_backup", one=True)["n"] == nfiles
    lib = store["pinned"]["-100555"]["document"]["file_id"]
    snap = Path(tmp) / "snap.db"
    snap.write_bytes(store["files"][lib])
    sc = sqlite3.connect(snap)
    keys = {r[0] for r in sc.execute("SELECT key FROM settings")}
    assert sc.execute("SELECT COUNT(*) FROM books WHERE status<>'capturing'").fetchone()[0] == nbooks
    sc.close()
    assert not keys & {"gemini_key", "telegram_token", "telegram_chats"}, "no secrets posted to the channel"
    posts = store["posts"]
    A.tg_backup_now()
    assert store["posts"] == posts, "nothing changed: nothing posted"
    page = c.get("/settings").get_data(as_text=True)
    assert "Backing up to <b>Boighor backup</b>" in page and 'value="tg_restore"' not in page
    print("ok telegram backup:", nfiles, "files")

    # the phone shows the book's place in the library, not the internal id (which keeps counting after deletions)
    # numbers stay 1, 2, 3... : delete books in the middle and the rest move up, folders and photos follow
    for ph in c.get("/api/current").json["photos"]:  # (a book the phone is still filling is kept; empty it first)
        c.delete(f"/api/photos/{ph['id']}")
    A.run("UPDATE books SET status='final' WHERE status IN ('queued','processing')")  # nothing being read
    ids = [r["id"] for r in A.q("SELECT id FROM books WHERE status<>'capturing' ORDER BY id")]
    keep = ids[-1]
    title = A.q("SELECT title FROM books WHERE id=?", (keep,), one=True)["title"]
    nphotos = len(A.photos_of(keep))
    while A.q("SELECT COUNT(*) n FROM books WHERE status<>'capturing'", one=True)["n"] > 2:
        c.post("/book/2", data={"action": "delete"})  # numbers shift after each delete: always remove #2
    rows = A.q("SELECT id, title FROM books WHERE status<>'capturing' ORDER BY id")
    assert [r["id"] for r in rows] == [1, 2] and rows[1]["title"] == title, [tuple(r) for r in rows]
    assert len(A.photos_of(2)) == nphotos, "photos move with their book"
    assert list(A.photos_folder().glob("0002 - *")) and not list(A.photos_folder().glob(f"{keep:04d} - *"))
    assert c.get("/api/current").json["id"] == 3, "the phone's next book is 3"
    # delete everything: the next book is Book 1 again
    while A.q("SELECT COUNT(*) n FROM books WHERE status<>'capturing'", one=True)["n"]:
        c.post("/book/1", data={"action": "delete"})
    assert c.get("/api/current").json["id"] == 1
    print("ok book numbers after deletions")

    # restore: the emptied library comes back from the cloud copy (a new PC)
    assert 'value="restore"' in c.get("/settings").get_data(as_text=True)
    c.post("/settings", data={"action": "restore"})
    assert A.q("SELECT COUNT(*) n FROM books WHERE status<>'capturing'", one=True)["n"] == nbooks
    assert A.get_settings()["backup_folder"] == str(cloud), "this PC's folders kept"
    p = A.q("SELECT file FROM photos LIMIT 1", one=True)
    assert (A.PHOTOS / p["file"]).exists(), "photos restored"
    assert "nothing was restored" in A.restore_backup(str(cloud)), "never restores over books"
    print("ok restore from backup")

    # restore from Telegram on a "new PC": empty library, same bot; linking finds the channel via the pinned pointer
    A.run("UPDATE books SET status='final' WHERE status IN ('queued','processing')")  # nothing being read
    # a book still being filled with a LOW number below finished ones: renumbering must not collide
    low = A.q("SELECT MIN(id) n FROM books WHERE status<>'capturing'", one=True)["n"]
    A.run("UPDATE books SET status='capturing' WHERE id=?", (low,))
    A.run("UPDATE books SET status='final' WHERE id=?", (low,)) if not A.photos_of(low) else None
    while A.q("SELECT COUNT(*) n FROM books WHERE status<>'capturing'", one=True)["n"]:
        first = A.q("SELECT MIN(id) n FROM books WHERE status<>'capturing'", one=True)["n"]
        assert c.post(f"/book/{first}", data={"action": "delete"}).status_code == 302
    for r in A.q("SELECT id FROM books"):
        A.run("DELETE FROM photos WHERE book_id=?", (r["id"],))
    A.run("DELETE FROM books")
    for k in ("telegram_backup_chat", "telegram_chats", "gemini_key"):
        A.set_setting(k, "")
    A.set_setting("telegram_code", "newpc1")
    A.tg_handle({"update_id": 10, "message": {"chat": {"id": 777}, "from": {"first_name": "Rafi"}, "text": "/start newpc1"}})
    assert A.get_settings()["telegram_backup_chat"] == "-100555", "backup channel found after linking"
    assert 'value="tg_restore"' in c.get("/settings").get_data(as_text=True)
    A.tg_restore()
    assert A.get_settings()["tgb_status"].startswith("✓"), A.get_settings()["tgb_status"]
    assert A.q("SELECT COUNT(*) n FROM books WHERE status<>'capturing'", one=True)["n"] == nbooks
    assert all((A.PHOTOS / r["file"]).exists() for r in A.q("SELECT file FROM photos")), "every photo back"
    assert A.get_settings()["telegram_chats"] == '{"777": "Rafi"}', "this PC's link kept"
    A.tg_restore()
    assert "already has books" in A.get_settings()["tgb_status"], "never restores over books"
    A.tg, A.tg_download = real_tg, real_dl
    print("ok restore from Telegram")

    # Boighor online sync (the online service faked, behaving like online/src/index.js's /api)
    import http.server
    import threading as th
    import time as tm
    from urllib.parse import urlparse, parse_qs
    cover_bytes = (inbox / "r02" / "cover.jpg").read_bytes()
    st = {"rev": 1, "epoch": "E1", "tomb": {}, "status401": False,
          "books": {"r1aaaaaa": {"uid": "r1aaaaaa", "status": "final", "rev": 1, "edited": [], "problems": [],
                                 "created_at": "2026-11-30T10:00:00", "photos": [{"pid": 1, "kind": "cover"}],
                                 "data": {"title": "অনলাইন বই", "authors": "লেখক", "isbn13": "9789846345070"}}}}

    class Fake(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, obj, code=200, raw=None):
            body = raw if raw is not None else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("content-type", "image/jpeg" if raw is not None else "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def authed(self):
            if st["status401"] or self.headers.get("authorization") != "Bearer 4242.s3cret":
                self.reply({"error": "This PC isn't connected"}, 401)
                return False
            return True

        def do_GET(self):
            u = urlparse(self.path)
            if not self.authed():
                return
            if u.path == "/api/changes":
                since = int(parse_qs(u.query).get("since", ["0"])[0])
                books = [b for b in st["books"].values() if b["rev"] > since]
                return self.reply({"epoch": st["epoch"], "cursor": st["rev"], "more": False, "books": books,
                                   "deleted": [x for x, r in st["tomb"].items() if r > since]})
            if u.path.startswith("/api/photo/"):
                return self.reply(None, raw=cover_bytes)
            self.reply({}, 404)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
            if self.path == "/api/pair":
                return (self.reply({"token": "4242.s3cret", "epoch": st["epoch"]}) if body.get("code") == "4242-abcd"
                        else self.reply({"error": "That code isn't valid any more."}, 400))
            if not self.authed():
                return
            for it in body.get("books", []):
                st["rev"] += 1
                if it.get("deleted"):
                    st["books"].pop(it["uid"], None)
                    st["tomb"][it["uid"]] = st["rev"]
                    continue
                b = st["books"].setdefault(it["uid"], {"uid": it["uid"], "photos": [], "edited": [], "problems": [],
                                                       "created_at": it.get("created_at"), "data": {}})
                b.update(status=it["status"], rev=st["rev"], problems=it.get("problems", []))
                b["data"].update(it.get("data", {}))
            self.reply({"ok": True, "seq": st["rev"]})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    th.Thread(target=srv.serve_forever, daemon=True).start()
    A.set_setting("online_url", f"http://127.0.0.1:{srv.server_address[1]}")

    def wait_sync():
        while A.ONLINE_LOCK.locked():
            tm.sleep(0.1)
        A.online_sync()

    A.run("UPDATE books SET status='final' WHERE status IN ('queued','processing')")
    local_books = A.q("SELECT COUNT(*) n FROM books WHERE status IN ('review','final')", one=True)["n"]
    page = c.post("/settings", data={"action": "online_connect", "online_code": "4242-0000"}).get_data(as_text=True)
    assert "valid any more" in page and not A.get_settings().get("online_token")
    c.post("/settings", data={"action": "online_connect", "online_code": "4242-abcd"})
    assert A.get_settings()["online_token"] == "4242.s3cret"
    wait_sync()
    assert len(st["books"]) == local_books + 1, "this PC's books went up on connect"
    r1 = A.q("SELECT * FROM books WHERE uid='r1aaaaaa'", one=True)
    assert r1 and r1["title"] == "অনলাইন বই" and r1["status"] == "final" and r1["dirty"] is None
    ph = A.photos_of(r1["id"])
    assert len(ph) == 1 and ph[0]["kind"] == "cover" and (A.PHOTOS / ph[0]["file"]).exists(), "photo downloaded"
    assert (next(A.photos_folder().glob(f"{r1['id']:04d} - *")) / "cover.jpg").exists(), "and in the Pictures folder"
    wait_sync()
    assert len(A.photos_of(r1["id"])) == 1, "photos aren't downloaded twice"
    page = c.get("/settings").get_data(as_text=True)
    assert "Connected ✓" in page and "4242.s3cret" not in page

    # edit here -> goes up
    c.post(f"/book/{r1['id']}", data={"action": "save", "title": "পিসিতে বদল", "rating": "5"})
    wait_sync()
    assert st["books"]["r1aaaaaa"]["data"]["title"] == "পিসিতে বদল" and st["books"]["r1aaaaaa"]["data"]["rating"] == "5"
    assert A.q("SELECT dirty FROM books WHERE uid='r1aaaaaa'", one=True)["dirty"] is None
    # edit online -> comes down
    st["rev"] += 1
    st["books"]["r1aaaaaa"].update(rev=st["rev"])
    st["books"]["r1aaaaaa"]["data"]["title"] = "অনলাইনে বদল"
    wait_sync()
    assert A.q("SELECT title FROM books WHERE uid='r1aaaaaa'", one=True)["title"] == "অনলাইনে বদল"
    # both changed: this PC wins
    c.post(f"/book/{r1['id']}", data={"action": "save", "title": "দুই জায়গায় - পিসি"})
    st["rev"] += 1
    st["books"]["r1aaaaaa"].update(rev=st["rev"])
    st["books"]["r1aaaaaa"]["data"]["title"] = "দুই জায়গায় - অনলাইন"
    wait_sync()
    assert A.q("SELECT title FROM books WHERE uid='r1aaaaaa'", one=True)["title"] == "দুই জায়গায় - পিসি"
    assert st["books"]["r1aaaaaa"]["data"]["title"] == "দুই জায়গায় - পিসি"
    # deleted online -> deleted here
    st["rev"] += 1
    st["books"].pop("r1aaaaaa")
    st["tomb"]["r1aaaaaa"] = st["rev"]
    wait_sync()
    assert not A.q("SELECT 1 FROM books WHERE uid='r1aaaaaa'", one=True)
    # deleted here -> deleted online
    victim = A.q("SELECT id, uid FROM books WHERE uid IS NOT NULL AND status IN ('review','final') LIMIT 1", one=True)
    c.post(f"/book/{victim['id']}", data={"action": "delete"})
    wait_sync()
    assert victim["uid"] not in st["books"] and victim["uid"] in st["tomb"]
    # online library deleted (/deleteme): this PC disconnects and keeps everything
    kept = A.q("SELECT COUNT(*) n FROM books", one=True)["n"]
    st["epoch"] = "E2"
    wait_sync()
    s = A.get_settings()
    assert not s.get("online_token") and "deleted" in s["online_error"]
    assert A.q("SELECT COUNT(*) n FROM books", one=True)["n"] == kept, "nothing deleted on the PC"
    # unlinked from the bot (401): same
    st["epoch"] = "E1"
    c.post("/settings", data={"action": "online_connect", "online_code": "4242-abcd"})
    st["status401"] = True
    wait_sync()
    assert not A.get_settings().get("online_token")
    srv.shutdown()
    print("ok Boighor online sync")

    # https certificate is created once and reused
    assert A.ensure_cert() == A.ensure_cert()

    # settings: bad key isn't saved, key never shown in full
    c.post("/settings", data={"review_mode": "all", "gemini_key": "bad-key", "gemini_model": ""})
    s = A.get_settings()
    assert s["review_mode"] == "all" and not s.get("gemini_key")
    print("ok settings")
    print("\nALL OK  (test data in", tmp + ")")


if __name__ == "__main__":
    main()
