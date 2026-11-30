"""Boighor: catalog your books from phone photos. Run: python app.py  (opens http://127.0.0.1:5000)

Data lives in %LOCALAPPDATA%\\Boighor (or $BOIGHOR_DATA), never next to the exe,
so replacing Boighor.exe with a newer version keeps the library intact.
"""
import io
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from datetime import datetime
from pathlib import Path

import requests
from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, url_for

import pipeline

VERSION = "0.9.0"
PORT = 5000          # PC browser (http://127.0.0.1:5000)
PHONE_PORT = 5443    # phone (https: browsers only allow the live camera on secure pages)
HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
DATA = Path(os.environ.get("BOIGHOR_DATA") or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Boighor")
PHOTOS = DATA / "photos"
DB = DATA / "library.db"

# Columns are only ever ADDED in new versions (never renamed/removed), so old databases keep working.
BOOK_FIELDS = ["isbn13", "isbn10", "isbn_source", "title", "title_en", "subtitle", "authors", "authors_en",
               "translator", "editor", "publisher", "edition", "first_published", "year", "pages", "language",
               "printer",
               "price", "cover_artist", "categories", "description", "cover_url", "source", "read_by",
               "duplicate_of"]
PERSONAL_FIELDS = ["shelf", "rating", "review", "date_read", "tags", "location", "lent_to", "copies", "notes"]
SYSTEM_FIELDS = ["status", "problems", "created_at", "updated_at", "edited",  # edited: fields the user changed
                 "attempts", "retry_at",  # offline retries
                 "tg_chat", "tg_group", "tg_notified", "uid",
                 "dirty"]  # dirty: changed on this PC, not yet sent to Boighor online  # sent through Telegram: chat, album, result sent back
# corners: detected/user book corners (JSON); crop: straightened file; crop_by: auto | user | off
PHOTO_FIELDS = ["corners", "crop", "crop_by", "kind_by", "remote_id"]  # remote_id: photo in Boighor online  # kind_by: 'user' when chosen on the PC
KIND_NAME = {"cover": "cover", "details": "details", "barcode": "barcode"}
EDITABLE = [f for f in BOOK_FIELDS if f not in ("isbn_source", "source", "read_by", "duplicate_of", "cover_url")]
SHELVES = ["", "Read", "Reading", "To read"]
# capturing -> queued -> processing -> review | final
STATUS_LABEL = {"capturing": "Taking photos", "queued": "Waiting", "processing": "Processing",
                "review": "Needs review", "final": "Done"}

app = Flask(__name__, template_folder=str(HERE / "templates"))
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024


# ---------------- database ----------------
def con():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    return c


def q(sql, args=(), one=False):
    with con() as c:
        rows = c.execute(sql, args).fetchall()
    return (rows[0] if rows else None) if one else rows


def run(sql, args=()):
    with con() as c:
        return c.execute(sql, args).lastrowid


def init_db():
    PHOTOS.mkdir(parents=True, exist_ok=True)
    with con() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE IF NOT EXISTS books (id INTEGER PRIMARY KEY AUTOINCREMENT)")
        c.execute("CREATE TABLE IF NOT EXISTS photos (id INTEGER PRIMARY KEY AUTOINCREMENT, book_id INTEGER, "
                  "file TEXT, kind TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        # Telegram backup: each photo file posted to the backup channel (file_id lets a new PC download it)
        c.execute("CREATE TABLE IF NOT EXISTS tg_backup (path TEXT PRIMARY KEY, file_id TEXT, message_id INTEGER)")
        c.execute("CREATE TABLE IF NOT EXISTS online_deleted (uid TEXT PRIMARY KEY)")  # deleted here, tell online
        # import: photos waiting to be grouped into books. status: new -> ready (read) -> done (added) | error
        c.execute("CREATE TABLE IF NOT EXISTS imports (id INTEGER PRIMARY KEY AUTOINCREMENT, file TEXT, name TEXT, "
                  "folder TEXT, sha1 TEXT, taken REAL, seq REAL, kind TEXT, kind_by TEXT, isbn TEXT, split TEXT, "
                  "status TEXT, created_at TEXT)")
        c.execute("UPDATE imports SET status='new' WHERE status='reading'")  # resume after a restart
        have = {r[1] for r in c.execute("PRAGMA table_info(books)")}
        have_photo = {r[1] for r in c.execute("PRAGMA table_info(photos)")}
        for col in PHOTO_FIELDS:
            if col not in have_photo:
                c.execute(f"ALTER TABLE photos ADD COLUMN {col} TEXT")
        old_version = (c.execute("SELECT value FROM settings WHERE key='app_version'").fetchone() or [None])[0]
    if old_version and old_version != VERSION:  # upgrade: back up first
        backups = DATA / "backups"
        backups.mkdir(exist_ok=True)
        with con() as src, sqlite3.connect(backups / f"library-before-{VERSION}-{int(time.time())}.db") as dst:
            src.backup(dst)
    with con() as c:
        for col in BOOK_FIELDS + PERSONAL_FIELDS + SYSTEM_FIELDS:
            if col not in have:
                c.execute(f"ALTER TABLE books ADD COLUMN {col} TEXT")
        c.execute("UPDATE books SET status='queued' WHERE status='processing'")  # resume after a restart
        c.execute("INSERT OR REPLACE INTO settings VALUES ('app_version', ?)", (VERSION,))


def get_settings():
    s = {r["key"]: r["value"] for r in q("SELECT * FROM settings")}
    s.setdefault("review_mode", "problems")
    s.setdefault("gemini_model", "gemini-flash-latest")
    return s


def set_setting(k, v):
    run("INSERT OR REPLACE INTO settings VALUES (?, ?)", (k, v))


def now():
    return datetime.now().isoformat(timespec="seconds")


def compact_numbers():
    """Keep book numbers 1, 2, 3... with no gaps: after deleting books, the rest move up in their original order
    (their Pictures folders are renamed to match) and the next new book takes the next number.
    Waits while books are being read, so no result is ever written to a renumbered book."""
    for r in q("SELECT id FROM books WHERE status='capturing'"):  # empty 'taking photos' books: drop
        if not photos_of(r["id"]):
            run("DELETE FROM books WHERE id=?", (r["id"],))
            if get_settings().get("current_book") == str(r["id"]):
                set_setting("current_book", "")
    if not q("SELECT 1 FROM books WHERE status IN ('queued','processing')", one=True):
        ids = [r["id"] for r in q("SELECT id FROM books ORDER BY status='capturing', id")]  # finished first
        moves = [(new, old) for new, old in enumerate(ids, 1) if new != old]
        # two steps (old -> -old -> new): a book still being filled can sit below finished ones, so a target
        # number may still be taken when we get to it
        with con() as c:
            for step in ((lambda new, old: (-old, old)), (lambda new, old: (new, -old))):
                for new, old in moves:
                    to, frm = step(new, old)
                    c.execute("UPDATE books SET id=? WHERE id=?", (to, frm))
                    c.execute("UPDATE photos SET book_id=? WHERE book_id=?", (to, frm))
                    c.execute("UPDATE books SET duplicate_of=? WHERE duplicate_of=?", (to, frm))
        cur = get_settings().get("current_book")
        for new, old in moves:
            if cur == str(old):
                set_setting("current_book", str(new))
                break
        with FOLDER_LOCK:
            try:  # Pictures/Boighor/0005 - Title -> 0001 - Title (same two steps)
                root = photos_folder()
                staged = []
                for new, old in moves:
                    for d in list(root.glob(f"{old:04d} - *")) if root.exists() else []:
                        tmp = d.rename(root / f"~{old}{d.name[4:]}")
                        staged.append((new, tmp, d.name[4:]))
                for new, tmp, rest in staged:
                    tmp.rename(root / f"{new:04d}{rest}")
            except OSError:
                traceback.print_exc()
            for new, _ in moves:
                sync_folder(new)
    run("UPDATE sqlite_sequence SET seq=(SELECT IFNULL(MAX(id), 0) FROM books) WHERE name='books'")


def current_book_id():
    """The book the phone is adding photos to (created on demand)."""
    cur = get_settings().get("current_book")
    if cur and q("SELECT 1 FROM books WHERE id=? AND status='capturing'", (cur,), one=True):
        return int(cur)
    bid = run("INSERT INTO books (status, created_at, updated_at) VALUES ('capturing', ?, ?)", (now(), now()))
    set_setting("current_book", str(bid))
    return bid


def photos_of(bid):
    return [dict(r) for r in q("SELECT * FROM photos WHERE book_id=? ORDER BY id", (bid,))]


def find_duplicate(exclude_id):
    def f(isbn13, title, authors):
        if isbn13:
            r = q("SELECT id FROM books WHERE isbn13=? AND id<>? AND status IN ('review','final')",
                  (isbn13, exclude_id), one=True)
            if r:
                return r["id"]
        if title:
            key = pipeline.norm_key(title) + "|" + pipeline.norm_key(authors)
            for r in q("SELECT id, title, authors FROM books WHERE id<>? AND status IN ('review','final')",
                       (exclude_id,)):
                if pipeline.norm_key(r["title"]) + "|" + pipeline.norm_key(r["authors"]) == key:
                    return r["id"]
        return None
    return f


# ---------------- background worker ----------------
def process_one(bid):
    photos = [{"id": p["id"], "path": str(PHOTOS / p["file"]), "kind": p["kind"] if p["kind_by"] == "user" else None}
              for p in photos_of(bid)]
    s = get_settings()
    row = q("SELECT edited, attempts FROM books WHERE id=?", (bid,), one=True)
    edited = set(json.loads((row and row["edited"]) or "[]"))
    try:
        try:
            res = pipeline.process_book(photos, s, find_duplicate(bid))
        except pipeline.LookupOffline as e:  # no internet / Gemini busy: try again later instead of giving up
            n = int((row and row["attempts"]) or 0) + 1
            if n < 6:
                why = ("Gemini is busy; trying again in a minute" if isinstance(e, pipeline.GeminiBusy)
                       else "Waiting for internet to look the book up")
                run("UPDATE books SET status='queued', attempts=?, retry_at=?, problems=? WHERE id=?",
                    (n, time.time() + 60 * n, json.dumps([why]), bid))
                return
            res = pipeline.process_book(photos, {**s, "offline": True}, find_duplicate(bid))
        # never overwrite what the user typed, never blank out a value with an empty one
        fields = {k: res["book"][k] for k in BOOK_FIELDS if res["book"].get(k) not in (None, "") and k not in edited}
        problems = res["problems"]
        for pid, kind in res["kinds"].items():
            run("UPDATE photos SET kind=? WHERE id=?", (kind, pid))
        auto_crop(bid)
    except Exception as e:  # never lose a book: park it for review with the error
        traceback.print_exc()
        fields, problems = {}, [f"Processing error: {e.__class__.__name__}: {e}"]
    status = "review" if problems or s["review_mode"] == "all" else "final"
    sets = ", ".join(f"{k}=?" for k in fields)
    run(f"UPDATE books SET {sets + ', ' if sets else ''}status=?, problems=?, updated_at=?, attempts=0, retry_at=NULL, "
        "dirty='1' WHERE id=?", (*fields.values(), status, json.dumps(problems, ensure_ascii=False), now(), bid))
    sync_folder(bid)


# ---------------- straightened photos ----------------
def set_crop(p, corners, by):
    """Straighten photo p using corners (or remove the crop when corners is None)."""
    old = p["crop"]
    if corners is None:
        run("UPDATE photos SET crop=NULL, crop_by=? WHERE id=?", (by, p["id"]))
    else:
        name = p["file"].rsplit(".", 1)[0] + f"_crop{uuid.uuid4().hex[:6]}.jpg"
        pipeline.straighten(PHOTOS / p["file"], corners, PHOTOS / name)
        run("UPDATE photos SET crop=?, crop_by=?, corners=? WHERE id=?", (name, by, json.dumps(corners), p["id"]))
    if old:
        (PHOTOS / old).unlink(missing_ok=True)


def auto_crop(bid):
    """Straighten cover/details photos when detection is confident; keep the guess for manual cropping.
    Never touches a photo the user cropped (or un-cropped) by hand."""
    for p in photos_of(bid):
        if p["kind"] == "barcode" or p["crop_by"] in ("user", "off"):
            continue
        try:
            corners, sure = pipeline.find_book_corners(PHOTOS / p["file"])
            run("UPDATE photos SET corners=? WHERE id=?", (json.dumps(corners) if corners else None, p["id"]))
            if sure:
                set_crop(dict(p), corners, "auto")
        except Exception:  # a crop is cosmetic: never fail the book over it
            traceback.print_exc()


# ---------------- Pictures\Boighor folder (friendly copies of every photo) ----------------
def photos_folder() -> Path:
    return Path(get_settings().get("photos_folder") or Path.home() / "Pictures" / "Boighor")


def safe_name(s: str) -> str:
    s = "".join("_" if ch in '<>:"/\\|?*' or ord(ch) < 32 else ch for ch in (s or "")).strip(" .")
    return s[:70].strip(" .") or "Untitled"


def link_or_copy(src: Path, dst: Path):
    try:
        os.link(src, dst)  # hard link: same photo, no extra disk space; deleting one copy keeps the other
    except OSError:
        shutil.copy2(src, dst)


MANAGED = ("cover", "details", "barcode", "photo")
FOLDER_LOCK = threading.RLock()  # one thread at a time renames / refills the Pictures folders


def sync_folder(bid):
    """Keep Pictures\\Boighor\\0001 - Title\\cover.jpg, details.jpg ... in step with the app. Best effort."""
    with FOLDER_LOCK:
        _sync_folder(bid)


def _sync_folder(bid):
    try:
        root = photos_folder()
        root.mkdir(parents=True, exist_ok=True)
        b = q("SELECT id, title FROM books WHERE id=?", (bid,), one=True)
        prefix = f"{bid:04d} - "
        existing = [d for d in root.iterdir() if d.is_dir() and d.name.startswith(prefix)]
        if not b:  # book deleted
            for d in existing:
                for f in d.iterdir():
                    if f.name.startswith(MANAGED):
                        f.unlink()
                if not any(d.iterdir()):
                    d.rmdir()
            return
        target = root / (prefix + safe_name(b["title"]))
        if existing and existing[0] != target:
            existing[0].rename(target)
        target.mkdir(exist_ok=True)
        for f in target.iterdir():
            if f.is_file() and f.name.startswith(MANAGED):
                f.unlink()
        count = {}
        for p in photos_of(bid):
            kind = KIND_NAME.get(p["kind"], "photo")
            count[kind] = count.get(kind, 0) + 1
            base = kind if count[kind] == 1 else f"{kind}-{count[kind]}"
            link_or_copy(PHOTOS / p["file"], target / f"{base}.jpg")
            if p["crop"]:
                link_or_copy(PHOTOS / p["crop"], target / f"{base} (straightened).jpg")
    except Exception:
        traceback.print_exc()


def worker():
    while True:
        row = q("SELECT id FROM books WHERE status='queued' AND (retry_at IS NULL OR CAST(retry_at AS REAL) <= ?) "
                "ORDER BY updated_at, id LIMIT 1", (time.time(),), one=True)
        if not row:
            time.sleep(1)
            continue
        run("UPDATE books SET status='processing' WHERE id=?", (row["id"],))
        try:
            process_one(row["id"])
        except Exception:  # e.g. database briefly locked: put it back, keep the worker alive
            traceback.print_exc()
            run("UPDATE books SET status='queued', retry_at=? WHERE id=?", (time.time() + 30, row["id"]))


# ---------------- phone API ----------------
def book_json(r):
    return {"id": r["id"], "title": r["title"] or "", "status": r["status"],
            "label": STATUS_LABEL.get(r["status"], r["status"]), "problems": json.loads(r["problems"] or "[]")}


@app.get("/api/current")
def api_current():
    bid = current_book_id()
    return jsonify(id=bid, number=bid, photos=[{"id": p["id"]} for p in photos_of(bid)])  # same number as the PC


@app.post("/api/books/<int:bid>/photos")
def api_add_photo(bid):
    b = q("SELECT status FROM books WHERE id=?", (bid,), one=True)
    if not b or b["status"] != "capturing":
        abort(409, "This book is closed; refresh the page")
    f = request.files.get("photo")
    if not f:
        abort(400, "No photo")
    try:
        name = save_photo(f.stream, bid)
    except Exception:
        abort(400, "Not an image")
    pid = run("INSERT INTO photos (book_id, file, created_at) VALUES (?, ?, ?)", (bid, name, now()))
    return jsonify(id=pid)


def save_photo(src, bid) -> str:
    """Any photo (JPEG, PNG, HEIC...) -> upright JPEG in the book's folder. Returns its name under PHOTOS."""
    from PIL import Image, ImageOps
    img = ImageOps.exif_transpose(Image.open(src)).convert("RGB")  # bake rotation in
    name = f"{bid}/{uuid.uuid4().hex}.jpg"
    (PHOTOS / str(bid)).mkdir(parents=True, exist_ok=True)
    img.save(PHOTOS / name, "JPEG", quality=92)
    return name


@app.delete("/api/photos/<int:pid>")
def api_delete_photo(pid):
    p = q("SELECT * FROM photos WHERE id=?", (pid,), one=True)
    if p:
        run("DELETE FROM photos WHERE id=?", (pid,))
        for f in (p["file"], p["crop"]):
            if f:
                (PHOTOS / f).unlink(missing_ok=True)
        sync_folder(p["book_id"])
    return jsonify(ok=True)


@app.post("/api/books/<int:bid>/close")
def api_close(bid):
    if not photos_of(bid):
        abort(400, "Take at least one photo first")
    run("UPDATE books SET status='queued', updated_at=? WHERE id=? AND status='capturing'", (now(), bid))
    set_setting("current_book", "")
    return api_current()


@app.post("/api/books/<int:bid>/reopen")
def api_reopen(bid):
    """Add more photos to an earlier book (it's reprocessed when closed again)."""
    b = q("SELECT status FROM books WHERE id=?", (bid,), one=True)
    if not b or b["status"] == "processing":
        abort(409, "Book is being processed; try again in a moment")
    cur = current_book_id()
    if cur != bid:
        if photos_of(cur):
            run("UPDATE books SET status='queued', updated_at=? WHERE id=?", (now(), cur))
        else:
            run("DELETE FROM books WHERE id=?", (cur,))
    run("UPDATE books SET status='capturing' WHERE id=?", (bid,))
    set_setting("current_book", str(bid))
    return api_current()


@app.get("/api/recent")
def api_recent():
    rows = q("SELECT * FROM books WHERE status<>'capturing' ORDER BY id DESC LIMIT 6")
    return jsonify([book_json(r) for r in rows])


@app.get("/api/book/<int:bid>/status")
def api_book_status(bid):
    b = q("SELECT status FROM books WHERE id=?", (bid,), one=True) or abort(404)
    return jsonify(status=b["status"])


@app.get("/api/stats")
def api_stats():
    counts = {r["status"]: r["n"] for r in q("SELECT status, COUNT(*) n FROM books GROUP BY status")}
    counts.pop("capturing", None)
    today = datetime.now().strftime("%Y-%m-%d")
    counts["today"] = q("SELECT COUNT(*) n FROM books WHERE status<>'capturing' AND created_at>=?", (today,), one=True)["n"]
    return jsonify(counts)


@app.get("/api/version")
def api_version():
    return jsonify(app="boighor", version=VERSION)


@app.post("/api/shutdown")
def api_shutdown():
    """Lets a newer Boighor.exe take over the port. Local machine only."""
    if request.remote_addr != "127.0.0.1":
        abort(403)
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return jsonify(ok=True)


# ---------------- images ----------------
@app.get("/photo/<int:pid>")
def photo(pid):
    p = q("SELECT file, crop FROM photos WHERE id=?", (pid,), one=True) or abort(404)
    use_crop = p["crop"] and not request.args.get("orig") and (PHOTOS / p["crop"]).exists()
    path = PHOTOS / (p["crop"] if use_crop else p["file"])
    if not request.args.get("thumb"):
        return send_file(path)
    from PIL import Image, ImageOps
    img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    img.thumbnail((400, 400))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    buf.seek(0)
    return send_file(buf, mimetype="image/jpeg", max_age=3600)


@app.post("/photo/<int:pid>/rotate")
def photo_rotate(pid):
    """Turn or mirror a photo for good: {"op": "left" | "right" | "flip"}. The book is then read again."""
    q("SELECT 1 FROM photos WHERE id=?", (pid,), one=True) or abort(404)
    if not rotate_photo(pid, (request.get_json(silent=True) or {}).get("op")):
        abort(400, "op must be left, right or flip")
    return jsonify(ok=True)


def rotate_photo(pid, op_name) -> bool:
    from PIL import Image
    p = q("SELECT * FROM photos WHERE id=?", (pid,), one=True)
    op = {"left": Image.Transpose.ROTATE_90, "right": Image.Transpose.ROTATE_270,
          "flip": Image.Transpose.FLIP_LEFT_RIGHT}.get(op_name)
    if op is None or not p:
        return False
    img = Image.open(PHOTOS / p["file"]).convert("RGB").transpose(op)
    name = f"{p['book_id']}/{uuid.uuid4().hex}.jpg"  # new name: no stale thumbnails anywhere
    img.save(PHOTOS / name, "JPEG", quality=92)
    run("UPDATE photos SET file=?, crop=NULL, corners=NULL, crop_by=NULL WHERE id=?", (name, pid))
    for f in (p["file"], p["crop"]):  # the old crop no longer fits the turned photo
        if f:
            (PHOTOS / f).unlink(missing_ok=True)
    b = q("SELECT status FROM books WHERE id=?", (p["book_id"],), one=True)
    if b and b["status"] != "capturing":
        run("UPDATE books SET status='queued', retry_at=?, updated_at=? WHERE id=?", (time.time() + 4, now(), p["book_id"]))
    sync_folder(p["book_id"])
    return True


@app.post("/photo/<int:pid>/kind")
def photo_kind(pid):
    """User says what the photo is (cover / details / barcode). The book is then read again with that."""
    p = q("SELECT * FROM photos WHERE id=?", (pid,), one=True) or abort(404)
    kind = (request.get_json(silent=True) or {}).get("kind")
    if kind not in ("cover", "details", "barcode"):
        abort(400, "kind must be cover, details or barcode")
    run("UPDATE photos SET kind=?, kind_by='user' WHERE id=?", (kind, pid))
    b = q("SELECT status FROM books WHERE id=?", (p["book_id"],), one=True)
    if b and b["status"] != "capturing":  # short delay so changing several photos re-reads the book once
        run("UPDATE books SET status='queued', retry_at=?, updated_at=? WHERE id=?", (time.time() + 4, now(), p["book_id"]))
    sync_folder(p["book_id"])
    return jsonify(ok=True)


@app.post("/photo/<int:pid>/crop")
def photo_crop(pid):
    """Manual crop from the corner editor: {"corners": [[x,y]*4]} in original-photo pixels, or {"off": true}."""
    p = q("SELECT * FROM photos WHERE id=?", (pid,), one=True) or abort(404)
    body = request.get_json(silent=True) or {}
    if body.get("off"):
        set_crop(dict(p), None, "off")
    else:
        corners = body.get("corners")
        if not (isinstance(corners, list) and len(corners) == 4 and all(
                isinstance(c, list) and len(c) == 2 and all(isinstance(v, (int, float)) for v in c) for c in corners)):
            abort(400, "Need 4 corners")
        try:
            set_crop(dict(p), corners, "user")
        except ValueError as e:
            abort(400, str(e))
    sync_folder(p["book_id"])
    return jsonify(ok=True)


@app.get("/cover/<int:bid>")
def cover(bid):
    p = (q("SELECT id, file, crop FROM photos WHERE book_id=? AND kind='cover' ORDER BY id LIMIT 1", (bid,), one=True)
         or q("SELECT id, file, crop FROM photos WHERE book_id=? AND IFNULL(kind,'')<>'barcode' ORDER BY id LIMIT 1",
              (bid,), one=True))
    if p:  # new crop / turned photo = new URL, so no stale cached thumbnail
        return redirect(url_for("photo", pid=p["id"], thumb=1, v=(p["crop"] or p["file"]).rsplit("/", 1)[-1][:12]))
    b = q("SELECT cover_url FROM books WHERE id=?", (bid,), one=True)
    if b and b["cover_url"]:
        return redirect(b["cover_url"])
    abort(404)


@app.get("/favicon.ico")
def favicon():
    return send_file(HERE / "boighor.ico", mimetype="image/x-icon", max_age=86400)


@app.get("/manifest.json")
def manifest():
    """Lets the phone page be added to the home screen and open full-screen like an app."""
    return jsonify(name="Boighor", short_name="Boighor", start_url="/phone", scope="/", display="standalone",
                   background_color="#faf8f4", theme_color="#1f6f5c",
                   icons=[{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                          {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}])


@app.get("/icon-<int:size>.png")
def app_icon(size):
    if size not in (180, 192, 512):
        abort(404)
    from PIL import Image
    img = Image.open(HERE / "boighor.ico")
    img.size = max(img.ico.sizes())  # largest picture inside the .ico
    buf = io.BytesIO()
    img.convert("RGBA").resize((size, size), Image.LANCZOS).save(buf, "PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png", max_age=86400)


@app.get("/qr.png")
def qr_png():
    import zxingcpp
    import numpy as np
    from PIL import Image
    text = tg_link() if request.args.get("for") == "telegram" else phone_url()
    if not text:
        abort(404)
    img = zxingcpp.write_barcode_to_image(zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.QRCode), scale=8)
    buf = io.BytesIO()
    Image.fromarray(np.array(img)).save(buf, "PNG")
    buf.seek(0)
    resp = send_file(buf, mimetype="image/png")
    resp.headers["Cache-Control"] = "no-store"  # the address changes with the network: never show an old code
    return resp


@app.get("/api/phone-link")
def api_phone_link():
    """The phone address right now (it changes when the PC switches Wi-Fi / hotspot)."""
    ip = lan_ip()
    return jsonify(url=phone_url(), online=ip != "127.0.0.1")


def lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent; just picks the Wi-Fi interface
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def phone_url():
    """Plain http: opens with no security warning. Camera app + gallery uploads don't need https;
    only the optional live barcode scanner switches to secure_phone_url()."""
    return f"http://{lan_ip()}:{PORT}/phone"


def secure_phone_url():
    return f"https://{lan_ip()}:{PHONE_PORT}/phone"


def ensure_cert():
    """Self-signed certificate, kept in the data folder so the phone's 'proceed anyway' choice sticks."""
    cert, key = DATA / "cert.pem", DATA / "key.pem"
    if cert.exists() and key.exists():
        return str(cert), str(key)
    from datetime import timedelta
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    k = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Boighor")])
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(k.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(datetime.utcnow() - timedelta(days=1))
         .not_valid_after(datetime.utcnow() + timedelta(days=3650)).sign(k, hashes.SHA256()))
    key.write_bytes(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()))
    cert.write_bytes(c.public_bytes(serialization.Encoding.PEM))
    return str(cert), str(key)


@app.post("/api/scan")
def api_scan():
    """Live barcode check on a small camera frame from the phone. Returns the ISBN if one is visible."""
    import cv2
    import numpy as np
    import zxingcpp
    data = np.frombuffer(request.get_data()[:3_000_000], np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)
    if img is None:
        abort(400, "Not an image")
    for r in zxingcpp.read_barcodes(img, formats=zxingcpp.BarcodeFormat.EAN13 | zxingcpp.BarcodeFormat.UPCA):
        t = r.text
        if pipeline.isbn_ok(t) and t.startswith(("978", "979")):
            return jsonify(isbn=t)
    return jsonify(isbn=None)


# ---------------- import: many photos at once (taken earlier, or offline) ----------------
def import_dir() -> Path:
    d = DATA / "import"
    d.mkdir(parents=True, exist_ok=True)
    return d


def import_worker():
    while True:
        if not import_step():
            time.sleep(1)


def import_step() -> bool:
    """Quick first look at one imported photo (type, barcode/ISBN, when it was taken). False if none waiting."""
    r = q("SELECT * FROM imports WHERE status='new' ORDER BY id LIMIT 1", one=True)
    if not r:
        return False
    run("UPDATE imports SET status='reading' WHERE id=?", (r["id"],))
    path = import_dir() / r["file"]
    try:
        info = pipeline.quick_read(path)
        named = pipeline.kind_from_name(r["name"])
        kind = r["kind"] if r["kind_by"] == "user" else (named or info["kind"])
        kind_by = r["kind_by"] or ("name" if named else None)
        run("UPDATE imports SET kind=?, kind_by=?, isbn=?, taken=?, status='ready' WHERE id=?",
            (kind, kind_by, info["isbn"], pipeline.photo_time(path) or r["taken"], r["id"]))
    except Exception:
        traceback.print_exc()
        run("UPDATE imports SET status='error' WHERE id=?", (r["id"],))
    return True


def import_groups():
    """Ready photos, in shooting order, split into proposed books."""
    rows = [dict(r) for r in q("SELECT * FROM imports WHERE status='ready'")]
    for r in rows:  # time taken: from the photo itself (EXIF), else the file's time
        r["taken"] = r["taken"] or r["seq"]
    # shooting order: folder, then time taken, then name
    rows.sort(key=lambda r: (r["folder"] or "", r["taken"] or 0, r["name"] or ""))
    cover_first = get_settings().get("import_cover_first") == "1"
    nums = pipeline.group_photos(rows, cover_first=cover_first)
    groups = {}
    for r, g in zip(rows, nums):
        groups.setdefault(g, []).append(r)
    return [groups[k] for k in sorted(groups)]


@app.get("/import")
def import_page():
    return render_template("import.html", cover_first=get_settings().get("import_cover_first") == "1")


@app.post("/api/import/upload")
def api_import_upload():
    """One original photo (from the PC or the phone gallery). Duplicates of earlier imports are skipped."""
    import hashlib
    f = request.files.get("photo")
    if not f:
        abort(400, "No photo")
    data = f.read()
    sha1 = hashlib.sha1(data).hexdigest()
    if q("SELECT 1 FROM imports WHERE sha1=? AND status<>'error'", (sha1,), one=True):
        return jsonify(dup=True)
    from PIL import Image
    try:
        Image.open(io.BytesIO(data)).verify()
    except Exception:
        abort(400, "Not a photo the PC can read")
    ext = Path(f.filename or "").suffix.lower()
    name = uuid.uuid4().hex + (ext if ext in (".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp") else ".jpg")
    (import_dir() / name).write_bytes(data)
    rel = (request.form.get("path") or f.filename or "").replace("\\", "/")
    folder = rel.rsplit("/", 1)[0] if "/" in rel else ""
    mtime = request.form.get("mtime", type=float)  # file time from the browser, used if the photo has no EXIF time
    run("INSERT INTO imports (file, name, folder, sha1, seq, status, created_at) VALUES (?, ?, ?, ?, ?, 'new', ?)",
        (name, rel.rsplit("/", 1)[-1], folder, sha1, (mtime or 0) / 1000 or time.time(), now()))
    return jsonify(ok=True)


@app.get("/api/import/state")
def api_import_state():
    counts = {r["status"]: r["n"] for r in q("SELECT status, COUNT(*) n FROM imports GROUP BY status")}
    groups = [[{k: r[k] for k in ("id", "kind", "kind_by", "isbn", "name", "folder", "split")} for r in g]
              for g in import_groups()]
    return jsonify(counts=counts, groups=groups)


@app.get("/import/thumb/<int:iid>")
def import_thumb(iid):
    r = q("SELECT file FROM imports WHERE id=?", (iid,), one=True) or abort(404)
    from PIL import Image, ImageOps
    img = ImageOps.exif_transpose(Image.open(import_dir() / r["file"])).convert("RGB")
    img.thumbnail((300, 300))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    buf.seek(0)
    return send_file(buf, mimetype="image/jpeg", max_age=3600)


@app.post("/api/import/item/<int:iid>")
def api_import_item(iid):
    """Fix the proposal: {"split": "new"|"join"|null}, {"kind": ...} or {"remove": true}."""
    r = q("SELECT * FROM imports WHERE id=?", (iid,), one=True) or abort(404)
    body = request.get_json(silent=True) or {}
    if body.get("remove"):
        (import_dir() / r["file"]).unlink(missing_ok=True)
        run("DELETE FROM imports WHERE id=?", (iid,))
    if "split" in body:
        run("UPDATE imports SET split=? WHERE id=?", (body["split"] if body["split"] in ("new", "join") else None, iid))
    if body.get("kind") in ("cover", "details", "barcode"):
        run("UPDATE imports SET kind=?, kind_by='user' WHERE id=?", (body["kind"], iid))
    return jsonify(ok=True)


@app.post("/api/import/options")
def api_import_options():
    set_setting("import_cover_first", "1" if (request.get_json(silent=True) or {}).get("cover_first") else "0")
    return jsonify(ok=True)


@app.post("/api/import/commit")
def api_import_commit():
    """Turn each proposed group into a book; they then go through the normal reading queue."""
    if q("SELECT 1 FROM imports WHERE status IN ('new','reading')", one=True):
        abort(409, "Still looking at photos; try again in a moment")
    made = 0
    for group in import_groups():
        bid = run("INSERT INTO books (status, created_at, updated_at) VALUES ('queued', ?, ?)", (now(), now()))
        for r in group:
            src = import_dir() / r["file"]
            try:
                name = save_photo(src, bid)
            except Exception:
                traceback.print_exc()
                continue
            run("INSERT INTO photos (book_id, file, kind, kind_by, created_at) VALUES (?, ?, ?, ?, ?)",
                (bid, name, r["kind"], "user" if r["kind_by"] in ("user", "name") else None, now()))
            run("UPDATE imports SET status='done', file=NULL WHERE id=?", (r["id"],))  # sha1 kept: no re-imports
            src.unlink(missing_ok=True)
        made += 1
    return jsonify(books=made)


@app.post("/api/import/clear")
def api_import_clear():
    for r in q("SELECT file FROM imports WHERE status<>'done' AND file IS NOT NULL"):
        (import_dir() / r["file"]).unlink(missing_ok=True)
    run("DELETE FROM imports WHERE status<>'done'")
    return jsonify(ok=True)


# ---------------- Telegram bot (each user's own bot: token from @BotFather, pasted in Settings) ----------------
# The PC asks Telegram for new messages (long polling): no server, no open ports, works over mobile data.
# An album = one book. Loose photos collect into one book until "Next book" (or 10 quiet minutes).
TG_API = "https://api.telegram.org"
TG_ALBUM_WAIT = 5     # seconds after an album's last photo before it's read
TG_IDLE_CLOSE = 600   # loose photos: the book closes by itself after 10 quiet minutes
KIND_WORDS = {"cover": "cover", "front": "cover", "প্রচ্ছদ": "cover", "কভার": "cover",
              "details": "details", "detail": "details", "imprint": "details", "info": "details", "তথ্য": "details",
              "barcode": "barcode", "isbn": "barcode", "বারকোড": "barcode"}
TG_HELP = ("📚 Boighor bot\n\n"
           "➕ Add a book: send its photos (cover, details page, barcode: any of them).\n"
           "   • Together as an album = one book.\n"
           "   • Or one by one, then tap ✅ Next book.\n"
           "   • Optional caption: cover / details / barcode.\n"
           "   • Sharpest results: send them as a File.\n\n"
           "Each book comes back as a card with buttons: ✅ Looks right, ✏️ Fix, 🏷 Shelf & rating, "
           "📷 Add photos, 🔄 Read again, 🖼 Turn cover, 🗑 Delete.\n\n"
           "🔍 Type any title, author or ISBN to search. Tap a /b12-style number to open that book.\n"
           "Buttons below: ⚠️ To check · 📚 Recent · 📊 Stats · 📤 Excel")
TG_NEXT_BUTTON = {"inline_keyboard": [[{"text": "✅ Next book", "callback_data": "next"}]]}
TG_MENU = {"keyboard": [[{"text": "⚠️ To check"}, {"text": "📚 Recent"}],
                        [{"text": "🔍 Search"}, {"text": "📊 Stats"}],
                        [{"text": "📤 Excel"}, {"text": "❓ Help"}]],
           "resize_keyboard": True, "is_persistent": True,
           "input_field_placeholder": "Send book photos, or type to search"}
TG_MENU_WORDS = {"⚠️ To check": "/check", "📚 Recent": "/last", "🔍 Search": "/find", "📊 Stats": "/stats",
                 "📤 Excel": "/excel", "❓ Help": "/help"}
TG_COMMANDS = [("check", "Books that need a look"), ("last", "Latest books"), ("find", "Search: /find title"),
               ("stats", "How many books"), ("excel", "Catalog as a spreadsheet"),
               ("next", "Finish this book, start the next"), ("cancel", "Stop editing"), ("help", "How to use")]
EDIT_FIELDS = [("title", "Title"), ("authors", "Author"), ("publisher", "Publisher"), ("year", "Year"),
               ("edition", "Edition"), ("price", "Price"), ("isbn13", "ISBN"), ("title_en", "English title"),
               ("authors_en", "English author"), ("translator", "Translator"), ("location", "Where it is"),
               ("notes", "Notes")]
FIELD_LABEL = dict(EDIT_FIELDS)


class TgError(Exception):
    def __init__(self, msg, network=False):
        super().__init__(msg)
        self.network = network  # no internet: try the same message again later


def tg(method, token=None, files=None, _timeout=30, **params):
    """Call the Telegram Bot API. Errors never include the URL (it contains the bot token)."""
    token = token or get_settings().get("telegram_token")
    if not token:
        raise TgError("No bot token")
    try:
        if files:
            data = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in params.items()}
            r = requests.post(f"{TG_API}/bot{token}/{method}", data=data, files=files, timeout=_timeout)
        else:
            r = requests.post(f"{TG_API}/bot{token}/{method}", json=params, timeout=_timeout)
        j = r.json()
    except requests.RequestException as e:
        raise TgError(e.__class__.__name__, network=True) from None
    except ValueError:
        raise TgError("Telegram sent a bad reply", network=True) from None
    if not j.get("ok"):
        raise TgError(j.get("description") or "Telegram error", network=r.status_code in (429, 500, 502, 503, 504))
    return j["result"]


def tg_send(chat, text, **kw):
    """Best effort: a lost reply never loses a photo."""
    try:
        return tg("sendMessage", chat_id=chat, text=text[:4000], **kw)
    except TgError as e:
        print(f"{now()} telegram reply failed: {e}")


def tg_download(file_id) -> bytes:
    token = get_settings().get("telegram_token")
    path = tg("getFile", file_id=file_id)["file_path"]
    try:
        r = requests.get(f"{TG_API}/file/bot{token}/{path}", timeout=90)
        r.raise_for_status()
        return r.content
    except requests.RequestException as e:
        raise TgError(e.__class__.__name__, network=True) from None


def tg_chats() -> dict:
    return json.loads(get_settings().get("telegram_chats") or "{}")


def tg_link():
    s = get_settings()
    return f"https://t.me/{s['telegram_bot']}?start={s['telegram_code']}" if s.get("telegram_bot") else ""


def tg_open_book(chat):
    r = q("SELECT id FROM books WHERE status='capturing' AND tg_chat=? AND tg_group IS NULL ORDER BY id LIMIT 1",
          (str(chat),), one=True)
    return r["id"] if r else None


def tg_new_book(chat, group=None):
    return run("INSERT INTO books (status, created_at, updated_at, tg_chat, tg_group) VALUES ('capturing', ?, ?, ?, ?)",
               (now(), now(), str(chat), group))


def tg_close(bid, chat):
    n = len(photos_of(bid))
    run("UPDATE books SET status='queued', updated_at=? WHERE id=? AND status='capturing'", (now(), bid))
    tg_send(chat, f"📚 Book #{bid}: {n} photo{'s' * (n != 1)}. Reading it now; I'll tell you what I find.")


def tg_next(chat, quiet=False):
    bid = tg_open_book(chat)
    if bid and photos_of(bid):
        tg_close(bid, chat)
    elif not quiet:
        tg_send(chat, "No photos yet. Send the cover, details page or barcode of a book.")


def tg_handle(u):
    if "my_chat_member" in u:  # added to / removed from the backup channel
        return tg_backup_chat_changed(u)
    if "callback_query" in u:  # a button on a card
        return tg_callback(u["callback_query"])
    m = u.get("message")
    if not m:
        return
    chat = m["chat"]["id"]
    text = (m.get("text") or "").strip()
    if str(chat) not in tg_chats():  # linking: the code from Settings (QR / link opens "/start <code>")
        code = get_settings().get("telegram_code")
        if code and text and text.split()[-1] == code:
            chats = tg_chats()
            chats[str(chat)] = (m.get("from") or {}).get("first_name") or str(chat)
            set_setting("telegram_chats", json.dumps(chats, ensure_ascii=False))
            set_setting("telegram_code", secrets.token_hex(5))  # each link works once
            tg_send(chat, "✅ Linked to Boighor on your PC.\n\n" + TG_HELP, reply_markup=TG_MENU)
            tg_find_backup(chat)
        else:
            tg_send(chat, "This is a private Boighor bot. To use it, open Boighor on the PC → Settings → Telegram "
                          "and scan the code there.")
        return
    doc = m.get("document") or {}
    file_id = (m["photo"][-1]["file_id"] if m.get("photo")
               else doc.get("file_id") if (doc.get("mime_type") or "").startswith("image/") else None)
    if file_id:
        return tg_photo(chat, m, file_id)
    if doc:
        return tg_send(chat, "That file isn't a photo. Send a picture of the book.")
    text = TG_MENU_WORDS.get(text, text)
    pending = tg_pending().get(str(chat))
    if pending and text and not text.startswith("/"):  # the answer to "Send the new Title..."
        return tg_apply_edit(chat, pending, text)
    cmd, _, arg = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    if cmd.startswith("/") and pending:
        tg_set_pending(chat, None)  # any command ends an unfinished edit
    book_cmd = re.fullmatch(r"/b(\d+)", cmd)
    if book_cmd:
        tg_send_card(chat, int(book_cmd.group(1)))
    elif cmd in ("/start", "/help", ""):
        tg_send(chat, TG_HELP, reply_markup=TG_MENU)
    elif cmd == "/cancel":
        tg_send(chat, "OK, nothing changed.", reply_markup=TG_MENU)
    elif cmd == "/next":
        tg_next(chat)
    elif cmd == "/check":
        rows = q("SELECT id FROM books WHERE status='review' ORDER BY id")
        if rows:
            tg_send_card(chat, rows[0]["id"], note=f"⚠️ {len(rows)} book{'s' * (len(rows) != 1)} to check. "
                                                   "Here's the first:")
        else:
            n = q("SELECT COUNT(*) n FROM books WHERE status='final'", one=True)["n"]
            tg_send(chat, f"🎉 Nothing to check. All {n} books are done.")
    elif cmd == "/last":
        rows = q("SELECT * FROM books WHERE status NOT IN ('capturing') ORDER BY id DESC LIMIT 10")
        tg_send(chat, ("📚 Latest books (tap a number to open):\n\n" + "\n".join(tg_line(r) for r in rows))
                if rows else "No books yet. Send some photos to add the first one!")
    elif cmd == "/stats":
        c = {r["status"]: r["n"] for r in q("SELECT status, COUNT(*) n FROM books GROUP BY status")}
        today = datetime.now().strftime("%Y-%m-%d")
        n_today = q("SELECT COUNT(*) n FROM books WHERE status<>'capturing' AND created_at>=?", (today,), one=True)["n"]
        isbn = q("SELECT COUNT(*) n FROM books WHERE status IN ('review','final') AND IFNULL(isbn13,'')<>''",
                 one=True)["n"]
        shelves = {r["shelf"]: r["n"] for r in q("SELECT shelf, COUNT(*) n FROM books WHERE IFNULL(shelf,'')<>'' "
                                                 "GROUP BY shelf")}
        lines = [f"📚 {c.get('final', 0) + c.get('review', 0)} books in your catalog",
                 f"✅ {c.get('final', 0)} done   ⚠️ {c.get('review', 0)} to check",
                 f"⏳ {c.get('queued', 0) + c.get('processing', 0)} being read   🆕 {n_today} added today",
                 f"🔢 {isbn} with an ISBN"]
        if shelves:
            lines.append("📖 " + "   ".join(f"{k}: {v}" for k, v in shelves.items()))
        tg_send(chat, "\n".join(lines))
    elif cmd == "/excel":
        try:
            tg("sendDocument", chat_id=chat, _timeout=120, caption="📤 Your whole catalog",
               files={"document": (f"boighor-{datetime.now():%Y-%m-%d}.xlsx", excel_bytes())})
        except TgError as e:
            tg_send(chat, f"Couldn't send the spreadsheet: {e}")
    elif cmd.startswith("/") and cmd != "/find":
        tg_send(chat, TG_HELP, reply_markup=TG_MENU)
    else:  # anything else: search
        words = (arg if cmd == "/find" else text).strip()
        if not words:
            return tg_send(chat, "🔍 Type a title, author, publisher or ISBN.")
        like = f"%{pipeline.nfc(words)}%"
        rows = q("SELECT * FROM books WHERE status IN ('review','final') AND (title LIKE ? OR title_en LIKE ? OR "
                 "authors LIKE ? OR authors_en LIKE ? OR publisher LIKE ? OR isbn13 LIKE ? OR tags LIKE ?) "
                 "ORDER BY id LIMIT 20", [like] * 7)
        if len(rows) == 1:
            tg_send_card(chat, rows[0]["id"])
        elif rows:
            tg_send(chat, f"🔍 {len(rows)} found for “{words}” (tap a number to open):\n\n"
                    + "\n".join(tg_line(r) for r in rows))
        else:
            tg_send(chat, f"Nothing found for “{words}”.")


def tg_line(b):
    who = b["authors"] or b["authors_en"]
    icon = {"review": " ⚠️", "queued": " ⏳", "processing": " ⏳"}.get(b["status"], "")
    return (f"/b{b['id']}  {b['title'] or b['title_en'] or 'Untitled'}" + (f" — {who}" if who else "")
            + (f" ({b['year']})" if b["year"] else "") + icon)


# ----- book cards: one message per book, with buttons that act on it -----
def tg_uid(bid):
    """A book's lasting id for buttons (its number can change when earlier books are deleted)."""
    r = q("SELECT uid FROM books WHERE id=?", (bid,), one=True)
    if r and not r["uid"]:
        run("UPDATE books SET uid=? WHERE id=? AND uid IS NULL", (secrets.token_hex(4), bid))
        r = q("SELECT uid FROM books WHERE id=?", (bid,), one=True)
    return r and r["uid"]


def tg_card_text(b, note=""):
    lines = [note, ""] if note else []
    lines.append(f"📘 #{b['id']}  {b['title'] or b['title_en'] or 'Untitled'}")
    who = b["authors"] or b["authors_en"]
    if who:
        lines.append(f"✍️ {who}")
    if b["title_en"] and b["title"] and b["title_en"] != b["title"]:
        lines.append("🔤 " + b["title_en"] + (f" — {b['authors_en']}" if b["authors_en"] else ""))
    if b["translator"]:
        lines.append(f"🌐 Translated by {b['translator']}")
    pub = " · ".join(x for x in (b["publisher"], b["year"] or b["first_published"], b["edition"]) if x)
    if pub:
        lines.append(f"🏢 {pub}")
    money = "   ".join(x for x in ((f"💰 {b['price']}" if b["price"] else ""),
                                    (f"🔢 {b['isbn13']}" if b["isbn13"] else "")) if x)
    if money:
        lines.append(money)
    mine = "   ".join(x for x in ((f"📖 {b['shelf']}" if b["shelf"] else ""),
                                   ("⭐" * int(b["rating"]) if (b["rating"] or "").isdigit() else ""),
                                   (f"📍 {b['location']}" if b["location"] else "")) if x)
    if mine:
        lines.append(mine)
    if b["notes"]:
        lines.append(f"📝 {b['notes']}")
    lines.append("")
    lines.append({"final": "✅ Done", "review": "⚠️ Needs a look", "queued": "⏳ Being read…",
                  "processing": "⏳ Being read…", "capturing": "📷 Waiting for photos"}.get(b["status"], b["status"]))
    if b["status"] == "review":
        lines += [f"• {p}" for p in json.loads(b["problems"] or "[]")]
    return "\n".join(lines)


def tg_button(text, data):
    return {"text": text, "callback_data": data}


def tg_card_keys(b, view="main"):
    u = tg_uid(b["id"])
    if view == "edit":
        btns = [tg_button(label, f"ef:{u}:{f}") for f, label in EDIT_FIELDS]
        return {"inline_keyboard": [btns[i:i + 3] for i in range(0, len(btns), 3)] + [[tg_button("⬅ Back", f"bk:{u}")]]}
    if view == "shelf":
        return {"inline_keyboard": [
            [tg_button(("● " if b["shelf"] == s else "") + s, f"sh:{u}:{s}") for s in ("Read", "Reading", "To read")],
            [tg_button(f"{n}⭐", f"rt:{u}:{n}") for n in range(1, 6)],
            [tg_button("✖ Clear", f"sh:{u}:"), tg_button("⬅ Back", f"bk:{u}")]]}
    if view == "turn":
        return {"inline_keyboard": [[tg_button("⟲ Left", f"tc:{u}:left"), tg_button("⟳ Right", f"tc:{u}:right"),
                                     tg_button("⇋ Mirror", f"tc:{u}:flip")], [tg_button("⬅ Back", f"bk:{u}")]]}
    if view == "delete":
        return {"inline_keyboard": [[tg_button("🗑 Yes, delete it", f"dy:{u}"), tg_button("Cancel", f"bk:{u}")]]}
    first = ([tg_button("✅ Looks right", f"ok:{u}"), tg_button("✏️ Fix", f"ed:{u}")] if b["status"] == "review"
             else [tg_button("✏️ Edit", f"ed:{u}"), tg_button("🏷 Shelf & rating", f"sv:{u}")])
    rows = [first, [tg_button("📷 Add photos", f"ad:{u}"), tg_button("🔄 Read again", f"rr:{u}")]]
    last = [tg_button("🏷 Shelf & rating", f"sv:{u}")] if b["status"] == "review" else []
    if tg_cover_photo(b["id"]):
        last.append(tg_button("🖼 Turn cover", f"tv:{u}"))
    last.append(tg_button("🗑 Delete", f"dl:{u}"))
    rows.append(last)
    return {"inline_keyboard": rows}


def tg_cover_photo(bid):
    return (q("SELECT * FROM photos WHERE book_id=? AND kind='cover' ORDER BY id LIMIT 1", (bid,), one=True)
            or q("SELECT * FROM photos WHERE book_id=? AND IFNULL(kind,'')<>'barcode' ORDER BY id LIMIT 1",
                 (bid,), one=True))


def tg_cover_jpeg(bid):
    p = tg_cover_photo(bid)
    if not p:
        return None
    from PIL import Image
    path = PHOTOS / (p["crop"] if p["crop"] and (PHOTOS / p["crop"]).exists() else p["file"])
    img = Image.open(path).convert("RGB")
    img.thumbnail((900, 900))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82)
    return buf.getvalue()


def tg_send_card(chat, bid, note=""):
    b = q("SELECT * FROM books WHERE id=?", (bid,), one=True)
    if not b:
        return tg_send(chat, f"There's no book #{bid}. Tap 📚 Recent to see your books.")
    text, keys = tg_card_text(b, note), tg_card_keys(b)
    img = tg_cover_jpeg(bid)
    if img:
        return tg("sendPhoto", chat_id=chat, caption=text[:1024], reply_markup=keys, _timeout=60,
                  files={"photo": ("cover.jpg", img)})
    return tg("sendMessage", chat_id=chat, text=text[:4000], reply_markup=keys)


def tg_edit_card(msg, bid, view="main", note=""):
    """Redraw the card the button was pressed on (no new message)."""
    b = q("SELECT * FROM books WHERE id=?", (bid,), one=True) if bid else None
    text = tg_card_text(b, note) if b else (note or "🗑 This book was deleted.")
    keys = tg_card_keys(b, view) if b else {"inline_keyboard": []}
    where = {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"], "reply_markup": keys}
    try:
        if msg.get("photo"):
            tg("editMessageCaption", caption=text[:1024], **where)
        else:
            tg("editMessageText", text=text[:4000], **where)
    except TgError as e:
        if e.network:
            raise
        if "not modified" not in str(e):
            print(f"{now()} telegram card not updated: {e}")


def tg_pending() -> dict:
    return json.loads(get_settings().get("tg_pending") or "{}")


def tg_set_pending(chat, value):
    p = tg_pending()
    if value:
        p[str(chat)] = value
    else:
        p.pop(str(chat), None)
    set_setting("tg_pending", json.dumps(p))


def tg_apply_edit(chat, pending, text):
    uid, field = pending
    r = q("SELECT id FROM books WHERE uid=?", (uid,), one=True)
    tg_set_pending(chat, None)
    if not r:
        return tg_send(chat, "That book isn't in your catalog any more.", reply_markup=TG_MENU)
    save_book(r["id"], {field: "" if text == "-" else text})
    tg_send(chat, f"✏️ {FIELD_LABEL.get(field, field)} saved.", reply_markup=TG_MENU)
    tg_send_card(chat, r["id"])


def tg_refresh_later(bid, chat):
    """Book read again: send its new card to this chat when done."""
    run("UPDATE books SET tg_chat=?, tg_notified=NULL WHERE id=?", (str(chat), bid))


def tg_callback(cq):
    msg, data = cq.get("message") or {}, cq.get("data") or ""
    chat = (msg.get("chat") or {}).get("id")
    toast = None
    try:
        if str(chat) not in tg_chats():
            toast = "Not linked to this Boighor."
        elif data == "next":
            tg_next(chat)
        else:
            toast = tg_book_button(chat, msg, *(data.split(":", 2) + ["", ""])[:3])
    finally:
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"], **({"text": toast} if toast else {}))
        except TgError:
            pass


def tg_book_button(chat, msg, act, uid, extra):
    r = q("SELECT * FROM books WHERE uid=?", (uid,), one=True)
    if not r:
        tg_edit_card(msg, None)
        return "That book isn't in your catalog any more."
    bid = r["id"]
    busy = r["status"] in ("queued", "processing")
    views = {"ed": "edit", "sv": "shelf", "tv": "turn", "dl": "delete", "bk": "main"}
    if act in views:
        tg_edit_card(msg, bid, views[act])
    elif act == "ok":
        save_book(bid, {}, finalise=True)
        tg_edit_card(msg, bid)
        nxt = (q("SELECT id FROM books WHERE status='review' AND id>? ORDER BY id LIMIT 1", (bid,), one=True)
               or q("SELECT id FROM books WHERE status='review' ORDER BY id LIMIT 1", one=True))
        left = q("SELECT COUNT(*) n FROM books WHERE status='review'", one=True)["n"]
        if nxt:
            tg_send_card(chat, nxt["id"], note=f"⚠️ Next to check ({left} left):")
        else:
            tg_send(chat, "🎉 All books checked!")
        return "Done ✅"
    elif act == "ef":
        if extra not in FIELD_LABEL:
            return None
        tg_set_pending(chat, [uid, extra])
        tg_send(chat, f"✏️ Send the new {FIELD_LABEL[extra]} for #{bid}.\nNow: {r[extra] or '(empty)'}\n\n"
                      "Send - to clear it, or /cancel.",
                reply_markup={"force_reply": True, "input_field_placeholder": FIELD_LABEL[extra]})
    elif act == "sh":
        save_book(bid, {"shelf": extra if extra in ("Read", "Reading", "To read") else "",
                        **({} if extra else {"rating": ""})})
        tg_edit_card(msg, bid)
        return "Saved"
    elif act == "rt" and extra.isdigit():
        save_book(bid, {"rating": extra})
        tg_edit_card(msg, bid)
        return "⭐" * int(extra)
    elif act in ("rr", "tc", "ad", "dy") and r["status"] == "processing":
        return "It's being read right now. Try again in a moment."
    elif act == "rr":
        run("UPDATE books SET status='queued', updated_at=? WHERE id=?", (now(), bid))
        tg_refresh_later(bid, chat)
        tg_edit_card(msg, bid, note="🔄 Reading it again; I'll send the result.")
        return "Reading again"
    elif act == "tc":
        p = tg_cover_photo(bid)
        if p and rotate_photo(p["id"], extra):
            if not busy and r["status"] != "capturing":
                tg_refresh_later(bid, chat)
            tg_edit_card(msg, bid, note="🖼 Turned. Reading it again; I'll send the updated book.")
            return "Turned"
    elif act == "ad":
        tg_next(chat, quiet=True)  # finish any loose photos first
        run("UPDATE books SET status='capturing', tg_chat=?, tg_group=NULL, tg_notified=NULL, updated_at=? "
            "WHERE id=?", (str(chat), now(), bid))
        if get_settings().get("current_book") == str(bid):
            set_setting("current_book", "")
        tg_send(chat, f"📷 Send more photos for #{bid} {r['title'] or ''}, then tap ✅ Done.",
                reply_markup={"inline_keyboard": [[tg_button("✅ Done", "next")]]})
    elif act == "dy":
        title = r["title"] or "Untitled"
        delete_book(bid)
        tg_edit_card(msg, None, note=f"🗑 Deleted #{bid} {title}.")
        return "Deleted"
    return None


def tg_photo(chat, m, file_id):
    group = m.get("media_group_id")
    if group:
        r = q("SELECT id FROM books WHERE tg_group=? AND tg_chat=?", (group, str(chat)), one=True)
        if r:
            bid = r["id"]
        else:
            tg_next(chat, quiet=True)  # an album is a book of its own: finish loose photos first
            bid = tg_new_book(chat, group)
    else:
        bid = tg_open_book(chat) or tg_new_book(chat)
    data = tg_download(file_id)  # no internet: raises, and the same message is tried again later
    try:
        name = save_photo(io.BytesIO(data), bid)
    except Exception:
        return tg_send(chat, "I couldn't open that picture. Try sending it again.")
    words = (m.get("caption") or "").strip().lower().split()
    kind = KIND_WORDS.get(words[0]) if words else None
    run("INSERT INTO photos (book_id, file, kind, kind_by, created_at) VALUES (?, ?, ?, ?, ?)",
        (bid, name, kind, "user" if kind else None, now()))
    run("UPDATE books SET updated_at=? WHERE id=?", (now(), bid))
    if not group:
        n = len(photos_of(bid))
        tg_send(chat, f"📷 Photo {n} for book #{bid}. Send more, or tap ✅ Next book when this book is done.",
                reply_markup=TG_NEXT_BUTTON)


def tg_tick():
    """Close finished albums / idle books, and send each read book's result back to its chat."""
    t = time.time()
    for b in q("SELECT id, tg_chat, tg_group, updated_at FROM books WHERE status='capturing' AND tg_chat IS NOT NULL"):
        wait = TG_ALBUM_WAIT if b["tg_group"] else TG_IDLE_CLOSE
        if photos_of(b["id"]) and t - datetime.fromisoformat(b["updated_at"]).timestamp() >= wait:
            tg_close(b["id"], b["tg_chat"])
    for b in q("SELECT * FROM books WHERE tg_chat IS NOT NULL AND tg_notified IS NULL AND status IN ('review','final')"):
        try:
            tg_send_card(b["tg_chat"], b["id"], note="📚 Here's what I found:" if b["status"] == "final"
                         else "⚠️ Here's what I found. Please check it:")
        except TgError as e:
            if e.network:
                continue  # no internet: tell them later
            print(f"{now()} telegram result not sent: {e}")
        except Exception:
            traceback.print_exc()
        run("UPDATE books SET tg_notified='1' WHERE id=?", (b["id"],))


def tg_poller():
    menu_set = None
    while True:
        token = get_settings().get("telegram_token")
        if not token:
            time.sleep(3)
            continue
        if menu_set != token:  # the "/" menu in Telegram
            try:
                tg("setMyCommands", token=token, commands=[{"command": c, "description": t} for c, t in TG_COMMANDS])
                menu_set = token
            except TgError:
                pass
        try:
            ups = tg("getUpdates", token=token, offset=int(get_settings().get("telegram_offset") or 0),
                     timeout=25, allowed_updates=["message", "callback_query", "my_chat_member"], _timeout=40)
        except TgError as e:
            print(f"{now()} telegram: {e}")
            time.sleep(10)
            continue
        for u in ups:
            if get_settings().get("telegram_token") != token:
                break  # bot changed or removed meanwhile
            try:
                tg_handle(u)
            except TgError as e:
                if e.network:
                    time.sleep(10)
                    break  # same message again, once the internet is back
                print(f"{now()} telegram: {e}")
            except Exception:
                traceback.print_exc()
            set_setting("telegram_offset", str(u["update_id"] + 1))


def tg_ticker():
    while True:
        time.sleep(2)
        try:
            if get_settings().get("telegram_token"):
                tg_tick()
        except Exception:
            traceback.print_exc()


# ---------------- cloud backup (a folder Google Drive / OneDrive syncs) ----------------
BACKUP_NAME = "Boighor backup"


def cloud_guesses():
    """Folders that are probably synced to the cloud on this PC."""
    home = Path.home()
    found = [p for p in (home / "OneDrive", home / "Google Drive", home / "Dropbox") if p.is_dir()]
    found += [p for p in home.glob("OneDrive - *") if p.is_dir()]
    found += [Path(f"{d}:/My Drive") for d in "DEFGHIJ" if Path(f"{d}:/My Drive").is_dir()]  # Google Drive app
    return [str(p) for p in found]


BACKUP_LOCK = threading.Lock()


def backup_now(force=False):
    """Mirror library + photos + a spreadsheet into <backup folder>/Boighor backup. Returns an error or None."""
    with BACKUP_LOCK:  # saving the folder, the timer and "Back up now" can overlap
        return _backup(force)


def _backup(force):
    s = get_settings()
    if not s.get("backup_folder"):
        return None
    dest = Path(s["backup_folder"]) / BACKUP_NAME
    try:
        (dest / "photos").mkdir(parents=True, exist_ok=True)
        have = {p.relative_to(PHOTOS).as_posix() for p in PHOTOS.rglob("*") if p.is_file()}
        there = {p.relative_to(dest / "photos").as_posix() for p in (dest / "photos").rglob("*") if p.is_file()}
        for f in sorted(have - there):  # photo names never change (a turned photo gets a new name)
            (dest / "photos" / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(PHOTOS / f, dest / "photos" / f)
        for f in there - have:
            (dest / "photos" / f).unlink(missing_ok=True)
        sig = json.dumps([tuple(q("SELECT COUNT(*), MAX(updated_at) FROM books", one=True)),
                          tuple(q("SELECT COUNT(*), MAX(id) FROM photos", one=True)), len(have)])
        if force or sig != s.get("backup_sig") or not (dest / "library.db").exists():
            tmp = dest / "library.db.part"
            src, dst = con(), sqlite3.connect(tmp)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            os.replace(tmp, dest / "library.db")  # the sync app never sees a half-written file
            (dest / "Boighor catalog.xlsx.part").write_bytes(excel_bytes())
            os.replace(dest / "Boighor catalog.xlsx.part", dest / "Boighor catalog.xlsx")
            set_setting("backup_sig", sig)
        set_setting("backup_last", now())
        set_setting("backup_error", "")
        return None
    except Exception as e:
        traceback.print_exc()
        why = f"{e.__class__.__name__}: {e}"
        set_setting("backup_error", why)
        return why


def backup_loop():
    while True:
        time.sleep(120)
        backup_now()
        try:
            tg_backup_now()
        except Exception:
            traceback.print_exc()


# Settings that belong to this PC (or are secrets): never posted to Telegram, and a restore never overwrites them.
PC_KEYS = ("photos_folder", "backup_", "telegram_", "gemini_key", "tgb_")


def restore_db(src_db: Path):
    """Copy a backed-up library over the (empty) current one, keeping this PC's own settings."""
    with con() as c:
        mine = {r[0]: r[1] for r in c.execute("SELECT key, value FROM settings")}
    s, d = sqlite3.connect(src_db), con()
    try:
        s.backup(d)
    finally:
        s.close()
        d.close()
    for k in list(mine) + [r["key"] for r in q("SELECT key FROM settings")]:
        if k.startswith(PC_KEYS) and mine.get(k):  # this PC's value wins; the backup's fills gaps (e.g. Gemini key)
            set_setting(k, mine[k])
    for k in ("backup_sig", "tgb_sig"):
        run("DELETE FROM settings WHERE key=?", (k,))
    init_db()  # an older backup gets the new columns
    compact_numbers()


def restore_backup(folder) -> str:
    """New PC: bring the library back from a backup folder. Only into an empty library, never over books."""
    src = Path(folder) / BACKUP_NAME
    if not (src / "library.db").exists():
        src = Path(folder)  # they picked the "Boighor backup" folder itself
    if not (src / "library.db").exists():
        return f"No Boighor backup found in {folder}"
    if q("SELECT 1 FROM books WHERE status<>'capturing'", one=True):
        return "Your library already has books, so nothing was restored (this is for a new or empty PC)."
    restore_db(src / "library.db")
    if (src / "photos").is_dir():
        shutil.copytree(src / "photos", PHOTOS, dirs_exist_ok=True)
    threading.Thread(target=resync_all, daemon=True).start()
    n = q("SELECT COUNT(*) n FROM books WHERE status<>'capturing'", one=True)["n"]
    return f"Restored {n} books from the backup."


# ---------------- Telegram backup: a private channel the user adds their bot to ----------------
# Every photo is posted there as a file (full quality); the library is posted after changes and pinned.
# A message pinned in the user's own chat with the bot points to the channel, so a new PC can find it.
TG_POST_GAP = 3.1   # Telegram allows a bot about 20 posts a minute in one channel
TG_BACKUP_LOCK = threading.Lock()
POINTER_RE = re.compile(r"\[(-?\d+)\]\s*$")


def tg_backup_chat_changed(u):
    """The bot was made an admin of a channel/group (backup on), or removed from it (backup off)."""
    cm = u["my_chat_member"]
    chat, who = cm["chat"], str((cm.get("from") or {}).get("id"))
    status = cm["new_chat_member"]["status"]
    if chat["type"] == "private":
        return
    if status == "administrator":
        if who not in tg_chats():
            return  # someone else added the bot: never post the library into a stranger's channel
        set_setting("telegram_backup_chat", str(chat["id"]))
        set_setting("telegram_backup_title", chat.get("title") or "Boighor backup")
        set_setting("tgb_sig", "")
        title = chat.get("title") or "your channel"
        msg = tg_send(who, f"📦 Boighor now backs up your library to “{title}”.\nKeep this message pinned: a new PC "
                           f"uses it to find your backup. [{chat['id']}]")
        if msg:
            try:
                tg("pinChatMessage", chat_id=who, message_id=msg["message_id"], disable_notification=True)
            except TgError:
                pass
        threading.Thread(target=tg_backup_now, daemon=True).start()
    elif str(chat["id"]) == get_settings().get("telegram_backup_chat") and status in ("left", "kicked", "member",
                                                                                    "restricted"):
        set_setting("telegram_backup_chat", "")
        for c in tg_chats():
            tg_send(c, f"⚠️ Boighor can no longer post to “{chat.get('title')}”, so Telegram backup is off. "
                       "Make the bot an admin of a channel again to turn it back on.")


def tg_find_backup(chat):
    """After linking on a new PC: the pinned pointer message tells us which channel holds the backup."""
    if get_settings().get("telegram_backup_chat"):
        return
    try:
        pinned = (tg("getChat", chat_id=chat).get("pinned_message") or {}).get("text") or ""
    except TgError:
        return
    m = POINTER_RE.search(pinned)
    if not m:
        return
    try:
        ch = tg("getChat", chat_id=m.group(1))
    except TgError:
        return  # channel deleted, or the bot isn't in it any more
    set_setting("telegram_backup_chat", m.group(1))
    set_setting("telegram_backup_title", ch.get("title") or "Boighor backup")
    if (ch.get("pinned_message") or {}).get("document") and not q("SELECT 1 FROM books WHERE status<>'capturing'",
                                                                   one=True):
        tg_send(chat, f"📦 Found your backup in “{ch.get('title')}”. To bring your books to this PC: "
                      "Boighor → Settings → Telegram → Restore from Telegram.")


def tg_post_file(chat, name, data, caption=""):
    r = tg("sendDocument", chat_id=chat, caption=caption[:1000], disable_notification=True, _timeout=120,
           files={"document": (name, data)})
    return r["document"]["file_id"], r["message_id"]


def tg_backup_now():
    """Post new photos and (if anything changed) the library to the backup channel. Safe to call any time."""
    chat = get_settings().get("telegram_backup_chat")
    if not chat or not get_settings().get("telegram_token") or not TG_BACKUP_LOCK.acquire(blocking=False):
        return
    try:
        have = {p.relative_to(PHOTOS).as_posix() for p in PHOTOS.rglob("*") if p.is_file()}
        done = {r["path"]: r for r in q("SELECT * FROM tg_backup")}
        new = sorted(have - set(done))
        for i, f in enumerate(new):
            if get_settings().get("telegram_backup_chat") != chat:
                return  # turned off meanwhile
            set_setting("tgb_status", f"Uploading photos: {i + 1} of {len(new)}")
            p = q("SELECT book_id, kind FROM photos WHERE file=? OR crop=?", (f, f), one=True)
            b = p and q("SELECT title FROM books WHERE id=?", (p["book_id"],), one=True)
            cap = f"#{p['book_id']} {(b and b['title']) or ''} · {p['kind'] or 'photo'}" if p else f
            fid, mid = tg_post_file(chat, f.replace("/", "_"), (PHOTOS / f).read_bytes(), cap)
            run("INSERT OR REPLACE INTO tg_backup (path, file_id, message_id) VALUES (?, ?, ?)", (f, fid, mid))
            time.sleep(TG_POST_GAP)
        for f in set(done) - have:  # deleted from the library: tidy the channel too (best effort)
            try:
                tg("deleteMessage", chat_id=chat, message_id=done[f]["message_id"])
            except TgError:
                pass
            run("DELETE FROM tg_backup WHERE path=?", (f,))
        sig = json.dumps([tuple(q("SELECT COUNT(*), MAX(updated_at) FROM books", one=True)),
                          tuple(q("SELECT COUNT(*) FROM tg_backup", one=True))])
        if sig != get_settings().get("tgb_sig"):
            tmp = DATA / "tg-backup.db"
            tmp.unlink(missing_ok=True)
            src, dst = con(), sqlite3.connect(tmp)
            try:
                src.backup(dst)
                for k in [r[0] for r in dst.execute("SELECT key FROM settings")]:
                    if k.startswith(PC_KEYS) or k == "current_book":  # no secrets in the channel
                        dst.execute("DELETE FROM settings WHERE key=?", (k,))
                dst.commit()
            finally:
                dst.close()
                src.close()
            n = q("SELECT COUNT(*) n FROM books WHERE status<>'capturing'", one=True)["n"]
            fid, mid = tg_post_file(chat, f"boighor-library-{datetime.now():%Y-%m-%d_%H%M}.db", tmp.read_bytes(),
                                    f"📚 Boighor library: {n} books. Pinned = latest.")
            tmp.unlink(missing_ok=True)
            tg("pinChatMessage", chat_id=chat, message_id=mid, disable_notification=True)
            old = get_settings().get("tgb_db_msg")
            if old:
                try:
                    tg("deleteMessage", chat_id=chat, message_id=int(old))
                except TgError:
                    pass
            set_setting("tgb_db_msg", str(mid))
            set_setting("tgb_sig", sig)
        set_setting("tgb_status", "")
        set_setting("tgb_last", now())
    except TgError as e:
        set_setting("tgb_status", f"Paused: {e}" + (" (will retry)" if e.network else ""))
    except Exception as e:
        traceback.print_exc()
        set_setting("tgb_status", f"Paused: {e.__class__.__name__}: {e}")
    finally:
        TG_BACKUP_LOCK.release()


def tg_restore():
    """New PC: library from the channel's pinned file, then every photo back from the channel."""
    try:
        resuming = get_settings().get("tgb_restoring") == "1"  # stopped half-way earlier: just fetch the rest
        if not resuming:
            if q("SELECT 1 FROM books WHERE status<>'capturing'", one=True):
                return set_setting("tgb_status", "Your library already has books, so nothing was restored.")
            chat = get_settings().get("telegram_backup_chat")
            set_setting("tgb_status", "Restoring: getting the library…")
            doc = (tg("getChat", chat_id=chat).get("pinned_message") or {}).get("document")
            if not doc:
                return set_setting("tgb_status", "No Boighor library pinned in the backup channel.")
            tmp = DATA / "tg-restore.db"
            tmp.write_bytes(tg_download(doc["file_id"]))
            restore_db(tmp)
            tmp.unlink(missing_ok=True)
            set_setting("tgb_restoring", "1")
        rows = q("SELECT path, file_id FROM tg_backup")
        for i, r in enumerate(rows):
            set_setting("tgb_status", f"Restoring photos: {i + 1} of {len(rows)}")
            dst = PHOTOS / r["path"]
            if not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(tg_download(r["file_id"]))
        set_setting("tgb_restoring", "")
        set_setting("tgb_sig", "")  # the next backup re-pins the library from this PC
        threading.Thread(target=resync_all, daemon=True).start()
        n = q("SELECT COUNT(*) n FROM books WHERE status<>'capturing'", one=True)["n"]
        set_setting("tgb_status", f"✓ Restored {n} books from Telegram.")
    except TgError as e:
        set_setting("tgb_status", f"Restore stopped: {e}. Click Restore again to continue.")
    except Exception as e:
        traceback.print_exc()
        set_setting("tgb_status", f"Restore stopped: {e.__class__.__name__}: {e}")


# ---------------- Boighor online (the Telegram bot that runs without a PC) ----------------
# This PC keeps a full copy: books added in the bot come down with their photos; changes made here go up.
# A book changed here and online since the last sync: this PC's version wins (it's the same person).
ONLINE_URL = "https://boighor-bot.boighor-online.workers.dev"
ONLINE_FIELDS = ["isbn13", "isbn10", "title", "title_en", "subtitle", "authors", "authors_en", "translator", "editor",
                 "publisher", "edition", "first_published", "year", "pages", "language", "printer", "price",
                 "cover_artist", "categories", "description", "source", "shelf", "rating", "location", "notes", "tags"]
ONLINE_LOCK = threading.Lock()


class OnlineGone(Exception):
    """The online side no longer knows this PC (unlinked, or the online library was deleted)."""


def online_url():
    return (get_settings().get("online_url") or ONLINE_URL).rstrip("/")


def online_call(method, path, body=None, raw=False):
    s = get_settings()
    r = requests.request(method, online_url() + path, json=body, timeout=60,
                         headers={"authorization": f"Bearer {s.get('online_token', '')}"})
    if r.status_code == 401:
        raise OnlineGone((r.json() if "json" in r.headers.get("content-type", "") else {}).get("error")
                         or "This PC isn't connected any more.")
    r.raise_for_status()
    return r.content if raw else r.json()


def online_connect(code) -> str:
    try:
        r = requests.post(online_url() + "/api/pair", json={"code": code.strip()}, timeout=30)
        j = r.json()
    except (requests.RequestException, ValueError) as e:
        return f"Couldn't reach Boighor online ({e.__class__.__name__}). Check the internet and try again."
    if not j.get("token"):
        return j.get("error") or "That code didn't work."
    for k, v in (("online_token", j["token"]), ("online_epoch", j.get("epoch", "")), ("online_cursor", "0"),
                 ("online_error", ""), ("online_last", "")):
        set_setting(k, v)
    run("UPDATE books SET dirty='1' WHERE status IN ('review','final')")  # first sync: this PC's books go up too
    threading.Thread(target=online_sync, daemon=True).start()
    return "Connected to Boighor online. Your books are syncing now."


def online_disconnect(why=""):
    for k in ("online_token", "online_cursor", "online_epoch"):
        set_setting(k, "")
    run("DELETE FROM online_deleted")
    set_setting("online_error", why)


def online_sync():
    """Push this PC's changes, then pull the online ones (books + photos). Safe to call any time."""
    if not get_settings().get("online_token") or not ONLINE_LOCK.acquire(blocking=False):
        return
    try:
        online_push()
        online_pull()
        set_setting("online_last", now())
        set_setting("online_error", "")
    except OnlineGone as e:
        online_disconnect(f"Disconnected: {e} This PC's books and photos are all kept.")
    except Exception as e:
        print(f"{now()} online sync: {e.__class__.__name__}: {e}")
        set_setting("online_error", f"Will retry: {e.__class__.__name__}")
    finally:
        ONLINE_LOCK.release()


def online_push():
    rows = q("SELECT * FROM books WHERE dirty='1' AND status IN ('review','final') ORDER BY id LIMIT 300")
    gone = [r["uid"] for r in q("SELECT uid FROM online_deleted")]
    if not rows and not gone:
        return
    items = [{"uid": tg_uid(r["id"]), "status": r["status"], "created_at": r["created_at"],
              "problems": json.loads(r["problems"] or "[]"), "edited": json.loads(r["edited"] or "[]"),
              "data": {f: r[f] or "" for f in ONLINE_FIELDS}} for r in rows]
    items += [{"uid": u, "deleted": True} for u in gone]
    online_call("POST", "/api/push", {"books": items})
    for r in rows:  # unless it was changed again meanwhile
        run("UPDATE books SET dirty=NULL WHERE id=? AND updated_at=?", (r["id"], r["updated_at"]))
    for u in gone:
        run("DELETE FROM online_deleted WHERE uid=?", (u,))


def online_pull():
    while True:
        s = get_settings()
        ch = online_call("GET", f"/api/changes?since={int(s.get('online_cursor') or 0)}")
        if s.get("online_epoch") and ch.get("epoch") != s["online_epoch"]:
            raise OnlineGone("the online library was deleted (/deleteme).")
        for rb in ch.get("books", []):
            online_take(rb)
        for uid in ch.get("deleted", []):
            b = q("SELECT id, dirty FROM books WHERE uid=?", (uid,), one=True)
            if b and b["dirty"] != "1":
                delete_book(b["id"], tell_online=False)
        set_setting("online_cursor", str(ch.get("cursor", 0)))
        if not ch.get("more"):
            return


def online_take(rb):
    """One book from online: create or update it here, and download photos this PC doesn't have yet."""
    local = q("SELECT * FROM books WHERE uid=?", (rb["uid"],), one=True)
    if local and (local["dirty"] == "1" or local["status"] in ("queued", "processing", "capturing")):
        return  # changed here too (this PC wins), or being read here right now
    vals = {f: str((rb.get("data") or {}).get(f) or "") for f in ONLINE_FIELDS}
    status = rb.get("status") if rb.get("status") in ("review", "final") else "final"
    problems = json.dumps(rb.get("problems") or [], ensure_ascii=False)
    if local:
        bid = local["id"]
        edited = sorted(set(json.loads(local["edited"] or "[]")) | set(rb.get("edited") or []))
        sets = ", ".join(f"{k}=?" for k in vals)
        run(f"UPDATE books SET {sets}, status=?, problems=?, edited=?, updated_at=? WHERE id=?",
            (*vals.values(), status, problems, json.dumps(edited), now(), bid))
    else:
        cols = ", ".join(vals)
        bid = run(f"INSERT INTO books ({cols}, uid, status, problems, edited, created_at, updated_at) "
                  f"VALUES ({', '.join('?' * len(vals))}, ?, ?, ?, ?, ?, ?)",
                  (*vals.values(), rb["uid"], status, problems, json.dumps(rb.get("edited") or []),
                   (rb.get("created_at") or now())[:19], now()))
    have = {r["remote_id"] for r in q("SELECT remote_id FROM photos WHERE book_id=? AND remote_id IS NOT NULL", (bid,))}
    new_photo = False
    for ph in rb.get("photos") or []:
        if str(ph["pid"]) in have:
            continue
        name = save_photo(io.BytesIO(online_call("GET", f"/api/photo/{ph['pid']}", raw=True)), bid)
        kind = ph.get("kind") if ph.get("kind") in ("cover", "details", "barcode") else None
        run("INSERT INTO photos (book_id, file, kind, kind_by, remote_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (bid, name, kind, "user" if kind else None, str(ph["pid"]), now()))
        new_photo = True
    if new_photo:
        auto_crop(bid)  # straightened copies for the PC, like photos taken here
    sync_folder(bid)


def online_loop():
    while True:
        time.sleep(60)
        online_sync()


# ---------------- pages ----------------
@app.context_processor
def common():
    s = q("SELECT COUNT(*) n FROM books WHERE status='review'", one=True)
    return {"review_count": s["n"], "STATUS_LABEL": STATUS_LABEL, "version": VERSION}


@app.get("/")
def catalog():
    qs, status = request.args.get("q", "").strip(), request.args.get("status", "")
    sql, args = "SELECT * FROM books WHERE status<>'capturing'", []
    if status:
        sql += " AND status=?"
        args.append(status)
    if qs:
        like = f"%{pipeline.nfc(qs)}%"
        sql += " AND (title LIKE ? OR title_en LIKE ? OR authors LIKE ? OR authors_en LIKE ? OR publisher LIKE ? " \
               "OR isbn13 LIKE ? OR tags LIKE ?)"
        args += [like] * 7
    books = q(sql + " ORDER BY id DESC", args)
    return render_template("catalog.html", books=books, q=qs, status=status, phone_url=phone_url())


@app.get("/phone")
def phone():
    return render_template("phone.html", secure_url=secure_phone_url())


@app.get("/review")
def review_next():
    after = request.args.get("after", 0, type=int)
    r = (q("SELECT id FROM books WHERE status='review' AND id>? ORDER BY id LIMIT 1", (after,), one=True)
         or q("SELECT id FROM books WHERE status='review' ORDER BY id LIMIT 1", one=True))
    return redirect(url_for("book_page", bid=r["id"], review=1) if r else url_for("catalog", done=1))


@app.get("/book/<int:bid>")
def book_page(bid):
    b = q("SELECT * FROM books WHERE id=?", (bid,), one=True) or abort(404)
    return render_template("book.html", b=b, photos=photos_of(bid), problems=json.loads(b["problems"] or "[]"),
                           editable=EDITABLE, personal=PERSONAL_FIELDS, shelves=SHELVES,
                           review=request.args.get("review"))


def save_book(bid, vals, finalise=False):
    """User edits (from the PC or Telegram): remembered as 'edited' so re-reading never overwrites them."""
    b = q("SELECT * FROM books WHERE id=?", (bid,), one=True)
    vals = {k: pipeline.nfc((v or "").strip()) for k, v in vals.items()}
    if "isbn13" in vals:
        vals["isbn13"] = pipeline.clean_isbn(vals["isbn13"]) or vals["isbn13"]
        if len(vals["isbn13"]) == 13 and pipeline.isbn_ok(vals["isbn13"]):
            vals["isbn10"] = pipeline.isbn10_of(vals["isbn13"])
    edited = set(json.loads(b["edited"] or "[]")) | {k for k, v in vals.items() if v != (b[k] or "")}
    vals["edited"] = json.dumps(sorted(edited))
    status = b["status"]
    if finalise:
        status = "final"
        vals["problems"] = "[]"
    sets = ", ".join(f"{k}=?" for k in vals)
    run(f"UPDATE books SET {sets}, status=?, updated_at=?, dirty='1' WHERE id=?", (*vals.values(), status, now(), bid))
    sync_folder(bid)  # folder name follows the title


def delete_book(bid, tell_online=True):
    b = q("SELECT uid FROM books WHERE id=?", (bid,), one=True)
    if tell_online and b and b["uid"] and get_settings().get("online_token"):
        run("INSERT OR IGNORE INTO online_deleted VALUES (?)", (b["uid"],))
    for p in photos_of(bid):
        for f in (p["file"], p["crop"]):
            if f:
                (PHOTOS / f).unlink(missing_ok=True)
    run("DELETE FROM photos WHERE book_id=?", (bid,))
    run("DELETE FROM books WHERE id=?", (bid,))
    sync_folder(bid)
    compact_numbers()


@app.post("/book/<int:bid>")
def book_save(bid):
    q("SELECT 1 FROM books WHERE id=?", (bid,), one=True) or abort(404)
    action = request.form.get("action", "save")
    if action == "delete":
        delete_book(bid)
        return redirect(url_for("review_next", after=bid) if request.form.get("review") else url_for("catalog"))
    if action == "reprocess":
        run("UPDATE books SET status='queued', updated_at=? WHERE id=?", (now(), bid))
        return redirect(url_for("book_page", bid=bid))
    vals = {f: request.form.get(f, "") for f in EDITABLE + PERSONAL_FIELDS if f in request.form}
    save_book(bid, vals, finalise=action in ("finalise", "finalise_next"))
    if action in ("finalise_next", "skip"):
        return redirect(url_for("review_next", after=bid))
    return redirect(url_for("book_page", bid=bid, review=request.form.get("review") or None, saved=1))


@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    msg = None
    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "remove_key":
            set_setting("gemini_key", "")
            msg = "Gemini key removed. Using free OCR only."
        elif action == "remove_bot":
            for k in ("telegram_token", "telegram_bot", "telegram_chats", "telegram_offset", "telegram_code",
                      "telegram_backup_chat"):
                set_setting(k, "")
            msg = "Telegram bot removed."
        elif action.startswith("tg_unlink:"):
            chats = tg_chats()
            chats.pop(action.split(":", 1)[1], None)
            set_setting("telegram_chats", json.dumps(chats, ensure_ascii=False))
            msg = "Removed. That Telegram account can't use your bot any more."
        elif action == "online_connect":
            msg = online_connect(request.form.get("online_code", ""))
        elif action == "online_disconnect":
            online_disconnect()
            msg = "Disconnected from Boighor online. Everything on this PC is kept. (In the bot, /pc → Unlink stops it there too.)"
        elif action == "tg_restore":
            set_setting("tgb_status", "Restoring…")
            threading.Thread(target=tg_restore, daemon=True).start()
            msg = "Restoring from Telegram. This can take a while for many photos; you can keep using Boighor."
        elif action == "tgb_off":
            set_setting("telegram_backup_chat", "")
            msg = "Telegram backup turned off. What's already in the channel stays there."
        elif action == "restore":
            msg = restore_backup(request.form.get("backup_folder", "").strip().strip('"')
                                 or get_settings().get("backup_folder", ""))
        else:
            set_setting("review_mode", "all" if request.form.get("review_mode") == "all" else "problems")
            set_setting("gemini_model", request.form.get("gemini_model", "").strip() or "gemini-flash-latest")
            folder = request.form.get("photos_folder", "").strip().strip('"')
            if folder and Path(folder).is_absolute() and Path(folder) != photos_folder():
                set_setting("photos_folder", folder)
                threading.Thread(target=resync_all, daemon=True).start()
            msg_bot = None
            token = request.form.get("telegram_token", "").strip()
            if token:
                try:
                    me = tg("getMe", token=token)
                    if token != get_settings().get("telegram_token"):  # a different bot: start fresh
                        set_setting("telegram_chats", "{}")
                        set_setting("telegram_offset", "")
                    set_setting("telegram_token", token)
                    set_setting("telegram_bot", me["username"])
                    set_setting("telegram_code", secrets.token_hex(5))
                    msg_bot = f"Bot @{me['username']} connected. Scan the code below with your phone to link it."
                except TgError as e:
                    msg_bot = f"Bot token not saved: {e}"
            if "backup_folder" in request.form:
                bf = request.form["backup_folder"].strip().strip('"')
                if bf and not Path(bf).is_dir():
                    msg_bot = (msg_bot or "") + f" Backup folder not saved: {bf} doesn't exist."
                elif bf != (get_settings().get("backup_folder") or ""):
                    set_setting("backup_folder", bf)
                    set_setting("backup_sig", "")
                    if bf:
                        threading.Thread(target=backup_now, daemon=True).start()
            key = request.form.get("gemini_key", "").strip()
            if key:
                ok, why = pipeline.gemini_check_key(key)
                if ok:
                    set_setting("gemini_key", key)
                    msg = "Saved. Gemini key works."
                else:
                    msg = f"Key not saved: {why}"
            else:
                msg = "Saved."
            if msg_bot:
                msg = msg_bot if msg == "Saved." else f"{msg} {msg_bot}"
    s = get_settings()
    k = s.get("gemini_key") or ""
    masked = f"{k[:4]}…{k[-3:]}" if k else ""
    bf = s.get("backup_folder") or ""
    can_restore = bool(bf) and not q("SELECT 1 FROM books WHERE status<>'capturing'", one=True) and (
        (Path(bf) / BACKUP_NAME / "library.db").exists() or (Path(bf) / "library.db").exists())
    return render_template("settings.html", s=s, masked=masked, msg=msg, data_dir=DATA, folder=photos_folder(),
                           tg_link=tg_link(), tg_chats=tg_chats(), guesses=cloud_guesses(), can_restore=can_restore,
                           tgb=tgb_info(), online_books=q("SELECT COUNT(*) n FROM books WHERE uid IS NOT NULL AND "
                                                          "status IN ('review','final')", one=True)["n"])


def tgb_info():
    s = get_settings()
    total = sum(1 for p in PHOTOS.rglob("*") if p.is_file())
    done = q("SELECT COUNT(*) n FROM tg_backup", one=True)["n"]
    empty = not q("SELECT 1 FROM books WHERE status<>'capturing'", one=True)
    return {"chat": s.get("telegram_backup_chat"), "title": s.get("telegram_backup_title"),
            "status": s.get("tgb_status"), "last": (s.get("tgb_last") or "").replace("T", " ")[:16],
            "done": done, "total": total,
            "can_restore": bool(s.get("telegram_backup_chat")) and (empty or s.get("tgb_restoring") == "1")}


@app.post("/settings/online-sync")
def online_sync_now():
    online_sync()
    s = get_settings()
    return jsonify(ok=not s.get("online_error"), message=s.get("online_error") or f"Synced at {s.get('online_last', '')[11:16]}")


@app.get("/settings/tgb-status")
def tgb_status():
    return jsonify(tgb_info())


@app.post("/settings/backup-now")
def backup_now_route():
    why = backup_now(force=True)
    return jsonify(ok=not why, message=why or f"Backed up at {get_settings().get('backup_last', '')[11:16]}")


def resync_all():
    for r in q("SELECT id FROM books WHERE status<>'capturing'"):
        sync_folder(r["id"])


@app.post("/settings/open-folder")
def open_folder():
    if request.remote_addr != "127.0.0.1":  # only from the PC itself
        abort(403)
    photos_folder().mkdir(parents=True, exist_ok=True)
    os.startfile(photos_folder())
    return jsonify(ok=True)


@app.post("/settings/resync")
def resync():
    threading.Thread(target=resync_all, daemon=True).start()
    return jsonify(ok=True)


@app.post("/settings/test-key")
def test_key():
    k = get_settings().get("gemini_key")
    ok, why = pipeline.gemini_check_key(k) if k else (False, "No key saved")
    return jsonify(ok=ok, message=why)


EXPORT_COLS = ["id", "title", "title_en", "subtitle", "authors", "authors_en", "translator", "editor", "publisher",
               "edition", "first_published", "year", "printer", "pages", "language", "price", "isbn13", "isbn10", "categories",
               "cover_artist", "description", "shelf", "rating", "review", "date_read", "tags", "location",
               "lent_to", "copies", "notes", "status", "created_at"]


@app.get("/export.xlsx")
def export_xlsx():
    return send_file(io.BytesIO(excel_bytes()), download_name=f"boighor-{datetime.now():%Y-%m-%d}.xlsx",
                     as_attachment=True)


def excel_bytes() -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Books"
    ws.append(EXPORT_COLS)
    for r in q("SELECT * FROM books WHERE status NOT IN ('capturing') ORDER BY id"):
        row = [r[c] for c in EXPORT_COLS]
        row[EXPORT_COLS.index("status")] = STATUS_LABEL.get(r["status"], r["status"])
        ws.append(row)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for i, c in enumerate(EXPORT_COLS, 1):
        width = {"title": 34, "authors": 26, "description": 50, "publisher": 22}.get(c, 14)
        ws.column_dimensions[ws.cell(1, i).column_letter].width = width
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------- start ----------------
def running_version():
    """Version of a Boighor already serving on PORT, or None."""
    try:
        r = requests.get(f"http://127.0.0.1:{PORT}/api/version", timeout=2).json()
        return r.get("version") if r.get("app") == "boighor" else None
    except (requests.RequestException, ValueError):
        return None


def take_over_port():
    """An older (or different) Boighor is running: ask it to quit so this one can start."""
    requests.post(f"http://127.0.0.1:{PORT}/api/shutdown", timeout=2)
    for _ in range(20):
        time.sleep(0.5)
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", PORT)):
                return


def open_window(path="/"):
    """Boighor in its own window (Edge app mode: no tabs, no address bar); normal browser as a fallback."""
    url = f"http://127.0.0.1:{PORT}{path}"
    for edge in (Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe",
                 Path(os.environ.get("ProgramFiles", "")) / "Microsoft/Edge/Application/msedge.exe"):
        if edge.exists():
            import subprocess
            subprocess.Popen([str(edge), f"--app={url}", "--window-size=1280,860"],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return
    webbrowser.open(url)


def run_tray():
    """Taskbar tray icon: the app's only visible 'process' (no console window)."""
    import pystray
    from PIL import Image

    def quit_app(icon, _):
        icon.stop()
        os._exit(0)

    icon = pystray.Icon("Boighor", Image.open(HERE / "boighor.ico"), f"Boighor {VERSION}", menu=pystray.Menu(
        pystray.MenuItem("Open Boighor", lambda *_: open_window(), default=True),
        pystray.MenuItem("Add books from phone (QR code)", lambda *_: open_window("/#phone")),
        pystray.MenuItem("Open photos folder", lambda *_: os.startfile(photos_folder())),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(f"Quit Boighor {VERSION}", quit_app)))

    def ready(ic):
        ic.visible = True
        try:
            ic.notify("Boighor is running. Find it here, next to the clock.", "Boighor")
        except Exception:
            pass
    icon.run(setup=ready)


def main():
    global DATA, PHOTOS, DB, PORT, PHONE_PORT
    if "--data" in sys.argv:  # for testing with a separate library
        DATA = Path(sys.argv[sys.argv.index("--data") + 1])
        PHOTOS, DB = DATA / "photos", DATA / "library.db"
    if "--port" in sys.argv:  # test copy alongside the real one: --port 5100 (phone gets 5100+443)
        PORT = int(sys.argv[sys.argv.index("--port") + 1])
        PHONE_PORT = PORT + 443
    frozen = getattr(sys, "frozen", False)
    tray = frozen or "--tray" in sys.argv
    if tray and sys.stdout is None:  # windowed exe has no console: keep a log for troubleshooting
        DATA.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = open(DATA / "boighor.log", "a", encoding="utf-8", buffering=1)

    other = running_version()
    if other == VERSION and "--no-browser" not in sys.argv:  # already running: just show it
        open_window()
        return
    if other:
        take_over_port()  # older/other version: replace it (data is kept)

    init_db()
    compact_numbers()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=import_worker, daemon=True).start()
    threading.Thread(target=resync_all, daemon=True).start()  # make sure the Pictures folder is complete
    threading.Thread(target=tg_poller, daemon=True).start()
    threading.Thread(target=tg_ticker, daemon=True).start()
    threading.Thread(target=backup_loop, daemon=True).start()
    threading.Thread(target=online_sync, daemon=True).start()
    threading.Thread(target=online_loop, daemon=True).start()
    import logging
    from werkzeug.serving import make_server
    logging.getLogger("werkzeug").setLevel(logging.ERROR if tray else logging.INFO)
    # ponytail: Werkzeug's built-in server; fine for one household on Wi-Fi
    pc_srv = make_server("0.0.0.0", PORT, app, threaded=True)
    phone_srv = make_server("0.0.0.0", PHONE_PORT, app, threaded=True, ssl_context=ensure_cert())
    threading.Thread(target=phone_srv.serve_forever, daemon=True).start()
    print(f"{now()} Boighor {VERSION}  PC: http://127.0.0.1:{PORT}/  Phone: {phone_url()}  Data: {DATA}")
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, open_window).start()
    if tray:
        threading.Thread(target=pc_srv.serve_forever, daemon=True).start()
        run_tray()
    else:
        pc_srv.serve_forever()


if __name__ == "__main__":
    main()
