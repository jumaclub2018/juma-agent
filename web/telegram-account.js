/* One owner login for personal Telegram dialogs. No credentials in browser storage. */
(() => {
  "use strict";
  const STATES = new Set(["not_configured", "configured", "saved", "connected", "requesting_code",
    "code_required", "password_required", "code_delivery_unknown", "reconnect_required", "unavailable"]);
  const LABELS = {
    not_configured: "Один вход для твоих диалогов", configured: "Приложение сохранено",
    saved: "Вход сохранён", connected: "Аккаунт подключён", requesting_code: "Запрос кода начат",
    code_required: "Жду код Telegram", password_required: "Нужен пароль Telegram",
    code_delivery_unknown: "Нужно проверить вход", reconnect_required: "Нужен новый вход",
    unavailable: "Подключение требует внимания", unknown: "Статус пока не подтверждён",
  };
  const FALLBACK = "Не удалось завершить действие. Проверь состояние подключения; повторного запроса не было.";
  let currentView = null;
  let inFlight = null;

  function node(tag, className = "", text) {
    const item = document.createElement(tag); item.className = className;
    if (text !== undefined) item.textContent = text;
    return item;
  }
  function clearFields(view) { for (const field of view.fields) field.value = ""; }
  function setBusy() {
    if (!currentView) return;
    for (const control of currentView.controls) control.disabled = Boolean(inFlight);
    currentView.card.setAttribute("aria-busy", inFlight ? "true" : "false");
  }
  function safeSettings(value, previous = {}) {
    const state = STATES.has(value.session_state) ? value.session_state : "unknown";
    return {
      session_state: state,
      app_configured: value.app_configured === true,
      connected: value.connected === true && state === "connected",
      transport_enabled: value.transport_enabled === undefined ? previous.transport_enabled === true : value.transport_enabled === true,
      directory_complete: value.directory_complete === true,
      directory_count: Number.isSafeInteger(value.directory_count) && value.directory_count >= 0 ? Math.min(value.directory_count, 20000) : 0,
      retry_after: Number.isSafeInteger(value.retry_after) && value.retry_after > 0 ? Math.min(value.retry_after, 86400) : 0,
      revoked: value.revoked === true,
      revoke_unconfirmed: value.revoked === false || value.revoke_state === "unconfirmed",
    };
  }
  function button(view, text, handler, primary = false) {
    const item = node("button", (primary ? "primary-button" : "secondary-button") + " wide-button", text);
    item.type = "button";
    item.addEventListener("click", () => {
      if (item.disabled || currentView !== view || inFlight) return;
      return handler();
    });
    view.controls.push(item); return item;
  }
  function field(view, text, options = {}) {
    const label = node("label", "voice-field", text);
    const input = document.createElement("input");
    input.type = options.type || "text";
    input.autocomplete = options.autocomplete || "off";
    input.inputMode = options.inputMode || "text";
    input.placeholder = options.placeholder || "";
    input.maxLength = options.maxLength || 512;
    input.spellcheck = false;
    input.setAttribute("autocapitalize", "none");
    input.setAttribute("autocorrect", "off");
    input.setAttribute("aria-label", text);
    // No name or form action: credentials cannot become a native GET query.
    label.append(input); view.card.append(label);
    view.controls.push(input); view.fields.push(input);
    return input;
  }
  function enterSubmits(fields, action) {
    for (const input of fields) input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.isComposing) { event.preventDefault(); action.click(); }
    });
  }
  async function refreshQuietly(view) {
    try { await view.deps.refreshStatus(); } catch (_) { /* A read failure never retries a write. */ }
  }
  function successNotice(action, settings) {
    if (action === "configure" && settings.app_configured) return "Приложение сохранено. Теперь войди в свой Telegram.";
    if (action === "start" && settings.session_state === "code_required") return "Введи полученный код Telegram в этой форме.";
    if (action === "code" && settings.session_state === "password_required") return "Теперь введи пароль двухэтапной проверки Telegram.";
    if (["code", "password", "connect"].includes(action) && settings.connected) return "Твой аккаунт Telegram подключён.";
    if (action === "refresh" && settings.connected && settings.directory_complete) return "Каталог диалогов обновлён.";
    if (action === "logout" && !settings.connected && ["configured", "not_configured"].includes(settings.session_state)) {
      return settings.revoke_unconfirmed ? "Локальный доступ отключён. Заверши сессию помощника в Telegram → Настройки → Устройства." : "Помощник отключён от твоего аккаунта Telegram.";
    }
    if (action === "cancel" && ["configured", "not_configured"].includes(settings.session_state)) return "Вход отменён.";
    return "Состояние подключения обновлено.";
  }
  async function perform(view, action, body = {}) {
    if (inFlight || currentView !== view) return;
    const request = {};
    inFlight = request;
    // Clear before awaiting the request, including phone, code and API ID.
    clearFields(view); setBusy();
    try {
      const result = await view.deps.api("/api/telegram-account/" + action, {
        method: "POST", body, timeout: 90000,
      });
      if (!result || !result.telegram_account || typeof result.telegram_account !== "object"
          || Array.isArray(result.telegram_account)) throw new Error("Account status unavailable");
      const settings = safeSettings(result.telegram_account, view.settings);
      if (currentView === view) { view.settings = settings; paint(view); }
      await refreshQuietly(view);
      view.deps.showNotice(successNotice(action, settings), settings.revoke_unconfirmed);
    } catch (error) {
      view.deps.showNotice(view.deps.safeMessage(error, FALLBACK), true);
      // The server may have completed a timed-out login. Read its status; do
      // not repeat configure/start/code/password/connect/logout automatically.
      await refreshQuietly(view);
    } finally {
      clearFields(view);
      if (inFlight === request) inFlight = null;
      setBusy();
    }
  }
  function addRefreshStatus(view) {
    view.card.append(button(view, "Обновить статус", async () => {
      const request = {}; inFlight = request; clearFields(view); setBusy();
      try { await view.deps.refreshStatus(); }
      catch (error) { view.deps.showNotice(view.deps.safeMessage(error, "Не удалось проверить подключение."), true); }
      finally { if (inFlight === request) inFlight = null; setBusy(); }
    }));
  }
  function paint(view) {
    clearFields(view); view.fields = []; view.controls = [];
    const { card, settings: settings } = view;
    const state = settings.session_state;
    card.replaceChildren();
    card.append(node("h2", "", "Мой аккаунт Telegram"),
      node("span", "connection-status" + (settings.connected ? " connected" : ""), LABELS[state]));
    card.append(node("p", "", "Один вход подключит каталог твоих личных диалогов и групп. Потом достаточно назвать получателя и продиктовать сообщение."));
    card.append(node("p", "setup-hint", "Сообщения отправляются от твоего аккаунта только по твоему поручению. Каждый чат отдельно подключать не нужно."));
    if (settings.connected) {
      card.append(node("p", "setup-hint", settings.directory_complete ?
        `Диалогов в каталоге: ${settings.directory_count}.` : "Аккаунт подключён. Каталог диалогов пока не загружен."));
      if (settings.directory_complete && settings.directory_count === 0) card.append(node("p", "setup-hint", "Каталог пока пуст. Обнови его, чтобы проверить доступные диалоги."));
      // transport_enabled is the selected sender, not availability of login.
      if (!settings.transport_enabled) {
        card.append(node("p", "setup-hint", "Вход подтверждён. Включи это подключение для отправки сообщений от своего имени."));
        card.append(button(view, "Отправлять от моего аккаунта", () => perform(view, "connect"), true));
      }
      card.append(button(view, "Обновить каталог диалогов", () => perform(view, "refresh")),
        button(view, "Отключить аккаунт", () => perform(view, "logout")));
      setBusy(); return;
    }
    if (settings.retry_after) card.append(node("p", "setup-hint", "Telegram попросил подождать перед следующим запросом. Новые коды автоматически не запрашиваются."));

    if (state === "not_configured" && !settings.app_configured) {
      card.append(node("p", "", "Шаг 1. Создай своё приложение Telegram на my.telegram.org в разделе API development tools. Скопируй его API ID и API hash в поля ниже."));
      const link = node("a", "text-button", "Открыть my.telegram.org");
      link.href = "https://my.telegram.org/apps"; link.target = "_blank"; link.rel = "noopener noreferrer";
      card.append(link);
      card.append(node("p", "setup-hint", "Нужны данные именно твоего приложения. API hash, коды и пароль вводи только здесь, в закрытой форме подключения."));
      const id = field(view, "API ID", { inputMode: "numeric", maxLength: 10, placeholder: "Например, 12345678" });
      const hash = field(view, "API hash", { type: "password", maxLength: 32, placeholder: "32 символа из my.telegram.org" });
      const submit = button(view, "Сохранить приложение", () => {
        const apiID = id.value.trim(), apiHash = hash.value.trim();
        if (!/^\d{1,10}$/.test(apiID) || Number(apiID) < 1 || Number(apiID) >= 2147483648 || !/^[a-fA-F0-9]{32}$/.test(apiHash)) {
          view.deps.showNotice("Проверь API ID и API hash своего приложения Telegram.", true); return;
        }
        return perform(view, "configure", { api_id: Number(apiID), api_hash: apiHash });
      }, true);
      card.append(submit); enterSubmits([id, hash], submit);
    } else if (state === "configured" && settings.app_configured) {
      card.append(node("p", "", "Шаг 2. Введи номер своего аккаунта Telegram. Код подтверждения придёт способом, который выберет Telegram."));
      const phone = field(view, "Номер телефона Telegram", { type: "tel", inputMode: "tel", maxLength: 32, placeholder: "+7 999 123-45-67" });
      const submit = button(view, "Получить код Telegram", () => {
        const value = phone.value.trim().replace(/[ ()-]/g, "");
        if (!/^\+[1-9]\d{6,14}$/.test(value)) { view.deps.showNotice("Введи номер в международном формате, начиная с +.", true); return; }
        return perform(view, "start", { phone: value });
      }, true);
      card.append(submit); enterSubmits([phone], submit);
    } else if (state === "code_required" && settings.app_configured) {
      card.append(node("p", "", "Шаг 3. Введи полученный код Telegram. Не отправляй этот код сообщением боту."));
      const code = field(view, "Код Telegram", { type: "password", inputMode: "numeric", autocomplete: "one-time-code", maxLength: 8, placeholder: "Код подтверждения" });
      const submit = button(view, "Подтвердить код", () => {
        const value = code.value.replace(/\s/g, "");
        if (!/^\d{4,8}$/.test(value)) { view.deps.showNotice("Введи код Telegram из 4–8 цифр.", true); return; }
        return perform(view, "code", { code: value });
      }, true);
      card.append(submit, button(view, "Отменить вход", () => perform(view, "cancel")));
      enterSubmits([code], submit);
    } else if (state === "password_required" && settings.app_configured) {
      card.append(node("p", "", "У тебя включена двухэтапная проверка Telegram. Введи её пароль, чтобы завершить вход."));
      const password = field(view, "Пароль двухэтапной проверки", { type: "password", maxLength: 512, placeholder: "Пароль Telegram" });
      const submit = button(view, "Завершить вход", () => {
        if (!password.value || password.value.length > 512 || password.value.includes("\0")) { view.deps.showNotice("Введи пароль двухэтапной проверки Telegram.", true); return; }
        return perform(view, "password", { password: password.value });
      }, true);
      card.append(submit, button(view, "Отменить вход", () => perform(view, "cancel")));
      enterSubmits([password], submit);
    } else if (state === "saved" && settings.app_configured) {
      card.append(node("p", "", "Вход уже сохранён. Проверь подключение, чтобы продолжить пользоваться своими диалогами."));
      card.append(button(view, "Проверить подключение аккаунта", () => perform(view, "connect"), true),
        button(view, "Отключить аккаунт", () => perform(view, "logout")));
    } else if (["requesting_code", "code_delivery_unknown"].includes(state)) {
      card.append(node("p", "setup-hint", "Вход уже начат. Обнови статус или отмени этот вход, чтобы начать заново. Повторный код сам не отправляется."));
      addRefreshStatus(view); card.append(button(view, "Отменить вход", () => perform(view, "cancel")));
    } else if (state === "reconnect_required" || state === "unavailable") {
      card.append(node("p", "setup-hint", "Сейчас доступ к аккаунту не подтверждён. Обнови статус. Для нового входа можно отключить старое подключение."));
      addRefreshStatus(view);
      if (settings.app_configured) card.append(button(view, "Отключить старое подключение", () => perform(view, "logout")));
    } else {
      card.append(node("p", "setup-hint", "Не получилось определить шаг входа. Обнови статус подключения."));
      addRefreshStatus(view);
    }
    setBusy();
  }
  function render(list, data, deps) {
    if (currentView) clearFields(currentView);
    currentView = null;
    const source = data && data.telegram_account;
    if (!source || typeof source !== "object" || Array.isArray(source)) return;
    const view = { card: node("article", "connection-card"), settings: safeSettings(source), deps, fields: [], controls: [] };
    currentView = view; paint(view); list.append(view.card);
  }
  window.addEventListener("pagehide", () => { if (currentView) clearFields(currentView); });
  window.JumaTelegramAccount = { render };
})();
