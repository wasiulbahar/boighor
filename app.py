"""Boighor: catalog your books from phone photos. Run: python app.py  (opens http://127.0.0.1:5000)

Data lives in %LOCALAPPDATA%\\Boighor (or $BOIGHOR_DATA), never next to the exe,
so replacing Boighor.exe with a newer version keeps the library intact.
"""
import io
import json
import os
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

VERSION = "0.7.0"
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
                 "attempts", "retry_at"]  # offline retries
# corners: detected/user book corners (JSON); crop: straightened file; crop_by: auto | user | off
PHOTO_FIELDS = ["corners", "crop", "crop_by", "kind_by"]  # kind_by: 'user' when chosen on the PC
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
        cur = get_settings().get("current_book")
        for new, old in enumerate(ids, 1):  # ascending, so the new number is always free
            if new == old:
                continue
            with con() as c:
                c.execute("UPDATE books SET id=? WHERE id=?", (new, old))
                c.execute("UPDATE photos SET book_id=? WHERE book_id=?", (new, old))
                c.execute("UPDATE books SET duplicate_of=? WHERE duplicate_of=?", (new, old))
            if cur == str(old):
                set_setting("current_book", str(new))
                cur = str(new)
            try:  # Pictures/Boighor/0005 - Title -> 0001 - Title
                root = photos_folder()
                for d in list(root.glob(f"{old:04d} - *")) if root.exists() else []:
                    d.rename(root / (f"{new:04d}" + d.name[4:]))
            except OSError:
                traceback.print_exc()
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
    run(f"UPDATE books SET {sets + ', ' if sets else ''}status=?, problems=?, updated_at=?, attempts=0, retry_at=NULL "
        "WHERE id=?", (*fields.values(), status, json.dumps(problems, ensure_ascii=False), now(), bid))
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


def sync_folder(bid):
    """Keep Pictures\\Boighor\\0001 - Title\\cover.jpg, details.jpg ... in step with the app. Best effort."""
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
    from PIL import Image
    p = q("SELECT * FROM photos WHERE id=?", (pid,), one=True) or abort(404)
    op = {"left": Image.Transpose.ROTATE_90, "right": Image.Transpose.ROTATE_270,
          "flip": Image.Transpose.FLIP_LEFT_RIGHT}.get((request.get_json(silent=True) or {}).get("op"))
    if op is None:
        abort(400, "op must be left, right or flip")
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
    return jsonify(ok=True)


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
    img = zxingcpp.write_barcode_to_image(zxingcpp.create_barcode(phone_url(), zxingcpp.BarcodeFormat.QRCode), scale=8)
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


@app.post("/book/<int:bid>")
def book_save(bid):
    b = q("SELECT * FROM books WHERE id=?", (bid,), one=True) or abort(404)
    action = request.form.get("action", "save")
    if action == "delete":
        for p in photos_of(bid):
            for f in (p["file"], p["crop"]):
                if f:
                    (PHOTOS / f).unlink(missing_ok=True)
        run("DELETE FROM photos WHERE book_id=?", (bid,))
        run("DELETE FROM books WHERE id=?", (bid,))
        sync_folder(bid)
        compact_numbers()
        return redirect(url_for("review_next", after=bid) if request.form.get("review") else url_for("catalog"))
    if action == "reprocess":
        run("UPDATE books SET status='queued', updated_at=? WHERE id=?", (now(), bid))
        return redirect(url_for("book_page", bid=bid))
    vals = {f: pipeline.nfc(request.form.get(f, "").strip()) for f in EDITABLE + PERSONAL_FIELDS if f in request.form}
    if "isbn13" in vals:
        vals["isbn13"] = pipeline.clean_isbn(vals["isbn13"]) or vals["isbn13"]
        if len(vals["isbn13"]) == 13 and pipeline.isbn_ok(vals["isbn13"]):
            vals["isbn10"] = pipeline.isbn10_of(vals["isbn13"])
    edited = set(json.loads(b["edited"] or "[]")) | {k for k, v in vals.items() if v != (b[k] or "")}
    vals["edited"] = json.dumps(sorted(edited))
    status = b["status"]
    if action in ("finalise", "finalise_next"):
        status = "final"
        vals["problems"] = "[]"
    sets = ", ".join(f"{k}=?" for k in vals)
    run(f"UPDATE books SET {sets}, status=?, updated_at=? WHERE id=?", (*vals.values(), status, now(), bid))
    sync_folder(bid)  # folder name follows the title
    if action in ("finalise_next", "skip"):
        return redirect(url_for("review_next", after=bid))
    return redirect(url_for("book_page", bid=bid, review=request.form.get("review") or None, saved=1))


@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    msg = None
    if request.method == "POST":
        if request.form.get("action") == "remove_key":
            set_setting("gemini_key", "")
            msg = "Gemini key removed. Using free OCR only."
        else:
            set_setting("review_mode", "all" if request.form.get("review_mode") == "all" else "problems")
            set_setting("gemini_model", request.form.get("gemini_model", "").strip() or "gemini-flash-latest")
            folder = request.form.get("photos_folder", "").strip().strip('"')
            if folder and Path(folder).is_absolute() and Path(folder) != photos_folder():
                set_setting("photos_folder", folder)
                threading.Thread(target=resync_all, daemon=True).start()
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
    s = get_settings()
    k = s.get("gemini_key") or ""
    masked = f"{k[:4]}…{k[-3:]}" if k else ""
    return render_template("settings.html", s=s, masked=masked, msg=msg, data_dir=DATA, folder=photos_folder())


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
    buf.seek(0)
    return send_file(buf, download_name=f"boighor-{datetime.now():%Y-%m-%d}.xlsx", as_attachment=True)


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
