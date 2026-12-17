"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.resolve(__dirname, "../web/app.js"), "utf8");
const notesCode = source.slice(source.indexOf("  function noteRequest("), source.indexOf("  function renderEmpty("));

class Element {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.listeners = {}; this.attributes = {}; this._text = ""; }
  set innerHTML(_) { throw new Error("Note text must never become HTML"); }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(""); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; this._text = ""; }
  addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
  setAttribute(name, value) { this.attributes[name] = value; }
  focus() { this.focused = true; }
  select() { this.selected = true; }
  querySelector(selector) { return all(this).find((node) => node.className === selector.slice(1)); }
  async fire(type) { if (this.disabled) return; for (const fn of this.listeners[type] || []) await fn({ preventDefault() {} }); }
}
function all(node) { return [node, ...node.children.flatMap(all)]; }
function button(node, label) { return all(node).find((item) => item.tagName === "BUTTON" && item.textContent === label); }

function harness(respond = async () => ({ note: null }), clipboard = true) {
  const elements = new Map(), calls = [], notices = [], clipboardTexts = [];
  const $ = (id) => { if (!elements.has(id)) elements.set(id, new Element("div")); return elements.get(id); };
  const element = (tag, cls, text) => { const node = new Element(tag); node.className = cls || ""; if (text !== undefined) node.textContent = text; return node; };
  const original = { id: "1234567890abcdef", revision: "a".repeat(64), title: "Сборы", body: "1. Иванов Семён (оплата)" };
  let nextId = 0;
  class RequestError extends Error { constructor(message, status) { super(message); this.status = status; } }
  const context = {
    $, element, icon: (name) => element("svg", name),
    actionButton: (text, fn, cls) => { const node = element("button", cls, text); node.addEventListener("click", fn); return node; },
    noteDrafts: new Map(), noteRequests: new Map(), noteBusy: new Set(), openNotes: new Set(), statusGeneration: 0,
    state: { status: { notes: [original], tasks: [], connections: { juma_students: { status: "ready" } } } },
    newID: () => `00000000-0000-4000-8000-${String(++nextId).padStart(12, "0")}`,
    RequestError, encodeURIComponent,
    showNotice: (...args) => notices.push(args), safeMessage: (error, fallback) => error instanceof RequestError ? error.message : fallback,
    api: async (url, options) => { calls.push({ url, options }); return respond(url, options); },
    refreshStatus: async () => {}, renderEmpty: () => {}, dueLabel: () => "",
    navigator: clipboard ? { clipboard: { writeText: async (text) => clipboardTexts.push(text) } } : {},
  };
  vm.createContext(context); vm.runInContext(notesCode, context);
  const mount = () => context.renderNote(context.state.status.notes[0], context.state.status);
  return { context, original, mount, calls, notices, clipboardTexts, elements };
}

test("copy uses exact order and payment text; hostile markup is plain text", async () => {
  const h = harness();
  h.original.body += "\n2. <img src=x onerror=alert(1)>";
  const card = h.mount();
  assert.ok(card.textContent.includes("<img"));
  await button(card, "Копировать").fire("click");
  assert.equal(h.clipboardTexts[0], h.original.title + "\n\n" + h.original.body);
});

test("phone clipboard failure offers selectable exact text", async () => {
  const h = harness(undefined, false), card = h.mount();
  await button(card, "Копировать").fire("click");
  const copy = card.querySelector(".note-copy-text");
  assert.ok(copy.readOnly && copy.focused && copy.selected);
  assert.equal(copy.value, h.original.title + "\n\n" + h.original.body);
});

test("a lost response reuses the same birthday request id", async () => {
  let attempts = 0;
  const h = harness(async () => { if (++attempts === 1) throw new Error("offline"); return { summary: { total: 1, matched: 1 } }; });
  const args = { expected_revision: h.original.revision };
  await h.context.changeNote(h.original, "birthdays", args);
  await h.context.changeNote(h.original, "birthdays", args);
  assert.equal(h.calls.length, 2);
  assert.equal(h.calls[0].options.body.request_id, h.calls[1].options.body.request_id);
  assert.equal(h.calls[0].options.body.expected_revision, h.original.revision);
  assert.equal(h.calls[0].url, "/api/notes/1234567890abcdef/birthdays");
  assert.ok(h.notices.at(-1)[0].includes("1 из 1"));
});

test("stale edit retains the draft and its original revision", async () => {
  const h = harness();
  h.context.api = async () => { throw new h.context.RequestError("Заметка изменилась", 409); };
  h.context.noteDrafts.set(h.original.id, { title: "Мой заголовок", body: "Несохранённая правка", revision: h.original.revision });
  h.context.state.status.notes[0] = { ...h.original, revision: "b".repeat(64), body: "Изменения с другого устройства" };
  await h.context.changeNote(h.original, "update", { expected_revision: h.original.revision, title: "Мой заголовок", body: "Несохранённая правка" });
  const draft = h.context.noteDrafts.get(h.original.id);
  assert.equal(draft.body, "Несохранённая правка");
  assert.equal(draft.revision, h.original.revision);
  assert.equal(h.context.state.status.notes[0].body, "Изменения с другого устройства");
  assert.equal(h.context.noteBusy.size, 0);
});

test("an older status response cannot replace a newly saved note", async () => {
  const h = harness();
  let resolveStatus;
  const oldStatus = new Promise((resolve) => { resolveStatus = resolve; });
  const oldNotes = { ...h.context.state.status, notes: [{ ...h.original }] };
  const saved = { ...h.original, body: "Новая версия списка", revision: "c".repeat(64) };
  h.context.api = async (url) => url === "/api/status" ? oldStatus : { note: saved };
  const statusCode = source.slice(source.indexOf("  async function refreshStatus("), source.indexOf("  async function login("))
    .replace("function refreshStatus(", "function refreshStatusForTest(");
  vm.runInContext(statusCode, h.context);
  const pending = h.context.refreshStatusForTest();
  await h.context.changeNote(h.original, "update", { expected_revision: h.original.revision, title: h.original.title, body: saved.body });
  resolveStatus(oldNotes);
  assert.equal(await pending, null);
  assert.equal(h.context.state.status.notes[0].body, saved.body);
  assert.equal(h.context.state.status.notes[0].revision, saved.revision);
});
