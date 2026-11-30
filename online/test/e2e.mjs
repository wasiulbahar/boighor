// End-to-end: the real Worker + Durable Object in local workerd (wrangler dev), talking to a fake
// Telegram / Gemini / Open Library server. Run: node test/e2e.mjs
import http from "node:http";
import { spawn, spawnSync } from "node:child_process";
import { readFileSync, writeFileSync, existsSync } from "node:fs";
import assert from "node:assert/strict";

const FAKE = 8799, WORKER = 8788;
const GOOD_KEY = "AQ.Ab8RN6" + "x".repeat(40);  // newer key format, not AIza
const IMG = readFileSync(new URL("../../inbox_web/r02/cover.jpg", import.meta.url));
const calls = [];
let geminiBusy = 0, n = 100;
const BOOK = { title: "ঠার : বেদে জনগোষ্ঠীর ভাষা", authors: "হাবিবুর রহমান", publisher: "পাঞ্জেরী পাবলিকেশন্স লি.",
  first_published: "ফেব্রুয়ারি ২০২২", price: "৮০০ টাকা", isbn: "9789846345070", photos: ["cover", "details"] };

const fake = http.createServer(async (req, res) => {
  let body = "";
  for await (const c of req) body += c.toString("latin1");
  const json = (o, s = 200) => { res.writeHead(s, { "content-type": "application/json" }); res.end(JSON.stringify(o)); };
  const url = new URL(req.url, "http://x");
  let m;
  if ((m = url.pathname.match(/^\/bot[^/]+\/(\w+)$/))) {
    const method = m[1];
    const params = (req.headers["content-type"] || "").includes("json") ? JSON.parse(Buffer.from(body, "latin1").toString("utf8") || "{}")
      : { multipart: true, raw: Buffer.from(body, "latin1").toString("utf8").slice(0, 3000) };
    calls.push({ method, params });
    if (method === "getFile") return json({ ok: true, result: { file_path: `photos/${params.file_id}.jpg` } });
    if (method === "sendPhoto") return json({ ok: true, result: { message_id: ++n, photo: [{ file_id: `card${n}` }] } });
    if (method.startsWith("send")) return json({ ok: true, result: { message_id: ++n } });
    return json({ ok: true, result: true });
  }
  if (url.pathname.startsWith("/file/")) { res.writeHead(200, { "content-type": "image/jpeg" }); return res.end(IMG); }
  if (url.pathname === "/gemini/models") return req.headers["x-goog-api-key"] === GOOD_KEY
    ? json({ models: [] }) : json({ error: { message: "API key not valid" } }, 400);
  if (url.pathname.startsWith("/gemini/models/")) {
    calls.push({ method: "gemini", params: { model: url.pathname, size: body.length } });
    if (geminiBusy > 0) { geminiBusy--; return json({ error: { message: "high demand" } }, 503); }
    return json({ candidates: [{ content: { parts: [{ text: JSON.stringify(BOOK) }] } }] });
  }
  if (url.pathname === "/ol/api/books") return json({});
  if (url.pathname === "/gb/volumes") return json({});
  json({ error: "unknown " + url.pathname }, 404);
});
await new Promise(r => fake.listen(FAKE, r));

writeFileSync(new URL("../.dev.vars", import.meta.url), "BOT_TOKEN=123:TEST\nWEBHOOK_SECRET=hook-secret\nKEY_SECRET=key-secret\n");
const base = `http://127.0.0.1:${FAKE}`;
const wr = spawn("npx", ["wrangler", "dev", "--port", String(WORKER), "--ip", "127.0.0.1", "--persist-to", `.wrangler/e2e-${Date.now()}`,
  "--var", `TG_API:${base}`, "--var", `GEMINI_API:${base}/gemini`, "--var", `OL_API:${base}/ol`, "--var", `GB_API:${base}/gb`],
{ cwd: new URL("..", import.meta.url), shell: true });
let log = "";
wr.stdout.on("data", d => { log += d; });
wr.stderr.on("data", d => { log += d; });
const W = `http://127.0.0.1:${WORKER}`;
for (let i = 0; i < 120; i++) {
  try { if ((await fetch(W)).ok) break; } catch { /* starting */ }
  await new Promise(r => setTimeout(r, 1000));
}

let uid = 1000;
const send = (update, secret = "hook-secret") => fetch(`${W}/tg`, { method: "POST",
  headers: { "content-type": "application/json", "X-Telegram-Bot-Api-Secret-Token": secret },
  body: JSON.stringify({ update_id: ++uid, ...update }) });
const chat = { id: 4242, type: "private" };
const msg = m => send({ message: { message_id: uid, chat, from: { id: 4242, first_name: "Rafi" }, ...m } });
const press = (data, photo = true) => send({ callback_query: { id: "cb" + uid, data, message: { message_id: 77, chat, ...(photo ? { photo: [{}] } : {}) } } });
const since = () => calls.length;
async function waitFor(pred, what, from = 0, ms = 20000) {
  for (const t = Date.now(); Date.now() - t < ms;) {
    const hit = calls.slice(from).find(pred);
    if (hit) return hit;
    await new Promise(r => setTimeout(r, 200));
  }
  throw new Error(`timed out waiting for ${what}\n--- calls:\n${calls.slice(from).map(c => c.method + " " + JSON.stringify(c.params).slice(0, 200)).join("\n")}\n--- worker log:\n${log.slice(-3000)}`);
}
const text = c => c.params.text || c.params.caption || c.params.raw || "";

try {
  // security: wrong webhook secret is refused
  assert.equal((await send({ message: { chat, text: "hi" } }, "wrong")).status, 403);

  // onboarding: /start asks for a Gemini key; a bad key is refused; a good one is saved and its message deleted
  let s = since();
  await msg({ text: "/start" });
  assert.match(text(await waitFor(c => c.method === "sendMessage", "welcome", s)), /aistudio\.google\.com/);
  s = since();
  await msg({ text: "AQ.Zz9" + "y".repeat(40) });
  assert.match(text(await waitFor(c => c.method === "sendMessage", "bad key reply", s)), /didn't work/);
  s = since();
  await msg({ text: GOOD_KEY });
  await waitFor(c => c.method === "deleteMessage", "key message deleted", s);
  assert.match(text(await waitFor(c => c.method === "sendMessage", "key saved", s)), /Key saved/);
  console.log("ok onboarding + key");

  // an album = one book, read ~5 s after the last photo; card comes back with the cover and buttons
  s = since();
  await msg({ photo: [{ file_id: "small" }, { file_id: "p1", file_size: 1000 }], media_group_id: "A1" });
  await msg({ photo: [{ file_id: "p2", file_size: 1000 }], media_group_id: "A1" });
  const card = await waitFor(c => c.method === "sendPhoto", "result card", s, 30000);
  assert.match(text(card), /📘 #1  ঠার/);
  assert.match(text(card), /9789846345070/);
  assert.equal(card.params.photo, "p1", "cover photo reused by its Telegram id");
  assert.equal(calls.slice(s).filter(c => c.method === "gemini").length, 1, "one Gemini call for the whole album");
  const bookUid = card.params.reply_markup.inline_keyboard.flat().find(b => b.callback_data.startsWith("ed:")).callback_data.slice(3);
  console.log("ok album -> card");

  // loose photo + Next book; Gemini busy at first -> falls back to the lite model
  geminiBusy = 1;
  s = since();
  await msg({ document: { file_id: "d1", mime_type: "image/jpeg", file_size: 1000 }, caption: "details" });
  assert.match(text(await waitFor(c => c.method === "sendMessage", "photo 1 reply", s)), /Photo 1 for book #2/);
  await press("next", false);
  const card2 = await waitFor(c => c.method === "sendPhoto" && /#2/.test(text(c)), "second card", s, 30000);
  assert.ok(card2.params.multipart, "a photo sent as a file is uploaded once as the card photo");
  assert.match(text(card2), /duplicate of book #1/, "same ISBN as book 1");
  assert.ok(calls.slice(s).some(c => c.method === "gemini" && /lite/.test(c.params.model)), "fallback model used");
  console.log("ok loose photos, file upload, duplicate, busy fallback");

  // buttons: Fix -> Title -> reply; shelf + rating; Looks right
  s = since();
  await press(`ef:${bookUid}:title`);
  assert.ok((await waitFor(c => c.method === "sendMessage", "ask new title", s)).params.reply_markup.force_reply);
  s = since();
  await msg({ text: "ঠার (সংশোধিত)" });
  assert.match(text(await waitFor(c => c.method === "sendPhoto", "updated card", s)), /ঠার \(সংশোধিত\)/);
  s = since();
  await press(`sh:${bookUid}:Reading`);
  await press(`rt:${bookUid}:5`);
  assert.match(text(await waitFor(c => c.method === "editMessageCaption" && /⭐⭐⭐⭐⭐/.test(text(c)), "rating on card", s)), /📖 Reading/);
  console.log("ok edit, shelf, rating");

  // read again keeps the user's title
  s = since();
  await press(`rr:${bookUid}`);
  assert.match(text(await waitFor(c => c.method === "sendPhoto", "re-read card", s, 30000)), /ঠার \(সংশোধিত\)/);
  console.log("ok read again keeps edits");

  // search, recent, /b link, stats, excel
  s = since();
  await msg({ text: "সংশোধিত" });
  await waitFor(c => c.method === "sendPhoto", "search -> single card", s);
  s = since();
  await msg({ text: "📚 Recent" });
  assert.match(text(await waitFor(c => c.method === "sendMessage", "recent list", s)), /\/b1 .*\n\/b2|\/b2 .*\n\/b1/);
  s = since();
  await msg({ text: "/stats" });
  assert.match(text(await waitFor(c => c.method === "sendMessage", "stats", s)), /2 books in your catalog/);
  s = since();
  await msg({ text: "📤 Excel" });
  assert.match(text(await waitFor(c => c.method === "sendDocument", "excel", s)), /boighor-.*\.xlsx/);
  console.log("ok search, recent, stats, excel");

  // delete book 1 -> book 2 becomes #1; its old card buttons still find it
  const card2Uid = card2.params.raw.match(/"callback_data":"ed:([0-9a-f]+)"/)[1];
  s = since();
  await press(`dl:${bookUid}`);
  await press(`dy:${bookUid}`);
  await waitFor(c => c.method === "answerCallbackQuery" && c.params.text === "Deleted", "deleted", s);
  s = since();
  await press(`sv:${card2Uid}`);
  assert.match(text(await waitFor(c => c.method === "editMessageCaption", "renumbered card", s)), /📘 #1 /);
  console.log("ok delete + renumber");

  // another user has their own, separate library
  s = since();
  await send({ message: { message_id: 1, chat: { id: 777, type: "private" }, text: "/stats" } });
  assert.match(text(await waitFor(c => c.method === "sendMessage" && c.params.chat_id === 777, "other user's stats", s)), /0 books/);
  console.log("ok separate libraries");

  // ---- PC sync: /pc code -> pair -> changes (books + photos) -> push from the PC -> unlink ----
  const api = (path, token, body) => fetch(`${W}${path}`, { method: body ? "POST" : "GET",
    headers: { "content-type": "application/json", ...(token ? { authorization: `Bearer ${token}` } : {}) },
    body: body ? JSON.stringify(body) : undefined });
  s = since();
  await msg({ text: "/pc" });
  const code = text(await waitFor(c => c.method === "sendMessage" && /Connect Boighor on your PC/.test(text(c)), "/pc code", s))
    .match(/\n(4242-[0-9a-f]{8})\n/)[1];
  assert.equal((await api("/api/pair", null, { code: "4242-00000000" })).status, 400, "wrong code refused");
  s = since();
  const pair = await (await api("/api/pair", null, { code })).json();
  assert.ok(pair.token?.startsWith("4242.") && pair.epoch, JSON.stringify(pair));
  await waitFor(c => c.method === "sendMessage" && /PC is connected/.test(text(c)), "connected message", s);
  assert.equal((await api("/api/pair", null, { code })).status, 400, "a code works once");
  assert.equal((await api("/api/changes?since=0", "4242.wrong")).status, 401, "bad token refused");
  assert.equal((await api("/api/changes?since=0", "777." + pair.token.split(".")[1])).status, 401, "token is per user");

  let ch = await (await api("/api/changes?since=0", pair.token)).json();
  assert.equal(ch.epoch, pair.epoch);
  assert.equal(ch.books.length, 1, "the one remaining book");
  assert.equal(ch.deleted.length, 1, "the deleted book is reported");
  const remote = ch.books[0];
  assert.equal(remote.uid, card2Uid);
  assert.match(remote.data.title, /ঠার/);
  assert.equal(remote.photos.length, 1);
  const photo = await api(`/api/photo/${remote.photos[0].pid}`, pair.token);
  assert.equal(Buffer.from(await photo.arrayBuffer()).length, IMG.length, "photo bytes come through");
  ch = await (await api(`/api/changes?since=${ch.cursor}`, pair.token)).json();
  assert.equal(ch.books.length + ch.deleted.length, 0, "nothing new");

  // the PC edits a book, adds one of its own, and deletes nothing yet
  await api("/api/push", pair.token, { books: [
    { uid: remote.uid, status: "final", data: { title: "PC-edited title", shelf: "Read" }, edited: ["title"] },
    { uid: "pc000001", status: "final", data: { title: "A PC-only book", authors: "Someone" }, created_at: "2026-11-01T10:00:00" }] });
  ch = await (await api(`/api/changes?since=${ch.cursor}`, pair.token)).json();
  assert.deepEqual(ch.books.map(b => b.data.title).sort(), ["A PC-only book", "PC-edited title"]);
  s = since();
  await msg({ text: "📚 Recent" });
  assert.match(text(await waitFor(c => c.method === "sendMessage", "recent with PC book", s)), /A PC-only book[\s\S]*PC-edited title|PC-edited title[\s\S]*A PC-only book/);
  // a re-read keeps the PC's edit
  s = since();
  await press(`rr:${remote.uid}`);
  assert.match(text(await waitFor(c => c.method === "sendPhoto", "re-read after PC edit", s, 30000)), /PC-edited title/);
  // the PC deletes its book
  const before = ch.cursor;
  await api("/api/push", pair.token, { books: [{ uid: "pc000001", deleted: true }] });
  ch = await (await api(`/api/changes?since=${before}`, pair.token)).json();
  assert.ok(ch.deleted.includes("pc000001"));
  // unlink from the bot: the PC's token stops working
  s = since();
  await press("pcoff", false);
  await waitFor(c => c.method === "editMessageText" && /unlinked/.test(text(c)), "unlinked", s);
  assert.equal((await api("/api/changes?since=0", pair.token)).status, 401);
  console.log("ok PC sync API: pair, changes, photo, push, delete, unlink");

  // delete everything
  s = since();
  await press("wipe", false);
  await waitFor(c => c.method === "editMessageText" && /Everything is deleted/.test(text(c)), "wiped", s);
  s = since();
  await msg({ text: "/stats" });
  assert.match(text(await waitFor(c => c.method === "sendMessage", "empty stats", s)), /0 books/);
  console.log("ok /deleteme");
  console.log("\nE2E ALL OK");
} finally {
  // stop the whole wrangler tree (npx -> node -> workerd) before anything else, or it outlives the test
  if (process.platform === "win32") spawnSync("taskkill", ["/pid", String(wr.pid), "/T", "/F"]);
  else wr.kill();
  fake.close();
  setTimeout(() => process.exit(process.exitCode || 0), 500);
}
