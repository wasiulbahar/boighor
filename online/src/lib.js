// Pure helpers (no Cloudflare APIs), so they can be tested with plain `node --test`.

export const BOOK_FIELDS = ["isbn13", "isbn10", "title", "title_en", "subtitle", "authors", "authors_en", "translator",
  "editor", "publisher", "edition", "first_published", "year", "pages", "language", "printer", "price",
  "cover_artist", "categories", "description", "source"];
export const PERSONAL_FIELDS = ["shelf", "rating", "location", "notes", "tags"];
export const EDIT_FIELDS = [["title", "Title"], ["authors", "Author"], ["publisher", "Publisher"], ["year", "Year"],
  ["edition", "Edition"], ["price", "Price"], ["isbn13", "ISBN"], ["title_en", "English title"],
  ["authors_en", "English author"], ["translator", "Translator"], ["location", "Where it is"], ["notes", "Notes"]];
export const FIELD_LABEL = Object.fromEntries(EDIT_FIELDS);
export const EXPORT_COLS = ["id", "title", "title_en", "subtitle", "authors", "authors_en", "translator", "editor",
  "publisher", "edition", "first_published", "year", "printer", "pages", "language", "price", "isbn13", "isbn10",
  "categories", "cover_artist", "description", "shelf", "rating", "location", "tags", "notes", "status", "created_at"];
const STATUS_LABEL = { capturing: "Taking photos", queued: "Waiting", processing: "Processing",
  review: "Needs review", final: "Done" };

const BENGALI = /[ঀ-৿]/;
const BN_DIGITS = "০১২৩৪৫৬৭৮৯";

// ---------- ISBN ----------
export function cleanIsbn(s) {
  const d = [...String(s || "")].map(c => (BN_DIGITS.includes(c) ? String(BN_DIGITS.indexOf(c)) : c))
    .join("").toUpperCase().replace(/[^0-9X]/g, "");
  if (d.length === 13 && /^97[89]/.test(d) && isbnOk(d)) return d;
  if (d.length === 10 && isbnOk(d)) return to13(d);
  return "";
}
export function isbnOk(s) {
  if (/^\d{13}$/.test(s)) {
    const sum = [...s].reduce((a, c, i) => a + Number(c) * (i % 2 ? 3 : 1), 0);
    return sum % 10 === 0;
  }
  if (/^\d{9}[\dX]$/.test(s)) {
    const sum = [...s].reduce((a, c, i) => a + (c === "X" ? 10 : Number(c)) * (10 - i), 0);
    return sum % 11 === 0;
  }
  return false;
}
function to13(isbn10) {
  const b = "978" + isbn10.slice(0, 9);
  const sum = [...b].reduce((a, c, i) => a + Number(c) * (i % 2 ? 3 : 1), 0);
  return b + ((10 - (sum % 10)) % 10);
}
export function isbn10Of(isbn13) {
  if (!isbn13.startsWith("978")) return "";
  const b = isbn13.slice(3, 12);
  const sum = [...b].reduce((a, c, i) => a + Number(c) * (10 - i), 0);
  const ck = (11 - (sum % 11)) % 11;
  return b + (ck === 10 ? "X" : String(ck));
}
export const hasBangla = s => BENGALI.test(s || "");
export const normKey = s => String(s || "").normalize("NFC").replace(/[\s\-–:ঃ.,'"]/g, "").toLowerCase();

// ---------- Gemini ----------
export const GEMINI_PROMPT = `These are photos of one printed book: any of front cover, copyright/details page, barcode.
Most books are Bangla. Read the printed text exactly as printed (keep Bangla in Bangla script) and return JSON with keys:
title, subtitle, authors (comma-separated), translator, editor, publisher, edition, first_published, year (4 digits),
price, isbn (from the barcode digits or the printed ISBN), printer, cover_artist, pages, title_en, authors_en,
photos (array, one entry per photo in the order given: "cover", "details", "barcode" or "other").
title_en / authors_en: the title and authors romanized in common English spelling (e.g. "Humayun Ahmed").
Use "" for anything not visible. Do not guess.`;

export function parseGemini(json) {
  const text = json?.candidates?.[0]?.content?.parts?.map(p => p.text || "").join("") || "{}";
  let data = JSON.parse(text);
  if (Array.isArray(data)) data = data[0] || {};
  const out = {};
  for (const [k, v] of Object.entries(data)) {
    if (k === "photos") out.photos = Array.isArray(v) ? v.map(x => String(x).toLowerCase()) : [];
    else if (v !== null && v !== undefined && String(v).trim() !== "") out[k] = String(v).normalize("NFC").trim();
  }
  return out;
}

/** Printed facts (Gemini) first; web fills gaps. A Latin web title of a Bangla book becomes title_en. */
export function mergeBook(gem, web) {
  const book = {};
  for (const [k, v] of Object.entries(gem)) if (k !== "isbn" && k !== "photos" && BOOK_FIELDS.includes(k)) book[k] = v;
  for (const [k, v] of Object.entries(web || {})) {
    if (!v) continue;
    if (["title", "authors", "subtitle"].includes(k) && !hasBangla(v) && hasBangla(book[k])) {
      if (!book[`${k}_en`]) book[`${k}_en`] = v;
      continue;
    }
    if (!book[k]) book[k] = v;
  }
  if (!book.year) book.year = ((book.first_published || "").match(/\d{4}/) || [""])[0]
    || ((book.first_published || "").replace(/[০-৯]/g, c => BN_DIGITS.indexOf(c)).match(/\d{4}/) || [""])[0];
  if (hasBangla(book.title)) book.language = book.language || "bn";
  book.source = web && Object.keys(web).length ? (web.source || "web") : "gemini";
  return book;
}

export function openLibraryFields(json, isbn) {
  const d = json?.[`ISBN:${isbn}`];
  if (!d) return {};
  return clean({
    title: d.title, subtitle: d.subtitle, authors: (d.authors || []).map(a => a.name).join(", "),
    publisher: (d.publishers || []).map(p => p.name).join(", "),
    year: ((d.publish_date || "").match(/\d{4}/) || [""])[0], pages: d.number_of_pages,
    categories: (d.subjects || []).slice(0, 5).map(s => s.name).join(", "), source: "openlibrary",
  });
}
export function googleBooksFields(json) {
  const v = json?.items?.[0]?.volumeInfo;
  if (!v) return {};
  return clean({
    title: v.title, subtitle: v.subtitle, authors: (v.authors || []).join(", "), publisher: v.publisher,
    year: (v.publishedDate || "").slice(0, 4), pages: v.pageCount, categories: (v.categories || []).join(", "),
    description: v.description, language: v.language, source: "google",
  });
}
function clean(o) {
  return Object.fromEntries(Object.entries(o).filter(([, v]) => v !== undefined && v !== null && String(v) !== "")
    .map(([k, v]) => [k, String(v).normalize("NFC")]));
}

// ---------- Telegram UI ----------
export const HELP = `📚 Boighor: catalog your books from photos

➕ Add a book: send its photos (cover, details page, barcode: any of them).
   • Together as an album = one book.
   • Or one by one, then tap ✅ Next book.

Each book comes back as a card with buttons: ✅ Looks right, ✏️ Fix, 🏷 Shelf & rating, 📷 Add photos, 🔄 Read again, 🗑 Delete.

🔍 Type any title, author or ISBN to search. Tap a /b12-style number to open that book.
Menu: ⚠️ To check · 📚 Recent · 📊 Stats · 📤 Excel

/key  change your Gemini key   /pc  connect Boighor on your PC
/privacy  what is stored   /deleteme  delete everything`;

export const KEY_HELP = `🔑 Boighor reads your photos with Google Gemini, using your own free key (it costs nothing).

1. Open aistudio.google.com/apikey and sign in with Google.
2. Tap "Create API key" and copy the key (a long code).
3. Paste it here.

The key is stored encrypted and the message with it is deleted right away.`;

export const MENU = {
  keyboard: [[{ text: "⚠️ To check" }, { text: "📚 Recent" }], [{ text: "🔍 Search" }, { text: "📊 Stats" }],
    [{ text: "📤 Excel" }, { text: "❓ Help" }]],
  resize_keyboard: true, is_persistent: true, input_field_placeholder: "Send book photos, or type to search",
};
export const MENU_WORDS = { "⚠️ To check": "/check", "📚 Recent": "/last", "🔍 Search": "/find", "📊 Stats": "/stats",
  "📤 Excel": "/excel", "❓ Help": "/help" };
export const COMMANDS = [["check", "Books that need a look"], ["last", "Latest books"], ["find", "Search: /find title"],
  ["stats", "How many books"], ["excel", "Catalog as a spreadsheet"], ["next", "Finish this book, start the next"],
  ["key", "Set or change your Gemini key"], ["pc", "Connect Boighor on your PC"], ["privacy", "What Boighor stores"], ["deleteme", "Delete all my data"],
  ["help", "How to use"]];
export const NEXT_BUTTON = { inline_keyboard: [[{ text: "✅ Next book", callback_data: "next" }]] };

export function bookLine(b) {
  const who = b.authors || b.authors_en;
  const icon = { review: " ⚠️", queued: " ⏳", processing: " ⏳" }[b.status] || "";
  return `/b${b.id}  ${b.title || b.title_en || "Untitled"}` + (who ? ` — ${who}` : "") + (b.year ? ` (${b.year})` : "") + icon;
}

export function cardText(b, note = "") {
  const L = note ? [note, ""] : [];
  L.push(`📘 #${b.id}  ${b.title || b.title_en || "Untitled"}`);
  const who = b.authors || b.authors_en;
  if (who) L.push(`✍️ ${who}`);
  if (b.title_en && b.title && b.title_en !== b.title) L.push(`🔤 ${b.title_en}` + (b.authors_en ? ` — ${b.authors_en}` : ""));
  if (b.translator) L.push(`🌐 Translated by ${b.translator}`);
  const pub = [b.publisher, b.year || b.first_published, b.edition].filter(Boolean).join(" · ");
  if (pub) L.push(`🏢 ${pub}`);
  const money = [b.price && `💰 ${b.price}`, b.isbn13 && `🔢 ${b.isbn13}`].filter(Boolean).join("   ");
  if (money) L.push(money);
  const mine = [b.shelf && `📖 ${b.shelf}`, /^\d$/.test(b.rating || "") && "⭐".repeat(Number(b.rating)),
    b.location && `📍 ${b.location}`].filter(Boolean).join("   ");
  if (mine) L.push(mine);
  if (b.notes) L.push(`📝 ${b.notes}`);
  L.push("");
  L.push({ final: "✅ Done", review: "⚠️ Needs a look", queued: "⏳ Being read…", processing: "⏳ Being read…",
    capturing: "📷 Waiting for photos" }[b.status] || b.status);
  if (b.status === "review") for (const p of b.problems || []) L.push(`• ${p}`);
  return L.join("\n");
}

const btn = (text, data) => ({ text, callback_data: data });
export function cardKeys(b, view = "main") {
  const u = b.uid;
  if (view === "edit") {
    const bs = EDIT_FIELDS.map(([f, label]) => btn(label, `ef:${u}:${f}`));
    const rows = [];
    for (let i = 0; i < bs.length; i += 3) rows.push(bs.slice(i, i + 3));
    return { inline_keyboard: [...rows, [btn("⬅ Back", `bk:${u}`)]] };
  }
  if (view === "shelf") return { inline_keyboard: [
    ["Read", "Reading", "To read"].map(s => btn((b.shelf === s ? "● " : "") + s, `sh:${u}:${s}`)),
    [1, 2, 3, 4, 5].map(n => btn(`${n}⭐`, `rt:${u}:${n}`)),
    [btn("✖ Clear", `sh:${u}:`), btn("⬅ Back", `bk:${u}`)]] };
  if (view === "delete") return { inline_keyboard: [[btn("🗑 Yes, delete it", `dy:${u}`), btn("Cancel", `bk:${u}`)]] };
  const first = b.status === "review" ? [btn("✅ Looks right", `ok:${u}`), btn("✏️ Fix", `ed:${u}`)]
    : [btn("✏️ Edit", `ed:${u}`), btn("🏷 Shelf & rating", `sv:${u}`)];
  const last = (b.status === "review" ? [btn("🏷 Shelf & rating", `sv:${u}`)] : []).concat(btn("🗑 Delete", `dl:${u}`));
  return { inline_keyboard: [first, [btn("📷 Add photos", `ad:${u}`), btn("🔄 Read again", `rr:${u}`)], last] };
}

// ---------- Excel (.xlsx) without libraries: a zip (stored, no compression) of a few XML files ----------
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]))
  .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/g, "");
function colName(i) {
  let s = "";
  for (i += 1; i > 0; i = Math.floor((i - 1) / 26)) s = String.fromCharCode(65 + ((i - 1) % 26)) + s;
  return s;
}
export function xlsx(rows) {
  const sheetRows = rows.map((r, ri) => `<row r="${ri + 1}">` + r.map((v, ci) => {
    const ref = `${colName(ci)}${ri + 1}`;
    if (typeof v === "number") return `<c r="${ref}"><v>${v}</v></c>`;
    return `<c r="${ref}" t="inlineStr"${ri === 0 ? ' s="1"' : ""}><is><t xml:space="preserve">${esc(v)}</t></is></c>`;
  }).join("") + "</row>").join("");
  const files = {
    "[Content_Types].xml": `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>`,
    "_rels/.rels": `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>`,
    "xl/workbook.xml": `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Books" sheetId="1" r:id="rId1"/></sheets></workbook>`,
    "xl/_rels/workbook.xml.rels": `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>`,
    "xl/styles.xml": `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs><cellXfs count="2"><xf xfId="0"/><xf fontId="1" applyFont="1" xfId="0"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>`,
    "xl/worksheets/sheet1.xml": `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><sheetData>${sheetRows}</sheetData></worksheet>`,
  };
  return zipStore(files);
}
export function catalogRows(books) {
  return [EXPORT_COLS, ...books.map(b => EXPORT_COLS.map(c => c === "status" ? (STATUS_LABEL[b.status] || b.status)
    : c === "id" ? b.id : (b[c] ?? "")))];
}

let CRC;
function crc32(bytes) {
  if (!CRC) CRC = Array.from({ length: 256 }, (_, n) => {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1;
    return c >>> 0;
  });
  let c = 0xFFFFFFFF;
  for (const b of bytes) c = CRC[(c ^ b) & 0xFF] ^ (c >>> 8);
  return (c ^ 0xFFFFFFFF) >>> 0;
}
export function zipStore(files) {
  const enc = new TextEncoder();
  const parts = [], central = [];
  let offset = 0;
  for (const [name, content] of Object.entries(files)) {
    const nameB = enc.encode(name), data = typeof content === "string" ? enc.encode(content) : content;
    const crc = crc32(data);
    const local = new DataView(new ArrayBuffer(30));
    local.setUint32(0, 0x04034b50, true); local.setUint16(4, 20, true); local.setUint16(6, 0x0800, true);
    local.setUint32(14, crc, true); local.setUint32(18, data.length, true); local.setUint32(22, data.length, true);
    local.setUint16(26, nameB.length, true);
    parts.push(new Uint8Array(local.buffer), nameB, data);
    const cd = new DataView(new ArrayBuffer(46));
    cd.setUint32(0, 0x02014b50, true); cd.setUint16(4, 20, true); cd.setUint16(6, 20, true); cd.setUint16(8, 0x0800, true);
    cd.setUint32(16, crc, true); cd.setUint32(20, data.length, true); cd.setUint32(24, data.length, true);
    cd.setUint16(28, nameB.length, true); cd.setUint32(42, offset, true);
    central.push(new Uint8Array(cd.buffer), nameB);
    offset += 30 + nameB.length + data.length;
  }
  const cdSize = central.reduce((a, p) => a + p.length, 0);
  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0, 0x06054b50, true); end.setUint16(8, Object.keys(files).length, true);
  end.setUint16(10, Object.keys(files).length, true); end.setUint32(12, cdSize, true); end.setUint32(16, offset, true);
  const all = [...parts, ...central, new Uint8Array(end.buffer)];
  const out = new Uint8Array(all.reduce((a, p) => a + p.length, 0));
  let o = 0;
  for (const p of all) { out.set(p, o); o += p.length; }
  return out;
}

// ---------- Gemini key encryption at rest (AES-GCM with the KEY_SECRET Worker secret) ----------
async function aesKey(secret) {
  const raw = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(secret));
  return crypto.subtle.importKey("raw", raw, "AES-GCM", false, ["encrypt", "decrypt"]);
}
export async function encrypt(text, secret) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv }, await aesKey(secret),
    new TextEncoder().encode(text)));
  return btoa(String.fromCharCode(...iv, ...ct));
}
export async function decrypt(b64, secret) {
  const all = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
  const pt = await crypto.subtle.decrypt({ name: "AES-GCM", iv: all.slice(0, 12) }, await aesKey(secret), all.slice(12));
  return new TextDecoder().decode(pt);
}

// ---------- PC sync helpers ----------
export function hex(n) {
  return [...crypto.getRandomValues(new Uint8Array(n))].map(b => b.toString(16).padStart(2, "0")).join("");
}
export async function sha256(s) {
  const d = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s)));
  return [...d].map(b => b.toString(16).padStart(2, "0")).join("");
}
