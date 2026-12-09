"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = fs.readFileSync(path.resolve(__dirname, "../web/telegram-account.js"), "utf8");
const HASH = "ab".repeat(16);
const PHONE = "+79990001122";

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.attributes = {};
    this.listeners = new Map(); this.value = ""; this.disabled = false; this._text = "";
  }
  set innerHTML(_) { throw new Error("Status and labels must never become HTML"); }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(""); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this._text = ""; this.children = items; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, callback) {
    if (!this.listeners.has(name)) this.listeners.set(name, []);
    this.listeners.get(name).push(callback);
  }
  async click() {
    if (this.disabled) return;
    for (const callback of this.listeners.get("click") || []) await callback({ target: this, preventDefault() {} });
  }
}
function all(node) { return [node, ...node.children.flatMap(all)]; }
function field(list, label) { return all(list).find((element) => element.tagName === "INPUT" && element.attributes["aria-label"] === label); }
function button(list, text) { return all(list).find((element) => element.tagName === "BUTTON" && element.textContent === text); }
function controls(list) { return all(list).filter((element) => ["INPUT", "BUTTON"].includes(element.tagName)); }
function status(state, values = {}) {
  return { session_state: state, status: state, transport_enabled: state === "connected",
    app_configured: state !== "not_configured", connected: state === "connected",
    directory_complete: state === "connected", directory_count: 0, ...values };
}
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
const tick = () => new Promise((resolve) => setImmediate(resolve));

function harness(initial = status("not_configured"), respond = async () => { throw new Error("Unexpected request"); }, refreshRenders = false) {
  const calls = [], notices = [], safeErrors = [];
  const lifecycle = new Map();
  let refreshes = 0, serverStatus = initial;
  const forbidden = () => { throw new Error("No storage, cookies, logs or direct network in account onboarding"); };
  const unavailable = new Proxy({}, { get: forbidden, set: forbidden });
  const document = { createElement: (tag) => new Element(tag) };
  Object.defineProperty(document, "cookie", { get: forbidden, set: forbidden });
  const sandbox = { document, localStorage: unavailable, sessionStorage: unavailable, console: unavailable, fetch: forbidden,
    addEventListener: (name, callback) => lifecycle.set(name, callback) };
  sandbox.window = sandbox;
  vm.createContext(sandbox); vm.runInContext(SOURCE, sandbox);
  const list = new Element("div");
  const deps = {
    api: async (url, options) => {
      assert.match(url, /^\/api\/telegram-account\/(configure|start|code|password|cancel|connect|refresh|logout)$/);
      assert.equal(options.method, "POST");
      assert.equal(url.includes("?"), false);
      calls.push({ url, options });
      const result = await respond(url, options);
      if (result?.telegram_account) serverStatus = result.telegram_account;
      return result;
    },
    refreshStatus: async () => { refreshes += 1; if (refreshRenders) mount(serverStatus); },
    safeMessage: (error, fallback) => { safeErrors.push(error); return "Безопасная ошибка подключения."; },
    showNotice: (...args) => notices.push(args),
  };
  function mount(data) {
    list.replaceChildren(); sandbox.JumaTelegramAccount.render(list, { telegram_account: data }, deps);
  }
  mount(initial);
  return { list, calls, notices, safeErrors, mount, sandbox, lifecycle, get refreshes() { return refreshes; } };
}

test("render is passive, links to the owner's own app and uses protected inputs", async () => {
  const ui = harness();
  assert.equal(ui.calls.length, 0);
  assert.equal(ui.refreshes, 0);
  const link = all(ui.list).find((element) => element.tagName === "A");
  assert.equal(link.href, "https://my.telegram.org/apps");
  assert.equal(link.rel, "noopener noreferrer");
  assert.match(ui.list.textContent, /своё приложение Telegram/);
  assert.match(ui.list.textContent, /от твоего аккаунта только по твоему поручению/);
  assert.equal(field(ui.list, "API hash").type, "password");
  assert.equal(field(ui.list, "API hash").autocomplete, "off");
  assert.equal(field(ui.list, "API ID").inputMode, "numeric");
  assert.ok(all(ui.list).every((element) => element.tagName !== "FORM"), "No native form can submit secrets in a URL");
});

test("each login step requires its own explicit action and clears all submitted credentials", async () => {
  const responses = [status("configured"), status("code_required"), status("password_required"), status("connected", { directory_count: 14 })];
  const ui = harness(status("not_configured"), async () => ({ telegram_account: responses.shift() }));
  const id = field(ui.list, "API ID"), hash = field(ui.list, "API hash");
  id.value = "12345"; hash.value = HASH;
  await button(ui.list, "Сохранить приложение").click();
  assert.equal(id.value, ""); assert.equal(hash.value, "");
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.calls[0].options.body.api_id, 12345);
  assert.equal(ui.calls[0].options.body.api_hash, HASH);
  const phone = field(ui.list, "Номер телефона Telegram");
  phone.value = "+7 (999) 000-11-22";
  await button(ui.list, "Получить код Telegram").click();
  assert.equal(phone.value, "");
  assert.equal(ui.calls.length, 2);
  assert.equal(ui.calls[1].options.body.phone, PHONE);
  const code = field(ui.list, "Код Telegram");
  assert.equal(code.type, "password"); assert.equal(code.autocomplete, "one-time-code");
  code.value = "12345";
  await button(ui.list, "Подтвердить код").click();
  assert.equal(code.value, ""); assert.equal(ui.calls.length, 3);
  const password = field(ui.list, "Пароль двухэтапной проверки");
  password.value = " PRIVATE_2FA_PASSWORD ";
  await button(ui.list, "Завершить вход").click();
  assert.equal(password.value, "");
  assert.equal(ui.calls[3].options.body.password, " PRIVATE_2FA_PASSWORD ", "Preserve the exact 2FA password");
  assert.deepEqual(ui.calls.map((call) => call.url), ["configure", "start", "code", "password"].map((action) => "/api/telegram-account/" + action));
  assert.match(ui.list.textContent, /Диалогов в каталоге: 14/);
  assert.equal(all(ui.list).filter((element) => element.tagName === "INPUT").length, 0);
  for (const secret of [HASH, PHONE, "PRIVATE_2FA_PASSWORD", "12345"]) assert.equal(ui.list.textContent.includes(secret), false);
  assert.ok(ui.notices.some(([text]) => text === "Твой аккаунт Telegram подключён."));
});

test("pending request clears secrets immediately and cannot be duplicated by tap or re-render", async () => {
  const pending = deferred();
  const ui = harness(status("not_configured"), () => pending.promise, true);
  const id = field(ui.list, "API ID"), hash = field(ui.list, "API hash");
  id.value = "12345"; hash.value = HASH;
  const submit = button(ui.list, "Сохранить приложение");
  const request = submit.click();
  assert.equal(hash.value, ""); assert.equal(id.value, "");
  assert.ok(controls(ui.list).every((item) => item.disabled));
  await submit.click();
  ui.mount(status("not_configured"));
  assert.ok(controls(ui.list).every((item) => item.disabled));
  await button(ui.list, "Сохранить приложение").click();
  assert.equal(ui.calls.length, 1);
  pending.resolve({ telegram_account: status("configured") });
  await request;
  assert.ok(field(ui.list, "Номер телефона Telegram"));
  assert.ok(controls(ui.list).every((item) => !item.disabled));
  await submit.click(); // A detached old handler cannot send another configure.
  assert.equal(ui.calls.length, 1);
});

test("backend failure is shown only via safeMessage and never triggers retry or retained code", async () => {
  const pending = deferred();
  const ui = harness(status("code_required"), () => pending.promise);
  const code = field(ui.list, "Код Telegram"); code.value = "12345";
  const request = button(ui.list, "Подтвердить код").click();
  assert.equal(code.value, "");
  assert.ok(controls(ui.list).every((item) => item.disabled));
  pending.reject(new Error("SECRET_UPSTREAM API_HASH phone password"));
  await request; await tick();
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.safeErrors.length, 1);
  assert.deepEqual(ui.notices, [["Безопасная ошибка подключения.", true]]);
  assert.equal(ui.refreshes, 1, "A status read is allowed after an uncertain request");
  assert.equal(code.value, "");
  assert.ok(controls(ui.list).every((item) => !item.disabled));
  assert.equal(ui.list.textContent.includes("SECRET_UPSTREAM"), false);
});

test("connected catalog shows the real zero and refresh/logout only happen on request", async () => {
  const responses = [status("connected", { directory_count: 7 }), status("configured", { revoked: false, revoke_state: "unconfirmed" })];
  const ui = harness(status("connected", { directory_count: 0 }), async () => ({ telegram_account: responses.shift() }));
  assert.equal(ui.calls.length, 0);
  assert.match(ui.list.textContent, /Диалогов в каталоге: 0/);
  await button(ui.list, "Обновить каталог диалогов").click();
  assert.match(ui.list.textContent, /Диалогов в каталоге: 7/);
  assert.equal(ui.calls.length, 1);
  await button(ui.list, "Отключить аккаунт").click();
  assert.equal(ui.calls.length, 2);
  assert.deepEqual(ui.calls.map((call) => call.url), ["/api/telegram-account/refresh", "/api/telegram-account/logout"]);
  assert.ok(ui.calls.every((call) => Object.keys(call.options.body).length === 0));
  assert.ok(ui.notices.some(([text]) => text.includes("Устройства")));
  assert.equal(ui.notices.some(([text]) => text === "Помощник отключён от твоего аккаунта Telegram."), false);
});

test("cancel returns to phone step without automatically requesting a replacement code", async () => {
  const ui = harness(status("password_required"), async () => ({ telegram_account: status("configured") }));
  const password = field(ui.list, "Пароль двухэтапной проверки"); password.value = "PRIVATE_2FA_PASSWORD";
  await button(ui.list, "Отменить вход").click();
  assert.equal(password.value, "");
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.calls[0].url, "/api/telegram-account/cancel");
  assert.ok(field(ui.list, "Номер телефона Telegram"));
  await tick();
  assert.equal(ui.calls.length, 1);
});

test("a saved session is reconnected only after an explicit tap", async () => {
  const ui = harness(status("saved"), async () => ({ telegram_account: status("connected", { directory_count: 3 }) }));
  assert.equal(ui.calls.length, 0);
  assert.equal(all(ui.list).some((item) => item.tagName === "INPUT"), false);
  await button(ui.list, "Проверить подключение аккаунта").click();
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.calls[0].url, "/api/telegram-account/connect");
  assert.match(ui.list.textContent, /Диалогов в каталоге: 3/);
});

test("unknown states cannot submit credentials or run arbitrary actions", async () => {
  const ui = harness(status('<img src=x onerror="steal()">', { connected: true, text: "SECRET untrusted backend text" }));
  assert.equal(ui.calls.length, 0);
  assert.equal(all(ui.list).some((item) => item.tagName === "INPUT"), false);
  assert.equal(ui.list.textContent.includes("<img"), false);
  assert.equal(ui.list.textContent.includes("SECRET"), false);
  await button(ui.list, "Обновить статус").click();
  assert.equal(ui.calls.length, 0);
  assert.equal(ui.refreshes, 1);
  assert.equal(ui.calls.length, 0);
});

test("an unselected sender does not block initial login, and activation remains explicit", async () => {
  const ui = harness(status("not_configured", { transport_enabled: false }), async () => ({ telegram_account: status("connected") }));
  assert.ok(field(ui.list, "API ID"));
  assert.ok(field(ui.list, "API hash"));
  assert.ok(button(ui.list, "Сохранить приложение"));
  assert.equal(ui.calls.length, 0);
  ui.mount(status("connected", { transport_enabled: false, directory_count: 7 }));
  assert.equal(ui.calls.length, 0);
  await button(ui.list, "Отправлять от моего аккаунта").click();
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.calls[0].url, "/api/telegram-account/connect");
  assert.equal(button(ui.list, "Отправлять от моего аккаунта"), undefined);
});

test("leaving the page clears unsubmitted secrets without starting login", () => {
  const ui = harness(status("password_required"));
  const password = field(ui.list, "Пароль двухэтапной проверки"); password.value = "PRIVATE_2FA_PASSWORD";
  ui.lifecycle.get("pagehide")();
  assert.equal(password.value, "");
  assert.equal(ui.calls.length, 0);
});
