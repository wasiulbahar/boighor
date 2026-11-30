// Boighor online: one Telegram bot for everyone.
// Telegram -> webhook (this Worker) -> the user's own Library (a Durable Object with its own SQLite).
// Heavy work stays outside our CPU budget: Gemini (the user's own key) reads photos, Telegram stores them.
import { DurableObject } from "cloudflare:workers";
import { Buffer } from "node:buffer";
import * as L from "./lib.js";

const ALBUM_WAIT = 5_000;      // an album is read 5 s after its last photo
const IDLE_CLOSE = 600_000;    // loose photos: the book closes by itself after 10 quiet minutes
const DAILY_PHOTOS = 300;      // per user per day (protects the shared free plan)
const MODELS = ["gemini-flash-latest", "gemini-flash-lite-latest"];
const KEY_RE = /^[A-Za-z0-9_\-.:]{30,200}$/;  // one long code with no spaces (Google has more than one key format)

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.method === "POST" && url.pathname === "/tg") {
      if (req.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) {
        return new Response("forbidden", { status: 403 });
      }
      const u = await req.json();
      const chat = u.message?.chat || u.callback_query?.message?.chat;
      if (chat?.type === "private") {  // groups/channels are ignored: a library is personal
        await env.LIB.get(env.LIB.idFromName(String(chat.id))).handle(u, chat.id);
      }
      return new Response("ok");
    }
    if (req.method === "POST" && url.pathname === "/api/pair") {  // Boighor on the PC, with the code from /pc
      const { code } = await req.json().catch(() => ({}));
      const chat = String(code || "").trim().split("-")[0];
      if (!/^\d{3,20}$/.test(chat)) return Response.json({ error: "That doesn't look like a code from the bot's /pc." }, { status: 400 });
      const r = await env.LIB.get(env.LIB.idFromName(chat)).pair(String(code).trim());
      return Response.json(r, { status: r.error ? 400 : 200 });
    }
    if (url.pathname.startsWith("/api/")) {  // the PC's sync calls: "Authorization: Bearer <chat>.<secret>"
      const token = (req.headers.get("authorization") || "").replace(/^Bearer /, "");
      const chat = token.split(".")[0];
      if (!/^\d{3,20}$/.test(chat)) return Response.json({ error: "Not connected" }, { status: 401 });
      const body = req.method === "POST" ? await req.json().catch(() => ({})) : null;
      return env.LIB.get(env.LIB.idFromName(chat)).api(token, url.pathname, Object.fromEntries(url.searchParams), body);
    }
    if (url.pathname === "/setup" && env.WEBHOOK_SECRET && url.searchParams.get("secret") === env.WEBHOOK_SECRET) {
      const call = (m, p) => fetch(`${env.TG_API}/bot${env.BOT_TOKEN}/${m}`, {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(p) }).then(r => r.json());
      return Response.json({
        webhook: await call("setWebhook", { url: `${url.origin}/tg`, secret_token: env.WEBHOOK_SECRET,
          allowed_updates: ["message", "callback_query"], max_connections: 40 }),
        commands: await call("setMyCommands", { commands: L.COMMANDS.map(([command, description]) => ({ command, description })) }),
        me: await call("getMe", {}),
      });
    }
    return new Response("Boighor bot is running. Open it in Telegram.", { headers: { "content-type": "text/plain" } });
  },
};

export class Library extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.env = env;
    this.sql = ctx.storage.sql;
    this.init();
  }

  init() {
    this.sql.exec(`CREATE TABLE IF NOT EXISTS books (id INTEGER PRIMARY KEY, uid TEXT, status TEXT, data TEXT,
      problems TEXT, edited TEXT, created_at TEXT, updated_at INTEGER, attempts INTEGER DEFAULT 0, retry_at INTEGER,
      grp TEXT, notify INTEGER DEFAULT 1)`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS photos (id INTEGER PRIMARY KEY, book_id INTEGER, file_id TEXT,
      ftype TEXT, card_id TEXT, kind TEXT, created_at INTEGER)`);
    this.sql.exec("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)");
    // change tracking for the PC sync: every book change gets the next number (rev); deletions leave a tombstone
    const cols = this.all("PRAGMA table_info(books)").map(r => r.name);
    if (!cols.includes("rev")) this.sql.exec("ALTER TABLE books ADD COLUMN rev INTEGER DEFAULT 0");
    if (!cols.includes("mtime")) this.sql.exec("ALTER TABLE books ADD COLUMN mtime INTEGER DEFAULT 0");
    this.sql.exec("CREATE TABLE IF NOT EXISTS seq (n INTEGER)");
    if (!this.one("SELECT n FROM seq")) this.sql.exec("INSERT INTO seq VALUES (0)");
    this.sql.exec("CREATE TABLE IF NOT EXISTS tomb (uid TEXT PRIMARY KEY, rev INTEGER)");
    const bump = "UPDATE seq SET n=n+1;";
    const now = "CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER)";
    this.sql.exec(`CREATE TRIGGER IF NOT EXISTS b_ins AFTER INSERT ON books BEGIN ${bump}
      UPDATE books SET rev=(SELECT n FROM seq), mtime=${now} WHERE rowid=NEW.rowid; END`);
    this.sql.exec(`CREATE TRIGGER IF NOT EXISTS b_upd AFTER UPDATE OF data, status, problems, edited ON books BEGIN ${bump}
      UPDATE books SET rev=(SELECT n FROM seq), mtime=${now} WHERE rowid=NEW.rowid; END`);
    this.sql.exec(`CREATE TRIGGER IF NOT EXISTS b_del AFTER DELETE ON books BEGIN ${bump}
      INSERT OR REPLACE INTO tomb VALUES (OLD.uid, (SELECT n FROM seq)); END`);
    this.sql.exec(`CREATE TRIGGER IF NOT EXISTS p_ins AFTER INSERT ON photos BEGIN ${bump}
      UPDATE books SET rev=(SELECT n FROM seq) WHERE id=NEW.book_id; END`);
    if (!this.get("epoch")) this.set("epoch", crypto.randomUUID());  // a new value after /deleteme
  }

  // ---------- PC sync (Boighor on the PC keeps a full copy: books + photos) ----------
  async pair(code) {
    const p = JSON.parse(this.get("pair") || "null");
    if (!p || p.code !== code || Date.now() > p.exp) return { error: "That code isn't valid any more. Send /pc to the bot for a new one." };
    this.set("pair", null);
    const secret = L.hex(24);
    const tokens = JSON.parse(this.get("pc_tokens") || "[]");
    tokens.push(await L.sha256(secret));
    this.set("pc_tokens", JSON.stringify(tokens));
    this.chat = Number(this.get("chat"));
    await this.send("💻 Your PC is connected. Books you add here now also go to Boighor on your PC, with their photos.");
    return { token: `${this.get("chat")}.${secret}`, epoch: this.get("epoch") };
  }

  async api(token, path, query, body) {
    const tokens = JSON.parse(this.get("pc_tokens") || "[]");
    if (!tokens.includes(await L.sha256(String(token).split(".")[1] || ""))) {
      return Response.json({ error: "This PC isn't connected (it was unlinked, or the online library was deleted)." }, { status: 401 });
    }
    this.chat = Number(this.get("chat"));
    if (path === "/api/changes") return Response.json(this.changes(Number(query.since || 0)));
    const pm = path.match(/^\/api\/photo\/(\d+)$/);
    if (pm) {
      const p = this.one("SELECT file_id FROM photos WHERE id=?", Number(pm[1]));
      if (!p) return new Response("no such photo", { status: 404 });
      const f = await this.tg("getFile", { file_id: p.file_id });
      const r = await fetch(`${this.env.TG_API}/file/bot${this.env.BOT_TOKEN}/${f.file_path}`);
      return new Response(r.body, { status: r.status, headers: { "content-type": "image/jpeg" } });
    }
    if (path === "/api/push") {
      await this.push(body?.books || []);
      await this.schedule();
      return Response.json({ ok: true, seq: this.one("SELECT n FROM seq").n });
    }
    return new Response("not found", { status: 404 });
  }

  changes(since) {
    const seq = this.one("SELECT n FROM seq").n;
    const rows = this.all("SELECT id, rev FROM books WHERE rev>? AND status IN ('review','final') ORDER BY rev LIMIT 100", since);
    const more = rows.length === 100;
    const cursor = more ? rows[rows.length - 1].rev : seq;
    return {
      epoch: this.get("epoch"), cursor, more,
      books: rows.map(r => {
        const b = this.book(r.id);
        const row = this.one("SELECT mtime FROM books WHERE id=?", r.id);
        return { uid: b.uid, num: b.id, status: b.status, problems: b.problems, edited: b.edited, created_at: b.created_at,
          mtime: row.mtime, data: Object.fromEntries([...L.BOOK_FIELDS, ...L.PERSONAL_FIELDS].filter(k => b[k]).map(k => [k, b[k]])),
          photos: this.photos(r.id).map(p => ({ pid: p.id, kind: p.kind || "" })) };
      }),
      deleted: this.all("SELECT uid FROM tomb WHERE rev>? AND rev<=?", since, cursor).map(r => r.uid),
    };
  }

  /** Changes made on the PC. The PC's version wins: it only sends what the user changed there. */
  async push(items) {
    for (const it of items.slice(0, 500)) {
      if (!it.uid || typeof it.uid !== "string") continue;
      const id = this.byUid(it.uid);
      if (it.deleted) {
        if (id) { this.sql.exec("DELETE FROM photos WHERE book_id=?", id); this.sql.exec("DELETE FROM books WHERE id=?", id); this.renumber(); }
        continue;
      }
      const fields = Object.fromEntries(Object.entries(it.data || {})
        .filter(([k]) => L.BOOK_FIELDS.includes(k) || L.PERSONAL_FIELDS.includes(k)).map(([k, v]) => [k, String(v ?? "").slice(0, 4000)]));
      const status = ["review", "final"].includes(it.status) ? it.status : "final";
      const problems = JSON.stringify(Array.isArray(it.problems) ? it.problems.slice(0, 10).map(String) : []);
      if (id) {
        const r = this.one("SELECT data, edited, status FROM books WHERE id=?", id);
        const data = { ...JSON.parse(r.data || "{}"), ...fields };
        const edited = [...new Set([...JSON.parse(r.edited || "[]"), ...(it.edited || [])])];
        const busy = ["queued", "processing", "capturing"].includes(r.status);
        this.sql.exec("UPDATE books SET data=?, edited=?, status=?, problems=? WHERE id=?", JSON.stringify(data),
          JSON.stringify(edited), busy ? r.status : status, busy ? "[]" : problems, id);
      } else {
        this.sql.exec("INSERT INTO books (uid, status, data, problems, edited, created_at, updated_at, notify) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
          it.uid, status, JSON.stringify(fields), problems, JSON.stringify(it.edited || []),
          String(it.created_at || new Date().toISOString()).slice(0, 19), Date.now());
      }
    }
  }

  // ---------- small helpers ----------
  all(q, ...a) { return this.sql.exec(q, ...a).toArray(); }
  one(q, ...a) { return this.all(q, ...a)[0]; }
  get(k) { return this.one("SELECT v FROM kv WHERE k=?", k)?.v ?? null; }
  set(k, v) {
    if (v === null || v === undefined) this.sql.exec("DELETE FROM kv WHERE k=?", k);
    else this.sql.exec("INSERT OR REPLACE INTO kv VALUES (?, ?)", k, String(v));
  }
  book(id) {
    const r = this.one("SELECT * FROM books WHERE id=?", id);
    return r && { ...JSON.parse(r.data || "{}"), id: r.id, uid: r.uid, status: r.status, created_at: r.created_at,
      problems: JSON.parse(r.problems || "[]"), edited: JSON.parse(r.edited || "[]") };
  }
  byUid(uid) { return this.one("SELECT id FROM books WHERE uid=?", uid)?.id; }
  photos(id) { return this.all("SELECT * FROM photos WHERE book_id=? ORDER BY id", id); }

  async tg(method, params = {}, form = null) {
    const url = `${this.env.TG_API}/bot${this.env.BOT_TOKEN}/${method}`;
    const r = await fetch(url, form ? { method: "POST", body: form }
      : { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(params) });
    const j = await r.json().catch(() => ({}));
    if (!j.ok) throw new Error(`Telegram ${method}: ${j.description || r.status}`);
    return j.result;
  }
  async send(text, extra = {}) {
    try { return await this.tg("sendMessage", { chat_id: this.chat, text: text.slice(0, 4000), ...extra }); }
    catch (e) { console.log(String(e)); }
  }

  // ---------- incoming ----------
  async handle(u, chat) {
    this.chat = chat;
    this.set("chat", chat);
    const last = Number(this.get("last_update") || 0);
    if (u.update_id && u.update_id <= last) return;  // Telegram retried an update we already handled
    this.set("last_update", u.update_id || last);
    try {
      if (u.callback_query) await this.onButton(u.callback_query);
      else if (u.message) await this.onMessage(u.message);
    } catch (e) {
      console.log("handle failed", String(e), e.stack);
      await this.send("Sorry, something went wrong. Please try again.");
    }
    await this.schedule();
  }

  async onMessage(m) {
    let text = (m.text || "").trim();
    const doc = m.document || {};
    const isImage = m.photo || (doc.mime_type || "").startsWith("image/");
    if (isImage) return this.onPhoto(m);
    if (m.document) return this.send("That file isn't a photo. Send a picture of the book.");
    // while no key is saved (or after /key), a long code is a key; Google says whether it works
    if (KEY_RE.test(text) && (!this.get("gkey") || this.get("await_key") || text.startsWith("AIza"))) {
      return this.saveKey(text, m.message_id);
    }
    text = L.MENU_WORDS[text] || text;
    const pending = JSON.parse(this.get("pending") || "null");
    if (pending && text && !text.startsWith("/")) return this.applyEdit(pending, text);
    let [cmd, ...rest] = text.split(" ");
    cmd = cmd.split("@")[0].toLowerCase();
    const arg = rest.join(" ").trim();
    if (cmd.startsWith("/") && pending) this.set("pending", null);
    const hasKey = !!this.get("gkey");
    const bm = cmd.match(/^\/b(\d+)$/);
    if (bm) return this.sendCard(Number(bm[1]));
    switch (cmd) {
      case "/start":
        return this.send(hasKey ? L.HELP : "👋 Welcome to Boighor! It turns photos of your books into a catalog.\n\n"
          + L.KEY_HELP, { reply_markup: L.MENU });
      case "/help": case "":
        return this.send(L.HELP, { reply_markup: L.MENU });
      case "/key":
        this.set("await_key", "1");
        return this.send((hasKey ? "✅ You have a Gemini key saved. To change it, paste a new one.\n\n" : "") + L.KEY_HELP);
      case "/cancel": return this.send("OK, nothing changed.", { reply_markup: L.MENU });
      case "/pc": {
        const code = `${this.chat}-${L.hex(4)}`;
        this.set("pair", JSON.stringify({ code, exp: Date.now() + 600_000 }));
        const linked = JSON.parse(this.get("pc_tokens") || "[]").length;
        return this.send("💻 Connect Boighor on your PC\n\nOn the PC: Boighor → Settings → Boighor online → paste this code "
          + `(it works once, for 10 minutes):\n\n${code}\n\nThen every book you add here also lands on your PC with its photos, `
          + "and changes go both ways." + (linked ? `\n\n✅ ${linked} PC${linked > 1 ? "s" : ""} connected now.` : ""),
        linked ? { reply_markup: { inline_keyboard: [[{ text: "Unlink all PCs", callback_data: "pcoff" }]] } } : {});
      }
      case "/next": return this.nextBook();
      case "/privacy":
        return this.send("🔒 What Boighor stores for you: your books' details (title, author, …), the Telegram IDs of "
          + "your photos (the photos themselves stay in Telegram), and your Gemini key, encrypted. Your photos are sent "
          + "to Google Gemini with your own key to be read. Nobody else can see your catalog.\n\n"
          + `/deleteme deletes all of it. More: ${this.env.PRIVACY_URL}`);
      case "/deleteme":
        return this.send("Delete your whole catalog and your Gemini key from Boighor? This can't be undone.",
          { reply_markup: { inline_keyboard: [[{ text: "🗑 Yes, delete everything", callback_data: "wipe" },
            { text: "Cancel", callback_data: "nowipe" }]] } });
      case "/check": {
        const rows = this.all("SELECT id FROM books WHERE status='review' ORDER BY id");
        if (rows.length) return this.sendCard(rows[0].id, `⚠️ ${rows.length} book${rows.length > 1 ? "s" : ""} to check. Here's the first:`);
        const n = this.one("SELECT COUNT(*) n FROM books WHERE status='final'").n;
        return this.send(`🎉 Nothing to check. All ${n} books are done.`);
      }
      case "/last": {
        const rows = this.all("SELECT id FROM books WHERE status<>'capturing' ORDER BY id DESC LIMIT 10").map(r => this.book(r.id));
        return this.send(rows.length ? "📚 Latest books (tap a number to open):\n\n" + rows.map(L.bookLine).join("\n")
          : "No books yet. Send some photos to add the first one!");
      }
      case "/stats": return this.stats();
      case "/excel": return this.sendExcel();
      case "/find": break;
      default:
        if (cmd.startsWith("/")) return this.send(L.HELP, { reply_markup: L.MENU });
    }
    const words = (cmd === "/find" ? arg : text).trim();
    if (!words) return this.send("🔍 Type a title, author, publisher or ISBN.");
    const like = `%${words.normalize("NFC")}%`;
    const rows = this.all("SELECT id FROM books WHERE status IN ('review','final') AND data LIKE ? ORDER BY id LIMIT 20", like)
      .map(r => this.book(r.id));
    if (rows.length === 1) return this.sendCard(rows[0].id);
    return this.send(rows.length ? `🔍 ${rows.length} found for “${words}” (tap a number to open):\n\n` + rows.map(L.bookLine).join("\n")
      : `Nothing found for “${words}”.`);
  }

  async saveKey(key, messageId) {
    try { await this.tg("deleteMessage", { chat_id: this.chat, message_id: messageId }); } catch { /* best effort */ }
    const r = await fetch(`${this.env.GEMINI_API}/models`, { headers: { "x-goog-api-key": key } });
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      return this.send(`❌ That key didn't work: ${(j.error?.message || `HTTP ${r.status}`).slice(0, 150)}\n\nCopy it again from aistudio.google.com/apikey and paste it here.`);
    }
    this.set("gkey", await L.encrypt(key, this.env.KEY_SECRET));
    this.set("await_key", null);
    const waiting = this.one("SELECT COUNT(*) n FROM books WHERE status='queued'").n;
    return this.send("✅ Key saved (and your message with it deleted).\n\n" + (waiting
      ? `Reading your ${waiting} waiting book${waiting > 1 ? "s" : ""} now.` : "Now send photos of a book: cover, details page, barcode."),
    { reply_markup: L.MENU });
  }
  async geminiKey() {
    const k = this.get("gkey");
    return k ? L.decrypt(k, this.env.KEY_SECRET) : null;
  }

  // ---------- photos -> books ----------
  async onPhoto(m) {
    const today = new Date().toISOString().slice(0, 10);
    const count = this.get("day") === today ? Number(this.get("day_n") || 0) : 0;
    if (count >= DAILY_PHOTOS) return this.send(`That's ${DAILY_PHOTOS} photos today, the daily limit. Please continue tomorrow.`);
    this.set("day", today);
    this.set("day_n", count + 1);
    const file = m.photo ? m.photo[m.photo.length - 1] : m.document;
    if (file.file_size > 19_000_000) return this.send("That photo is too big (over 19 MB). Send a smaller one.");
    const group = m.media_group_id || null;
    let id;
    if (group) {
      id = this.one("SELECT id FROM books WHERE grp=?", group)?.id;
      if (!id) { await this.nextBook(true); id = this.newBook(group); }
    } else {
      id = this.openBook() || this.newBook(null);
    }
    const words = (m.caption || "").trim().toLowerCase().split(/\s+/);
    const kind = { cover: "cover", front: "cover", "প্রচ্ছদ": "cover", details: "details", detail: "details",
      "তথ্য": "details", barcode: "barcode", isbn: "barcode", "বারকোড": "barcode" }[words[0]] || null;
    this.sql.exec("INSERT INTO photos (book_id, file_id, ftype, kind, created_at) VALUES (?, ?, ?, ?, ?)",
      id, file.file_id, m.photo ? "photo" : "document", kind, Date.now());
    this.sql.exec("UPDATE books SET updated_at=? WHERE id=?", Date.now(), id);
    if (!group) {
      const n = this.photos(id).length;
      await this.send(`📷 Photo ${n} for book #${id}. Send more, or tap ✅ Next book when this book is done.`,
        { reply_markup: L.NEXT_BUTTON });
    }
  }
  openBook() { return this.one("SELECT id FROM books WHERE status='capturing' AND grp IS NULL ORDER BY id LIMIT 1")?.id; }
  newBook(group) {
    this.sql.exec("INSERT INTO books (uid, status, data, problems, edited, created_at, updated_at, grp) VALUES (?, 'capturing', '{}', '[]', '[]', ?, ?, ?)",
      crypto.randomUUID().slice(0, 8), new Date().toISOString().slice(0, 19), Date.now(), group);
    return this.one("SELECT last_insert_rowid() id").id;
  }
  async nextBook(quiet = false) {
    const id = this.openBook();
    if (id && this.photos(id).length) return this.closeBook(id);
    if (!quiet) await this.send("No photos yet. Send the cover, details page or barcode of a book.");
  }
  async closeBook(id) {
    const n = this.photos(id).length;
    this.sql.exec("UPDATE books SET status='queued', notify=1, attempts=0, retry_at=NULL, updated_at=? WHERE id=?", Date.now(), id);
    await this.send(`📚 Book #${id}: ${n} photo${n > 1 ? "s" : ""}. ` + (this.get("gkey")
      ? "Reading it now; I'll send you what I find." : "I'll read it as soon as you send your Gemini key (see /key)."));
  }

  // ---------- timer: close albums / idle books, read waiting books ----------
  async schedule() {
    const now = Date.now();
    let next = Infinity;
    for (const b of this.all("SELECT id, grp, updated_at FROM books WHERE status='capturing'")) {
      if (this.photos(b.id).length) next = Math.min(next, b.updated_at + (b.grp ? ALBUM_WAIT : IDLE_CLOSE));
    }
    if (this.get("gkey")) {
      const q = this.one("SELECT MIN(IFNULL(retry_at, 0)) t FROM books WHERE status='queued'");
      if (q && q.t !== null) next = Math.min(next, q.t);
    }
    if (next === Infinity) return this.ctx.storage.deleteAlarm();
    const cur = await this.ctx.storage.getAlarm();
    const at = Math.max(next, now + 300);
    if (!cur || cur > at || cur < now) await this.ctx.storage.setAlarm(at);
  }

  async alarm() {
    this.chat = Number(this.get("chat"));
    const now = Date.now();
    for (const b of this.all("SELECT id, grp, updated_at FROM books WHERE status='capturing'")) {
      if (this.photos(b.id).length && now - b.updated_at >= (b.grp ? ALBUM_WAIT : IDLE_CLOSE)) await this.closeBook(b.id);
    }
    for (let i = 0; i < 3 && this.get("gkey"); i++) {  // a few books per run; the next alarm continues
      const r = this.one("SELECT id FROM books WHERE status='queued' AND IFNULL(retry_at, 0) <= ? ORDER BY id LIMIT 1", Date.now());
      if (!r) break;
      await this.readBook(r.id);
    }
    await this.schedule();
  }

  async readBook(id) {
    this.sql.exec("UPDATE books SET status='processing' WHERE id=?", id);
    const old = this.book(id);
    const fail = async (problem, retry) => {
      const attempts = (this.one("SELECT attempts FROM books WHERE id=?", id).attempts || 0) + 1;
      if (retry && attempts < 6) {
        this.sql.exec("UPDATE books SET status='queued', attempts=?, retry_at=? WHERE id=?", attempts, Date.now() + 60_000 * attempts, id);
        return;
      }
      this.sql.exec("UPDATE books SET status='review', problems=?, attempts=0, retry_at=NULL WHERE id=?", JSON.stringify([problem]), id);
      await this.notify(id);
    };
    let gem;
    try {
      const key = await this.geminiKey();
      const parts = [{ text: L.GEMINI_PROMPT }];
      const photos = this.photos(id).slice(0, 6);
      for (const p of photos) {
        const f = await this.tg("getFile", { file_id: p.file_id });
        const r = await fetch(`${this.env.TG_API}/file/bot${this.env.BOT_TOKEN}/${f.file_path}`);
        if (!r.ok) throw new Error(`photo download ${r.status}`);
        const mime = /\.png$/i.test(f.file_path) ? "image/png" : /\.webp$/i.test(f.file_path) ? "image/webp" : "image/jpeg";
        parts.push({ inline_data: { mime_type: mime, data: Buffer.from(await r.arrayBuffer()).toString("base64") } });
      }
      const body = JSON.stringify({ contents: [{ parts }], generationConfig: { responseMimeType: "application/json", temperature: 0 } });
      let res, busy = true;
      for (const model of MODELS) {
        res = await fetch(`${this.env.GEMINI_API}/models/${model}:generateContent`, {
          method: "POST", headers: { "content-type": "application/json", "x-goog-api-key": key }, body });
        if (![429, 500, 502, 503, 504].includes(res.status)) { busy = false; break; }
      }
      if (busy) return fail("Gemini was too busy. Tap 🔄 Read again later.", true);
      if (!res.ok) {
        const j = await res.json().catch(() => ({}));
        return fail(`Gemini didn't accept your key (${(j.error?.message || res.status).toString().slice(0, 80)}). Send a new key with /key, then tap 🔄 Read again.`, false);
      }
      gem = L.parseGemini(await res.json());
      (gem.photos || []).forEach((k, i) => {
        if (photos[i] && ["cover", "details", "barcode"].includes(k) && !photos[i].kind) {
          this.sql.exec("UPDATE photos SET kind=? WHERE id=?", k, photos[i].id);
        }
      });
    } catch (e) {
      console.log("read failed", String(e));
      return fail(`Couldn't read the photos (${String(e.message || e).slice(0, 80)}). Tap 🔄 Read again.`, true);
    }
    const isbn = L.cleanIsbn(gem.isbn);
    const web = isbn ? await this.lookup(isbn) : {};
    const book = L.mergeBook(gem, web);
    if (isbn) { book.isbn13 = isbn; book.isbn10 = L.isbn10Of(isbn); }
    for (const k of old.edited) if (old[k] !== undefined) book[k] = old[k];   // the user's fixes win
    for (const k of L.PERSONAL_FIELDS) if (old[k]) book[k] = old[k];
    const problems = [];
    if (!book.title) problems.push("No title found on the photos");
    const dup = this.findDuplicate(id, book);
    if (dup) problems.push(`Possible duplicate of book #${dup}`);
    this.sql.exec("UPDATE books SET data=?, status=?, problems=?, attempts=0, retry_at=NULL, updated_at=? WHERE id=?",
      JSON.stringify(book), problems.length ? "review" : "final", JSON.stringify(problems), Date.now(), id);
    await this.notify(id);
  }

  async lookup(isbn) {
    const get = url => fetch(url, { headers: { "user-agent": "Boighor (book catalog)" } }).then(r => r.ok ? r.json() : null).catch(() => null);
    const ol = L.openLibraryFields(await get(`${this.env.OL_API}/api/books?bibkeys=ISBN:${isbn}&format=json&jscmd=data`), isbn);
    const gb = L.googleBooksFields(await get(`${this.env.GB_API}/volumes?q=isbn:${isbn}`));
    const out = { ...ol };
    for (const [k, v] of Object.entries(gb)) if (!out[k]) out[k] = v;
    return out;
  }

  findDuplicate(id, b) {
    for (const r of this.all("SELECT id FROM books WHERE id<>? AND status IN ('review','final')", id)) {
      const o = this.book(r.id);
      if (b.isbn13 && o.isbn13 === b.isbn13) return o.id;
      if (b.title && L.normKey(o.title) === L.normKey(b.title) && L.normKey(o.authors) === L.normKey(b.authors)) return o.id;
    }
    return null;
  }

  async notify(id) {
    const r = this.one("SELECT notify, status FROM books WHERE id=?", id);
    if (!r?.notify) return;
    this.sql.exec("UPDATE books SET notify=0 WHERE id=?", id);
    try {
      await this.sendCard(id, r.status === "final" ? "📚 Here's what I found:" : "⚠️ Here's what I found. Please check it:");
    } catch (e) { console.log("card not sent", String(e)); }
  }

  // ---------- cards ----------
  cover(id) {
    const ps = this.photos(id);
    return ps.find(p => p.kind === "cover") || ps.find(p => p.kind !== "barcode") || ps[0];
  }
  async sendCard(id, note = "") {
    const b = this.book(id);
    if (!b || b.status === "capturing" && !this.photos(id).length) return this.send(`There's no book #${id}. Tap 📚 Recent to see your books.`);
    const text = L.cardText(b, note), keys = L.cardKeys(b);
    const p = this.cover(id);
    if (!p) return this.tg("sendMessage", { chat_id: this.chat, text: text.slice(0, 4000), reply_markup: keys });
    const photo = p.ftype === "photo" ? p.file_id : p.card_id;
    if (photo) return this.tg("sendPhoto", { chat_id: this.chat, photo, caption: text.slice(0, 1024), reply_markup: keys });
    // sent as a file: upload it once as a photo, then reuse that photo's id
    const f = await this.tg("getFile", { file_id: p.file_id });
    const img = await fetch(`${this.env.TG_API}/file/bot${this.env.BOT_TOKEN}/${f.file_path}`).then(r => r.arrayBuffer());
    const form = new FormData();
    form.append("chat_id", String(this.chat));
    form.append("caption", text.slice(0, 1024));
    form.append("reply_markup", JSON.stringify(keys));
    form.append("photo", new Blob([img], { type: "image/jpeg" }), "cover.jpg");
    const msg = await this.tg("sendPhoto", {}, form);
    this.sql.exec("UPDATE photos SET card_id=? WHERE id=?", msg.photo[msg.photo.length - 1].file_id, p.id);
    return msg;
  }
  async editCard(msg, id, view = "main", note = "") {
    const b = id ? this.book(id) : null;
    const text = b ? L.cardText(b, note) : (note || "🗑 This book was deleted.");
    const where = { chat_id: msg.chat.id, message_id: msg.message_id, reply_markup: b ? L.cardKeys(b, view) : { inline_keyboard: [] } };
    try {
      if (msg.photo) await this.tg("editMessageCaption", { ...where, caption: text.slice(0, 1024) });
      else await this.tg("editMessageText", { ...where, text: text.slice(0, 4000) });
    } catch (e) { if (!String(e).includes("not modified")) console.log(String(e)); }
  }

  // ---------- buttons ----------
  async onButton(cq) {
    let toast = null;
    try { toast = await this.button(cq.message || {}, cq.data || ""); }
    finally {
      try { await this.tg("answerCallbackQuery", { callback_query_id: cq.id, ...(toast ? { text: toast } : {}) }); } catch { /* ignore */ }
    }
  }
  async button(msg, data) {
    if (data === "next") return void await this.nextBook();
    if (data === "wipe") {
      await this.ctx.storage.deleteAlarm();
      await this.ctx.storage.deleteAll();
      this.init();
      await this.tg("editMessageText", { chat_id: msg.chat.id, message_id: msg.message_id,
        text: "🗑 Everything is deleted: your catalog and your Gemini key. Send /start to begin again." }).catch(() => {});
      return "Deleted";
    }
    if (data === "pcoff") {
      this.set("pc_tokens", "[]");
      await this.tg("editMessageText", { chat_id: msg.chat.id, message_id: msg.message_id,
        text: "💻 All PCs are unlinked. Send /pc to connect one again." }).catch(() => {});
      return "Unlinked";
    }
    if (data === "nowipe") {
      await this.tg("editMessageText", { chat_id: msg.chat.id, message_id: msg.message_id, text: "OK, nothing deleted." }).catch(() => {});
      return null;
    }
    const [act, uid, extra = ""] = data.split(":");
    const id = this.byUid(uid);
    if (!id) { await this.editCard(msg, null); return "That book isn't in your catalog any more."; }
    const b = this.book(id);
    const views = { ed: "edit", sv: "shelf", dl: "delete", bk: "main" };
    if (views[act]) return void await this.editCard(msg, id, views[act]);
    if (act === "ok") {
      this.save(id, {}, true);
      await this.editCard(msg, id);
      const nxt = this.one("SELECT id FROM books WHERE status='review' AND id>? ORDER BY id LIMIT 1", id)
        || this.one("SELECT id FROM books WHERE status='review' ORDER BY id LIMIT 1");
      const left = this.one("SELECT COUNT(*) n FROM books WHERE status='review'").n;
      if (nxt) await this.sendCard(nxt.id, `⚠️ Next to check (${left} left):`);
      else await this.send("🎉 All books checked!");
      return "Done ✅";
    }
    if (act === "ef" && L.FIELD_LABEL[extra]) {
      this.set("pending", JSON.stringify([uid, extra]));
      await this.send(`✏️ Send the new ${L.FIELD_LABEL[extra]} for #${id}.\nNow: ${b[extra] || "(empty)"}\n\nSend - to clear it, or /cancel.`,
        { reply_markup: { force_reply: true, input_field_placeholder: L.FIELD_LABEL[extra] } });
      return null;
    }
    if (act === "sh") {
      this.save(id, { shelf: ["Read", "Reading", "To read"].includes(extra) ? extra : "", ...(extra ? {} : { rating: "" }) });
      await this.editCard(msg, id);
      return "Saved";
    }
    if (act === "rt" && /^[1-5]$/.test(extra)) {
      this.save(id, { rating: extra });
      await this.editCard(msg, id);
      return "⭐".repeat(Number(extra));
    }
    if (b.status === "processing") return "It's being read right now. Try again in a moment.";
    if (act === "rr") {
      this.sql.exec("UPDATE books SET status='queued', notify=1, attempts=0, retry_at=NULL WHERE id=?", id);
      await this.editCard(msg, id, "main", this.get("gkey") ? "🔄 Reading it again; I'll send the result." : "Send your Gemini key first (/key).");
      return "Reading again";
    }
    if (act === "ad") {
      await this.nextBook(true);
      this.sql.exec("UPDATE books SET status='capturing', grp=NULL, notify=1, updated_at=? WHERE id=?", Date.now(), id);
      await this.send(`📷 Send more photos for #${id} ${b.title || ""}, then tap ✅ Done.`,
        { reply_markup: { inline_keyboard: [[{ text: "✅ Done", callback_data: "next" }]] } });
      return null;
    }
    if (act === "dy") {
      this.sql.exec("DELETE FROM photos WHERE book_id=?", id);
      this.sql.exec("DELETE FROM books WHERE id=?", id);
      this.renumber();
      await this.editCard(msg, null, "main", `🗑 Deleted #${id} ${b.title || "Untitled"}.`);
      return "Deleted";
    }
    return null;
  }

  async applyEdit([uid, field], text) {
    this.set("pending", null);
    const id = this.byUid(uid);
    if (!id) return this.send("That book isn't in your catalog any more.", { reply_markup: L.MENU });
    this.save(id, { [field]: text === "-" ? "" : text });
    await this.send(`✏️ ${L.FIELD_LABEL[field] || field} saved.`, { reply_markup: L.MENU });
    return this.sendCard(id);
  }

  /** User edits: remembered so re-reading never overwrites them. */
  save(id, vals, finalise = false) {
    const r = this.one("SELECT data, edited, status, problems FROM books WHERE id=?", id);
    const data = JSON.parse(r.data || "{}"), edited = new Set(JSON.parse(r.edited || "[]"));
    for (let [k, v] of Object.entries(vals)) {
      v = String(v ?? "").normalize("NFC").trim();
      if (k === "isbn13") {
        const c = L.cleanIsbn(v);
        if (c) { v = c; data.isbn10 = L.isbn10Of(c); }
      }
      if (v !== (data[k] || "")) edited.add(k);
      data[k] = v;
    }
    this.sql.exec("UPDATE books SET data=?, edited=?, status=?, problems=? WHERE id=?", JSON.stringify(data),
      JSON.stringify([...edited]), finalise ? "final" : r.status, finalise ? "[]" : r.problems, id);
  }

  /** Keep book numbers 1, 2, 3... after deletions (waits while books are being read). */
  renumber() {
    if (this.one("SELECT 1 x FROM books WHERE status IN ('queued','processing')")) return;
    const ids = this.all("SELECT id FROM books ORDER BY status='capturing', id").map(r => r.id);
    const moves = ids.map((old, i) => [i + 1, old]).filter(([n, o]) => n !== o);
    for (const [, o] of moves) { this.sql.exec("UPDATE books SET id=? WHERE id=?", -o, o); this.sql.exec("UPDATE photos SET book_id=? WHERE book_id=?", -o, o); }
    for (const [n, o] of moves) { this.sql.exec("UPDATE books SET id=? WHERE id=?", n, -o); this.sql.exec("UPDATE photos SET book_id=? WHERE book_id=?", n, -o); }
  }

  async stats() {
    const c = Object.fromEntries(this.all("SELECT status, COUNT(*) n FROM books GROUP BY status").map(r => [r.status, r.n]));
    const today = new Date().toISOString().slice(0, 10);
    const books = this.all("SELECT id FROM books WHERE status IN ('review','final')").map(r => this.book(r.id));
    const shelves = {};
    for (const b of books) if (b.shelf) shelves[b.shelf] = (shelves[b.shelf] || 0) + 1;
    const lines = [`📚 ${(c.final || 0) + (c.review || 0)} books in your catalog`,
      `✅ ${c.final || 0} done   ⚠️ ${c.review || 0} to check`,
      `⏳ ${(c.queued || 0) + (c.processing || 0)} being read   🆕 ${books.filter(b => (b.created_at || "").startsWith(today)).length} added today`,
      `🔢 ${books.filter(b => b.isbn13).length} with an ISBN`];
    if (Object.keys(shelves).length) lines.push("📖 " + Object.entries(shelves).map(([k, v]) => `${k}: ${v}`).join("   "));
    return this.send(lines.join("\n"));
  }

  async sendExcel() {
    const books = this.all("SELECT id FROM books WHERE status<>'capturing' ORDER BY id").map(r => this.book(r.id));
    if (!books.length) return this.send("No books yet, so nothing to export.");
    const form = new FormData();
    form.append("chat_id", String(this.chat));
    form.append("caption", `📤 Your whole catalog: ${books.length} books`);
    form.append("document", new Blob([L.xlsx(L.catalogRows(books))],
      { type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" }),
    `boighor-${new Date().toISOString().slice(0, 10)}.xlsx`);
    return this.tg("sendDocument", {}, form);
  }
}
