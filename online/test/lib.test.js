import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { writeFileSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import * as L from "../src/lib.js";

test("isbn", () => {
  assert.equal(L.cleanIsbn("978-984-634-507-0"), "9789846345070");
  assert.equal(L.cleanIsbn("৯৭৮৯৮৪৬৩৪৫০৭০"), "9789846345070");      // Bangla digits
  assert.equal(L.cleanIsbn("1892628155"), "9781892628152");          // ISBN-10 -> 13
  assert.equal(L.cleanIsbn("9789846345071"), "");                   // bad check digit
  assert.equal(L.cleanIsbn("1234567890123"), "");                   // not 978/979
  assert.equal(L.isbn10Of("9781892628152"), "1892628155");
});

test("gemini answer + web merge", () => {
  const gem = L.parseGemini({ candidates: [{ content: { parts: [{ text: JSON.stringify({
    title: "ঠার : বেদে জনগোষ্ঠীর ভাষা", authors: "হাবিবুর রহমান", publisher: "পাঞ্জেরী", first_published: "ফেব্রুয়ারি ২০২২",
    isbn: "9789846345070", price: "৮০০ টাকা", title_en: "", photos: ["cover", "details"] }) }] } }] });
  assert.deepEqual(gem.photos, ["cover", "details"]);
  assert.equal(gem.title_en, undefined, "empty values dropped");
  const book = L.mergeBook(gem, { title: "Thar", authors: "Habibur Rahman", pages: "200", source: "openlibrary" });
  assert.equal(book.title, "ঠার : বেদে জনগোষ্ঠীর ভাষা", "printed title wins");
  assert.equal(book.title_en, "Thar", "Latin web title of a Bangla book -> title_en");
  assert.equal(book.authors_en, "Habibur Rahman");
  assert.equal(book.pages, "200", "web fills gaps");
  assert.equal(book.year, "2022", "year from a Bangla date");
  assert.equal(book.language, "bn");
  assert.equal(L.mergeBook(gem, {}).source, "gemini");
});

test("lookup parsers", () => {
  const ol = L.openLibraryFields({ "ISBN:9781892628152": { title: "Swaraj", authors: [{ name: "A" }],
    publishers: [{ name: "P" }], publish_date: "May 2005", number_of_pages: 120 } }, "9781892628152");
  assert.deepEqual([ol.title, ol.authors, ol.publisher, ol.year, ol.pages], ["Swaraj", "A", "P", "2005", "120"]);
  assert.deepEqual(L.openLibraryFields({}, "x"), {});
  assert.equal(L.googleBooksFields({ items: [{ volumeInfo: { title: "T", publishedDate: "1999-01" } }] }).year, "1999");
});

test("card + buttons", () => {
  const b = { id: 12, uid: "abcd1234", title: "বই", authors: "লেখক", status: "review", problems: ["No title"],
    shelf: "Reading", rating: "4", price: "৳300", isbn13: "9789846345070" };
  const t = L.cardText(b, "note");
  assert.match(t, /📘 #12  বই/);
  assert.match(t, /⭐⭐⭐⭐/);
  assert.match(t, /• No title/);
  const data = L.cardKeys(b).inline_keyboard.flat().map(x => x.callback_data);
  assert.ok(data.includes("ok:abcd1234") && data.includes("dl:abcd1234"));
  assert.ok(L.cardKeys(b, "edit").inline_keyboard.flat().every(x => x.callback_data.length <= 64), "Telegram's 64-byte limit");
  assert.equal(L.bookLine({ ...b, year: "2022" }), "/b12  বই — লেখক (2022) ⚠️");
});

test("excel opens in a real spreadsheet reader", () => {
  const rows = L.catalogRows([{ id: 1, title: "ঠার & <বেদে>", authors: "হাবিবুর", status: "final", price: "৳ 800" }]);
  const dir = mkdtempSync(join(tmpdir(), "boighor-xlsx-"));
  const f = join(dir, "t.xlsx");
  writeFileSync(f, L.xlsx(rows));
  const out = execFileSync("python", ["-c",
    "import sys,openpyxl;ws=openpyxl.load_workbook(sys.argv[1]).active;print(repr([c.value for c in ws[2]][:5]))", f],
  { encoding: "utf8", env: { ...process.env, PYTHONIOENCODING: "utf-8" } });
  assert.equal(out.trim(), "[1, 'ঠার & <বেদে>', '', '', 'হাবিবুর']");
});

test("key encryption", async () => {
  const c = await L.encrypt("AIzaSECRET", "server-secret");
  assert.notEqual(c, "AIzaSECRET");
  assert.equal(await L.decrypt(c, "server-secret"), "AIzaSECRET");
  await assert.rejects(L.decrypt(c, "other-secret"));
});
