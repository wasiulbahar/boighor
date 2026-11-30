# Boighor — Personal Library Catalog (Plan v2)

A small app that runs on a Windows PC. You open it on your phone over home Wi-Fi,
photograph a book (cover, details page, barcode — any combination), and it builds
a searchable catalog you can export to Excel.

Built mainly for **Bangla books**.

---

## 1. Requirements

**Must have (Phase 1–3)**
1. Add a book with 1–3 photos: **Cover**, **Details page** (copyright/প্রকাশনা page), **Barcode**. Any combination; at least one.
2. Read the details straight from the photos: title, author, translator, publisher, edition, first published (প্রথম প্রকাশ), price (মূল্য), ISBN, cover artist (প্রচ্ছদ).
3. Validate the ISBN with its check digit; the barcode photo wins if two ISBNs disagree.
4. Look up the ISBN online to fill any gaps (most Bangla books won't be found, which is fine).
5. Store an English (romanized) title and author alongside the Bangla ones, so "humayun" finds হুমায়ূন আহমেদ.
6. Continuous capture: shoot book after book with a "Next book" button while the PC processes in the background.
6b. Review and finalise on the PC; a setting chooses "review all books" or "only problem books".
7. Duplicate warning by ISBN, or by title + author when there's no ISBN.
8. Catalog page: cover grid and list, search (Bangla or English), filters (author, publisher, shelf, tag).
9. Personal fields: shelf (Read / Reading / To-read), rating, review, date read, tags, location, lent to, notes.
10. Excel export: data only, one row per book, Bangla text intact.

**Constraints**
- Works only on the same Wi-Fi as the PC (no internet hosting in Phase 1).
- Must be easy for a non-technical person to install and run.

**Not now:** cover images in Excel, Goodreads CSV export, accounts, cloud hosting, a phone app.

---

## 2. Key design decision: the photo is the main source

Online book databases (Open Library, Google Books) cover very few Bangla books.
So the pipeline is reversed: **read the book's own pages first, use the web only to fill gaps.**

Reading Bangla text from a photo:

| Option | Bangla accuracy | Cost | Setup |
|---|---|---|---|
| **Tesseract OCR (chosen to start)** | Fair; struggles with conjuncts and stylized cover fonts | Free, offline | Bundled with the app; review step catches mistakes |
| Claude vision (possible upgrade) | Very good; reads mixed Bangla/English, returns structured fields, romanizes names | Roughly $2–5 for 500 books (estimate) | An API key pasted once in Settings |

Decision: start with Tesseract. Phase 0 measures how well it does on real books.
If too much needs fixing by hand, Claude vision can be added later as an optional setting.

With Tesseract, the app pulls fields out of the OCR text by matching the labels printed on
Bangla details pages (প্রকাশক, প্রথম প্রকাশ, মূল্য, প্রচ্ছদ, ISBN). It doesn't romanize names
automatically, so `title_en` / `authors_en` are filled from web data when found, or typed in the review step.

Barcodes are read offline and free with `zxing-cpp`, so a barcode-only book costs nothing to scan.

---

## 3. The workflow: shoot continuously, process in the background, review at the end

### On the phone (capture)
```
┌───────────────────────────┐
│  Book 37                  │
│  [thumb] [thumb]  ✕ each  │  ← this book's photos (tap ✕ to delete a bad one)
│                           │
│     [ 📷 Take photo ]     │  ← take 1 or more: cover, details page, barcode, any order
│                           │
│     [ Next book ➜ ]       │  ← closes Book 37, starts Book 38
│                           │
│  ✓ 36 ওমেগা পয়েন্ট         │  ← live status of recent books
│  ⚠ 35 needs a clearer photo│     (retake while the book is still in hand)
└───────────────────────────┘
```
- One camera button. The app works out what each photo is: a barcode if one decodes,
  a details page if it has many lines/labels (প্রকাশক, মূল্য...), otherwise a cover. Fixable in review.
- Each photo uploads to the PC as soon as it's taken, so nothing is lost if the phone or Wi-Fi drops;
  failed uploads retry automatically.
- "Next book" never waits for processing. You just keep shooting.
- A book with zero photos can't be closed (prevents empty entries).
- Optional: tap a recent book to reopen it and add a photo.

### On the PC (background processing)
- Photos are saved to `photos/<book id>/` immediately.
- A background worker takes closed books one by one from a queue:
  barcode → OCR → ISBN check → web lookup → merge → duplicate check.
- Each book has a status: **Waiting → Processing → Ready** or **Needs review**.
- The PC page shows progress ("212 books: 180 ready, 19 need review, 13 in queue").
- If the PC restarts, unfinished books are picked up again (the queue is stored in the database).

### Review and finalise (on the PC)
Settings → **Review mode**:
- **Only problem books** (default): good books are finalised automatically.
- **All books**: every book waits for you to check it.

A book counts as a **problem** when any of these are true:
- no title found
- no ISBN, and the title came from OCR only (not confirmed by the web)
- barcode and details-page ISBNs disagree
- possible duplicate of a book already in the catalog
- a photo was too unclear to read

### Settings → Gemini API key (optional)
- Paste a key (free from Google AI Studio) and tap **Test key** to check that it works.
- **With a key:** free OCR + barcode still run first. Gemini is called only for covers, and for
  details pages where OCR found no title or ISBN. That keeps usage inside the free tier.
- **Without a key:** free OCR only. More books land in "Needs review", mostly cover-only books.
- The key is stored only on that PC, shown masked (`AIza…x7Q`), and never included in exports or
  sent anywhere except Google. Removing it switches back to free OCR.
- If Gemini fails (no internet, quota used up), the book falls back to free OCR and is marked for review.
  Nothing is lost.

Review screen: photos on the left, filled-in fields on the right, problems highlighted.
Buttons: **Finalise** · **Save & next** · **Skip** · **Delete**.
Finalised books can still be edited from the catalog at any time.

---

## 3b. How a book is processed

```
Phone: Add Book → [Cover] [Details] [Barcode] → Save
                         │
PC:  barcode photo ──► zxing-cpp ──► ISBN (most reliable)
     details/cover ──► Tesseract (ben+eng) ──► text ──► label matching:
                       title, authors, translator, publisher, edition,
                       first_published, price, isbn, cover_artist
                         │
     ISBN? ──► Open Library / Google Books ──► fill empty fields only
                         │
     your cover photo ──► used as the catalog cover
                         │
     duplicate check ──► Review queue ──► confirm ──► Catalog
```

Merge rules:
- Text from your own copy beats web data (it describes the exact edition you own).
- The barcode ISBN beats an OCR'd ISBN; a disagreement flags the book for review.
- All text is normalized to Unicode NFC so Bangla search and duplicate checks work reliably.

---

## 4. Stack

| Part | Choice |
|---|---|
| App | Python + Flask, plain HTML pages |
| Phone camera | `<input type="file" accept="image/*" capture>` (opens the phone camera, works over plain Wi-Fi) |
| Barcode | `zxing-cpp` |
| Photo reading | Tesseract OCR with Bangla + English data (bundled with the app); Gemini API for covers when a key is set |
| Web lookup | Open Library, Google Books (free, no key) |
| Storage | SQLite file + `photos/` folder |
| Excel | `openpyxl` |
| Packaging | One `Boighor.exe` (PyInstaller). Nothing else to install |

**Updates: just send a new Boighor.exe.**
- The library (database, photos, settings incl. Gemini key) lives in `%LOCALAPPDATA%\Boighor`, not next to the exe.
  Replacing or moving the exe never touches it.
- Your friend runs the new exe. If the old version is still running, the new one asks it to quit and takes over.
- New versions only *add* database columns (never rename or remove), so old libraries always open.
- Before upgrading, the app copies the database to `Boighor\backups\library-before-<version>-….db`.
- No installer needed (Phase 4 may add one only if Windows SmartScreen warnings become a problem).

**First run on your friend's PC:**
1. Double-click `Boighor.exe` and allow it through the Windows firewall (private network).
2. The PC screen shows a **QR code**; scan it with the phone to open the app.

---

## 5. Data model (`books` table)

id, isbn13, isbn10, isbn_source (barcode/details/manual),
title, title_en, subtitle, authors, authors_en, translator, publisher, edition,
first_published, year, pages, language, price, cover_artist, categories, description,
photo_cover, photo_details, photo_barcode,
status (needs_review/ok), shelf, rating, review, date_read, tags, location, lent_to,
copies, notes, added_at

---

## 6. Phases

**Phase 0: accuracy test (about 1 hour).**
Run the reading step on 10–15 real books (mostly Bangla, with a few English ones,
some with all three photos and some with a cover only). Report how many fields come out right.
This confirms the approach before anything else is built.

**Published (2026-11-28):** public repo github.com/wasiulbahar/boighor, release v0.6.0 with `Boighor-Setup.exe`
(fixed asset name so `releases/latest/download/Boighor-Setup.exe` always works). Tools card first on
wasiulbahar.com (content.json; images site/img/tools/boighor*). For each new release: upload the setup as
`Boighor-Setup.exe`.

**v0.7.0 (2026-11-28): details pages read properly; rotate / flip.**
- Tesseract reads imprint pages column by column (all labels, then all values). OCR now uses word positions
  (TSV via `-c tessedit_create_tsv=1`, no config file) and rebuilds the page row by row, so
  "প্রকাশক  পাঞ্জেরী পাবলিকেশন্স লি." is one line again.
- Labels: Bangla labels must end there (প্রকাশক ≠ প্রকাশকাল; ঃ counts as a colon); "দ্বিতীয় মুদ্রণ" = edition,
  bare "মুদ্রণ" = printer (new field); editor; "Cover Design by"; MRP. Label + column gap/colon preferred,
  so the copyright sentence "প্রকাশক এবং ..." isn't the publisher.
- Also read from the details page: Bangla title + author at the top, English title/author ("... / by ..."),
  "First Published in ...", the year. Tested on a real Panjeree imprint page: every field right.
- Book page: ⟲ ⟳ ⇋ per photo (saved for good, crop reset, book read again).
- Book numbers stay 1, 2, 3... after deletions (0.6.2): the rest move up, folders renamed.

**v0.6.1 (2026-11-28):** QR code failed (HTTP 500) when it was the first request after start: zxingcpp's
C++ runtime DLL (msvcp140-<hash>.dll in site-packages\zxing_cpp.libs) wasn't bundled; the exe only had numpy's
identical copy, findable after numpy loads. Fix: pipeline imports numpy first + build.ps1 bundles zxing_cpp.libs.
Phone shows the book's place in the library (not the id) and resyncs with the PC every 3 s; ?scan=1 is removed
after use so reloads (iPhone reloads after the camera) don't reopen the scanner.

**v0.6.0 (2026-11-28): import photos taken earlier + livelier phone.**
- Import (PC "Import" page: pick photos / a folder / drag & drop; phone "⇪ Import many photos"): originals are
  staged, quickly read (barcode, one small OCR pass, EXIF time) and grouped into books by `pipeline.group_photos`:
  several named folders = one book each; otherwise a long pause (90 s), a second cover, a different ISBN start a
  new book; same ISBN always stays together; optional "every book starts with its cover". User fixes: New book
  from here / Join with previous / photo type / remove. Duplicates skipped by SHA-1 (also after adding).
  File names with cover/details/barcode are used (the user's naming idea, optional). HEIC via pillow-heif.
- Phone: green header with live counts (books, today, being read), "Your shelf" of covers, save animation,
  milestone confetti (10, 25, 50, 100...).
- PC QR code follows network changes by itself (checks every 5 s), ↻ Refresh button, retries if it fails to load,
  says when the PC isn't on a network.

**v0.5.0 (2026-11-28): simpler phone.** Feedback: the in-browser live camera felt slow. Now the phone page leads with
📷 Take photo (phone's own camera app) and 🖼 From gallery (several photos at once); live ▥ Scan barcode is optional,
opened only on demand, scans just the middle strip, and uses the phone's built-in BarcodeDetector where available.
QR now opens a plain http link (no "not private" warning); only the live scanner switches to the https link.
"Can't reach the PC" banner; photos taken meanwhile are sent on reconnect. Refused files are skipped, not retried
forever. Add to Home Screen gives an app icon (manifest + icons). Native app judged not worth it (App Store, cost).

**v0.4.0 (2026-11-28): feels like PC software.** No console window (`--windowed`); tray icon next to the clock
(Open Boighor / Add books from phone / Open photos folder / Quit); Boighor opens in its own window (Edge app mode,
no tabs or address bar); double-clicking again just shows the window. Log: `%LOCALAPPDATA%\Boighor\boighor.log`.
Installer: `boighor.iss` (Inno Setup 6), built by build.ps1 → `release\Boighor-Setup-<version>.exe` (send this).
Per-user install (no admin) to `%LOCALAPPDATA%\Programs\Boighor`; Start menu (+ guide), optional desktop shortcut,
optional "start with Windows"; Apps & features entry. Setup/uninstall first stops a running Boighor.
Uninstall keeps the library. Fixed AppId = upgrades in place. Tested: install, upgrade over running app, uninstall.

**Boighor.exe (2026-11-28):** `build.ps1` runs both test suites, then PyInstaller (one file, ~174 MB) with
templates, Tesseract (exe + only the 26 DLLs it needs, in `tesseract\`) and ben/eng language data.
Output: `release\Boighor-<version>.exe` + `release\Boighor-Guide.html` (Bangla/English guide for your friend).
Tested as a fresh install (empty library, 5 books via the phone API, OCR, barcode, https, Excel, Pictures folder)
and as an update (second exe takes over the running one, data intact). Defender scan: clean.
To ship an update: bump VERSION in app.py, run build.ps1, send the new exe.

**v0.3.1 (2026-11-28):**
- Gemini "busy" explained: `gemini-flash-latest` (the newest, most popular model) is the first to refuse free-tier
  requests at peak times; `gemini-flash-lite-latest` answered fine at the same moment. Now the app tries the
  backup model immediately when the chosen one is busy.
- Each photo on the book page has a Cover / Details page / Barcode dropdown. The choice sticks (kind_by='user')
  and the book is re-read with it.

**v0.3.0 (2026-11-28):**
- Straightened covers/pages: auto only when two detection methods agree (edges + GrabCut); otherwise the
  book page's "✂ Crop / straighten" editor (drag 4 corners, pre-placed at the best guess). Original always kept.
- Every photo is also in `Pictures\Boighor\0001 - Title\cover.jpg, details.jpg, barcode.jpg, cover (straightened).jpg`
  as hard links (no extra disk space). Folder follows title changes; configurable in Settings.
- Gemini 503 "high demand" / 429: retried after 5 s and 15 s, then the book is re-queued (1, 2, 3… min) up to 5 times
  before falling back to OCR. Problems now show Google's actual reason.

**v0.2.0 (2026-11-28), after the first real phone test:**
- Live in-page camera: barcodes are detected automatically from the video (many frames, so hand shake
  doesn't matter) and saved without pressing anything; shutter for cover/details; "App" button = phone camera app.
- The phone page is served over https (port 5443, self-signed certificate kept in the data folder) because browsers only
  allow a live camera on secure pages. The first visit shows a one-time "not private" warning.
- No internet during processing → the book is retried later (up to 5 times), not marked "not found".
- Google Books without an API key often hits its shared daily limit; Open Library is the main source.
  ISBNdb has good data but is paid (possible optional key later). isbnsearch.org has no API.
- Router "AP isolation" blocks phone→PC on some Wi-Fi; workaround: phone hotspot. Tip shown on the PC page.

**Status (2026-11-27): Phases 1 and 2 built** as `app.py`, `pipeline.py`, `templates/`.
Run `python app.py` (PC page opens; the phone page link/QR is on it).
Checks: `python test_pipeline.py` (rules) and `python test_app.py` (full loop on the 15 web test books, upgrade safety).

**Phase 1: core pipeline + background worker.**
Database, photo-type detection, the processing queue and worker, problem detection.
Test: drop the Phase 0 test books in and check every one ends up Ready or Needs review correctly.

**Phase 2: Wi-Fi capture + review.**
Phone capture page (Take photo / Next book / live status), PC progress page, review screen,
Review mode and Gemini key settings, catalog grid, edit page, Excel export, QR code on the PC.
Test: shoot 20 books in a row on your phone without waiting.

**Phase 3: library features.**
Shelves, ratings, tags, search and filters in Bangla and English, location, lending, duplicate handling.

**Phase 4: packaging, your test, then hand-off.**
Excel export polish and `Boighor.exe`. You test it on your PC first: install from scratch,
add about 20 books from your phone, run the review queue and the Excel export. Fix what you find,
then send the exe plus a one-page Bangla/English guide to your friend.
His catalog starts empty (your test books aren't included).

From Phase 1 onward, every phase is tested on your PC first.

Each phase ends with a small test file (ISBN check digit, merge rules, Bangla normalization)
and a run on real photos.

---

## Phase 0 results (2026-11-27, free OCR, 15 test books)

Test set: 7 real Bangla covers + 1 real details page (Wikimedia Commons), and 6 synthetic
Bangla details pages / barcodes using real Bangladeshi ISBNs, made to look like phone photos
(tilt, blur, uneven light). Script: `phase0.py`; scoring: `webtest/score.py`.

| What | Result |
|---|---|
| ISBN (barcode or details page) | 14/15 right, 0 wrong. The one miss was an unreadably blurry photo |
| Barcode photos | 3/3 (after a lighting-flattening step) |
| Details-page fields (publisher, first published, cover artist, price) | 19/26 overall. Nearly perfect on clear photos, misses on the blurriest |
| Title/author from a stylized cover | 2/7. Tesseract can't read decorative Bangla cover fonts |

Fixes made during the test: OCR on grayscale + lighting-flattened copies; ISBN rules tightened
(a phone number had passed as an ISBN-10, and an OCR misread had produced a wrong ISBN).

**Conclusion:** free OCR is good enough for ISBNs and details pages. Covers need a vision model.
Proposed: keep Tesseract + barcode as the free default, and send only the **cover** (or a details page
that failed) to the **Gemini API** (free tier via Google AI Studio) as an optional setting.

---

## 7. Open questions

1. ~~API key~~: decided, free OCR first.
2. Is your friend's PC Windows 10/11? (You test first on yours, so this only matters at hand-off.)
3. Sample photos for Phase 0: 10–15 books, mostly Bangla.

**v0.8.0 (2026-11-28): Telegram bot; cloud backup folder.**
- Telegram (bring your own bot from @BotFather, token in Settings): the PC long-polls `getUpdates`, so no
  server and no shared Wi-Fi. Linking via QR / `t.me/<bot>?start=<code>` (one-time code; only linked chats are
  served). Album = one book (closed 5 s after its last photo); loose photos collect until ✅ Next book / `/next`
  (or 10 idle minutes). Caption cover/details/barcode sets the type. Result (cover + fields + problems) sent
  back once per book. Text = search; `/last`, `/stats`, `/excel`. No internet while downloading: the update
  isn't acknowledged, so it's retried. Telegram keeps unread updates ~24 h. Token never logged or shown.
  books: `tg_chat`, `tg_group`, `tg_notified`.
- Cloud backup: Settings → a folder Drive/OneDrive/Dropbox syncs. Every 2 min (if changed) mirrors
  `Boighor backup/` = library.db (SQLite backup API, atomic replace), photos/, `Boighor catalog.xlsx`.
  Restore only into an empty library (new PC); keeps this PC's folder settings.
- Telegram backup: user makes a private channel and adds the bot as admin (`my_chat_member` update; only
  accepted from a linked user). Every file under photos/ posted as a document (full quality; `tg_backup`
  table keeps path -> file_id), ~20 posts/min. After changes the library is posted and pinned (secrets and
  PC-specific settings stripped). A pointer message "[channel id]" is pinned in the user's chat with the bot;
  on a new PC, linking reads it, and Restore downloads the pinned library, then every photo by file_id
  (resumable). Bot API limits: 50 MB upload, 20 MB download per file.
- Next ideas: always-on auto-straighten (Gemini corners when detectors disagree); Google sign-in + live Sheet;
  official shared bot via a Cloudflare Worker relay.

## Online edition (online/): one Telegram bot for everyone, no PC
- Cloudflare Workers free plan. Telegram webhook -> Worker (checks the webhook secret) -> one Durable Object
  per Telegram user (`idFromName(chat id)`), each with its own SQLite: books (fields as JSON + status, uid,
  problems, edited), photos (Telegram file_id only; photos stay in Telegram), kv (encrypted Gemini key,
  pending edit, daily counter). Private chats only.
- Reading: Gemini with the user's own key (AES-GCM encrypted with the KEY_SECRET Worker secret; the
  message holding the key is deleted). One call per book with all photos (inline base64 via node Buffer, so
  little CPU); flash-latest then flash-lite on 429/5xx; busy -> retry in 1, 2, ... min (alarm), up to 6.
  Then Open Library + Google Books by ISBN fill gaps. No OCR, no cropping (Gemini reads turned photos).
- Durable Object alarm: closes albums 5 s after the last photo, idle loose-photo books after 10 min, reads up to
  3 waiting books per run. Same cards/buttons/menu as the PC bot (minus Turn cover); /key, /privacy,
  /deleteme (wipes the object). 300 photos per user per day. Book numbers renumber after deletes; buttons
  use a per-book uid.
- Excel: hand-made .xlsx (stored zip + inline strings), opens in openpyxl/Excel.
- Tests: `node --test test/` (helpers) and `node test/e2e.mjs` (real Worker in local workerd vs a fake
  Telegram/Gemini/Open Library).
- Deploy: `npx wrangler login`, `npx wrangler secret put BOT_TOKEN|WEBHOOK_SECRET|KEY_SECRET`,
  `npx wrangler deploy`, then open `https://<worker>/setup?secret=<WEBHOOK_SECRET>` once (sets the webhook
  and the "/" menu). KEY_SECRET must never change (it decrypts stored keys).

## PC <-> Boighor online sync (0.9.0)
- Bot `/pc` -> one-time code `<chat>-<8 hex>` (10 min). PC Settings -> Boighor online -> Connect: POST /api/pair ->
  token `<chat>.<secret>` (only a SHA-256 of the secret is stored online). Bot "Unlink all PCs" revokes.
- Online change tracking: SQLite triggers give every book change the next `rev`; deletions go to `tomb`.
  `epoch` (new after /deleteme) tells the PC the library was reset.
- API (Bearer token): GET /api/changes?since=rev (review/final books with data + photo ids, deleted uids, cursor,
  more), GET /api/photo/<id> (bytes via Telegram), POST /api/push {books: [{uid, status, data, edited, problems}
  | {uid, deleted}]}.
- PC: books.uid (shared with the personal bot's cards), books.dirty (changed here), photos.remote_id,
  online_deleted table. Every 60 s and on "Sync now": push dirty books + deletions, then pull. Pulled books never
  become dirty; a book dirty here is skipped on pull (this PC wins). Photos are downloaded once, auto-cropped,
  and linked into Pictures\Boighor. On connect all local books go up (details only; photos stay on the PC).
  401 or a new epoch -> disconnect, keep everything on the PC.
