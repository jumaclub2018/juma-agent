"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..");
const KEY = "sk_fixture_owner_only_key";
const PREVIEW = Buffer.from("fixture-audio-not-a-real-voice").toString("base64");

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
const tick = () => new Promise((resolve) => setImmediate(resolve));
async function settles(promise) {
  let timer;
  try { return await Promise.race([promise, new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error("UI action did not settle after cancellation")), 200);
  })]); }
  finally { clearTimeout(timer); }
}

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.listeners = new Map();
    this.attributes = {}; this.hidden = false; this.disabled = false;
    this._text = ""; this._value = ""; this._selected = -1;
  }
  set innerHTML(_) { throw new Error("Untrusted names must not be inserted as HTML"); }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(""); }
  append(...items) {
    this.children.push(...items);
    if (this.tagName === "SELECT" && this._selected < 0 && this.options.length) this._selected = 0;
  }
  replaceChildren(...items) { this.children = []; this._selected = -1; this.append(...items); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(type, handler) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(handler);
  }
  async click() {
    if (this.disabled) return;
    for (const handler of this.listeners.get("click") || []) await handler({ target: this });
  }
  get options() { return this.children.filter((child) => child.tagName === "OPTION"); }
  get selectedIndex() { return this._selected; }
  set selectedIndex(value) { this._selected = value; }
  get value() { return this.tagName === "SELECT" ? (this.options[this._selected]?.value || "") : this._value; }
  set value(value) {
    if (this.tagName === "SELECT") this._selected = this.options.findIndex((option) => option.value === String(value));
    else this._value = String(value);
  }
}

function descendants(root) { return [root, ...root.children.flatMap(descendants)]; }
function byTag(root, tag) { return descendants(root).find((element) => element.tagName === tag.toUpperCase()); }
function byButton(root, label) { return descendants(root).find((element) => element.tagName === "BUTTON" && element.textContent === label); }

function harness({ configure, decode, provider = "yandex_speechkit", settings = {} } = {}) {
  const calls = [], notices = [], audio = { unlocks: 0, plays: 0, decodes: 0, contexts: [] };
  let refreshes = 0;
  class Context {
    constructor() { this.sampleRate = 24000; this.destination = {}; this.closed = false; audio.contexts.push(this); }
    createBuffer() { return { unlock: true }; }
    createBufferSource() {
      const source = { buffer: null, onended: null, connect() {}, disconnect() {},
        stop() { if (this.onended) this.onended(); },
        start() {
          if (this.buffer?.unlock) audio.unlocks += 1;
          else audio.plays += 1;
          queueMicrotask(() => { if (this.onended) this.onended(); });
        } };
      return source;
    }
    resume() { return Promise.resolve(); }
    close() { this.closed = true; return Promise.resolve(); }
    decodeAudioData(bytes) {
      audio.decodes += 1;
      return decode ? decode(bytes) : Promise.resolve({ decoded: true });
    }
  }
  const noStorage = () => { throw new Error("Voice API key must never be written to browser storage"); };
  const storage = new Proxy({}, { get: noStorage, set: noStorage });
  const document = { createElement: (tag) => new Element(tag) };
  Object.defineProperty(document, "cookie", { get: noStorage, set: noStorage });
  const sandbox = { document, AudioContext: Context,
    AbortController, Uint8Array, queueMicrotask, atob: (value) => Buffer.from(value, "base64").toString("binary"),
    localStorage: storage, sessionStorage: storage,
    fetch() { throw new Error("No direct external fetch is allowed in this test"); } };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(ROOT, "web/speech-player.js"), "utf8"), sandbox);
  vm.runInContext(fs.readFileSync(path.join(ROOT, "web/voice-settings.js"), "utf8"), sandbox);
  const api = async (url, options) => {
    assert.ok(url.startsWith("/api/"), "API calls stay same-origin");
    calls.push({ url, options });
    if (url === "/api/voice-settings/voices") return { verified: false, voices: [
      { id: options.body.provider === "yandex_speechkit" ? "sofia" : "female_one", name: '<img src=x onerror="steal()">', gender: "female" },
      { id: "male_one", name: "Male", gender: "male" },
      { id: "../../bad", name: "Invalid ID", gender: "female" },
      { id: "unknown", name: "Unlabelled" },
    ] };
    if (url === "/api/voice-settings/configure") return configure ? configure(options) : { preview_wav_base64: PREVIEW };
    throw new Error("Unexpected API operation: " + url);
  };
  const list = new Element("div");
  sandbox.JumaVoiceSettings.render(list, { voice_settings: {
    provider: "piper", status: "ready", voice_name: "Ирина", gender: "female",
    cloud: { status: "not_configured", configured: false },
    yandex: { status: "not_configured", configured: false },
    default_setup_provider: "yandex_speechkit", ...settings,
  } }, { api, refreshStatus: async () => { refreshes += 1; },
    showNotice: (...args) => notices.push(args), safeMessage: (_, fallback) => fallback });
  const sections = descendants(list).filter((element) => element.tagName === "DETAILS");
  const section = sections[provider === "elevenlabs" ? 1 : 0];
  return { list, calls, notices, audio, sandbox, get refreshes() { return refreshes; },
    sections, section, key: byTag(section, "input"), voices: byTag(section, "select"),
    load: byButton(section, provider === "elevenlabs" ? "Показать женские голоса" : "Обновить список голосов Яндекса"),
    enable: byButton(section, "Включить и послушать") };
}

test("render and voice inspection do not activate; female names remain literal text", async () => {
  const ui = harness();
  assert.equal(ui.calls.length, 0);
  assert.equal(ui.audio.contexts.length, 0);
  assert.equal(ui.key.type, "password");
  assert.equal(ui.voices.options.length, 2);
  assert.equal(ui.voices.value, "sofia");
  assert.deepEqual(ui.voices.options.map((voice) => voice.value), ["sofia", "vera"]);
  assert.equal(ui.enable.hidden, false);
  assert.equal(ui.sections[0].open, true);
  assert.equal(ui.sections[1].open, false);
  assert.match(ui.section.textContent, /не проверяет ключ/);
  assert.match(ui.sections[1].textContent, /Доступность ElevenLabs зависит от региона/);
  ui.key.value = KEY;
  await ui.load.click();
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.calls[0].url, "/api/voice-settings/voices");
  assert.equal(ui.calls[0].options.body.provider, "yandex_speechkit");
  assert.equal(ui.calls[0].options.body.api_key, "", "Static catalogue never needs the entered secret");
  assert.equal(ui.voices.options.length, 1);
  assert.equal(ui.voices.options[0].textContent, '<img src=x onerror="steal()">');
  assert.equal(ui.voices.value, "sofia");
  assert.equal(ui.enable.hidden, false);
  assert.equal(ui.audio.plays, 0);
  assert.equal(ui.calls.some((call) => call.url.includes("configure")), false);
});

test("explicit activation uses the returned audition once and clears the password", async () => {
  const ui = harness();
  ui.key.value = KEY;
  await ui.load.click();
  await ui.enable.click();
  assert.equal(ui.calls.filter((call) => call.url === "/api/voice-settings/configure").length, 1);
  assert.equal(ui.calls.at(-1).options.body.voice_id, "sofia");
  assert.equal(ui.calls.at(-1).options.body.provider, "yandex_speechkit");
  assert.equal(ui.calls.at(-1).options.body.api_key, KEY);
  assert.equal(ui.calls.some((call) => call.url === "/api/speech"), false, "Do not buy another preview");
  assert.equal(ui.audio.plays, 1);
  assert.equal(ui.key.value, "");
  assert.equal(ui.refreshes, 1);
  assert.equal(ui.notices.filter(([text]) => text.includes("голос сохранён")).length, 1);
  assert.ok(ui.audio.contexts.every((context) => context.closed));
});

test("Yandex can activate Vera directly without pretending static choices verified the key", async () => {
  const ui = harness();
  ui.key.value = KEY;
  ui.voices.value = "vera";
  await ui.enable.click();
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.calls[0].url, "/api/voice-settings/configure");
  assert.equal(ui.calls[0].options.body.provider, "yandex_speechkit");
  assert.equal(ui.calls[0].options.body.voice_id, "vera");
  assert.equal(ui.calls[0].options.body.api_key, KEY);
  assert.equal(ui.audio.plays, 1);
  assert.equal(ui.key.value, "");
});

test("configured Yandex shows honest first-response verification and reuses saved key", async () => {
  const ui = harness({ settings: {
    provider: "yandex_speechkit", status: "configured", voice_name: "Вера",
    yandex: { status: "configured", configured: true, enabled: true, verified: false, voice_id: "vera" },
  } });
  assert.match(ui.list.textContent, /доступ проверится при первом голосовом ответе/);
  assert.match(ui.section.textContent, /Ключ сохранён/);
  assert.equal(ui.voices.value, "vera");
  assert.equal(ui.calls.length, 0);
  await ui.enable.click();
  assert.equal(ui.calls[0].options.body.api_key, "");
  assert.equal(ui.calls[0].options.body.voice_id, "vera");
  assert.equal(ui.calls[0].options.body.provider, "yandex_speechkit");
});

test("ElevenLabs remains optional and provider-specific, without mixing credentials or voices", async () => {
  const ui = harness({ provider: "elevenlabs" });
  assert.equal(ui.section.open, false);
  assert.match(ui.section.textContent, /Дополнительные настройки/);
  assert.equal(ui.voices.options.length, 0);
  assert.equal(ui.enable.hidden, true);
  ui.key.value = KEY;
  await ui.load.click();
  assert.equal(ui.calls[0].options.body.provider, "elevenlabs");
  assert.equal(ui.calls[0].options.body.api_key, KEY);
  assert.equal(ui.voices.options.length, 1);
  assert.equal(ui.voices.value, "female_one");
  assert.equal(ui.voices.options[0].textContent, '<img src=x onerror="steal()">');
  await ui.enable.click();
  assert.equal(ui.calls[1].options.body.provider, "elevenlabs");
  assert.equal(ui.calls[1].options.body.voice_id, "female_one");
  assert.equal(ui.calls[1].options.body.api_key, KEY);
  assert.equal(ui.key.value, "");
  assert.equal(ui.audio.plays, 1);
  assert.equal(ui.calls.some((call) => call.url === "/api/speech"), false);
});

test("failed activation clears the secret and never announces that the voice was saved", async () => {
  const ui = harness({ configure: () => { throw new Error("Unavailable"); } });
  ui.key.value = KEY;
  await ui.enable.click();
  assert.equal(ui.key.value, "");
  assert.equal(ui.enable.disabled, false);
  assert.equal(ui.audio.plays, 0);
  assert.equal(ui.notices.some(([text]) => text.includes("голос сохранён")), false);
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.refreshes, 1);
});

test("stop during pending configure settles, and a late response cannot play or claim success", async () => {
  const pending = deferred();
  const ui = harness({ configure: () => pending.promise });
  ui.key.value = KEY;
  await ui.load.click();
  const action = ui.enable.click();
  await tick();
  assert.equal(ui.calls.at(-1).url, "/api/voice-settings/configure");
  ui.sandbox.JumaVoiceSettings.stop();
  await settles(action);
  assert.equal(ui.key.value, "");
  assert.equal(ui.enable.disabled, false);
  assert.equal(ui.calls.at(-1).options.signal.aborted, true);
  pending.resolve({ preview_wav_base64: PREVIEW });
  await tick(); await tick();
  assert.equal(ui.audio.plays, 0);
  assert.equal(ui.audio.decodes, 0);
  assert.equal(ui.notices.some(([text]) => text.includes("голос сохранён")), false);
  assert.ok(ui.audio.contexts.every((context) => context.closed));
});

test("stop during decoding prevents stale audio and false success even when decoding resolves later", async () => {
  const pending = deferred();
  const ui = harness({ decode: () => pending.promise });
  ui.key.value = KEY;
  await ui.load.click();
  const action = ui.enable.click();
  await tick();
  assert.equal(ui.audio.decodes, 1);
  ui.sandbox.JumaVoiceSettings.stop();
  await settles(action);
  pending.resolve({ decoded: true });
  await tick(); await tick();
  assert.equal(ui.audio.plays, 0);
  assert.equal(ui.notices.some(([text]) => text.includes("голос сохранён")), false);
  assert.equal(ui.key.value, "");
  assert.ok(ui.audio.contexts.every((context) => context.closed));
});
