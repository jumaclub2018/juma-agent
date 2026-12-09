/* Owner-only voice setup. API keys stay in the password field until submitted. */
(() => {
  "use strict";
  let playing = null;
  const SAMPLE = "Привет. Я готова помочь.";
  function node(tag, className = "", text) {
    const item = document.createElement(tag); item.className = className;
    if (text !== undefined) item.textContent = text;
    return item;
  }
  function stop() {
    const current = playing; playing = null;
    if (current) { current.controller.abort(); current.context.close().catch(() => {}); }
  }
  async function preview(load) {
    stop();
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio) throw new Error("Audio unavailable");
    const current = { context: new Audio({ latencyHint: "interactive" }), controller: new AbortController() };
    playing = current;
    // Both calls happen in the button gesture, before a request, for iPhone.
    const unlock = current.context.createBufferSource();
    unlock.buffer = current.context.createBuffer(1, 1, current.context.sampleRate);
    unlock.connect(current.context.destination); unlock.onended = () => unlock.disconnect(); unlock.start();
    current.context.resume().catch(() => {});
    try {
      await window.JumaSpeech.playReply({ text: SAMPLE, context: current.context,
        signal: current.controller.signal, fetchAudio: (_, signal) => load(signal) });
      return true;
    } catch (error) {
      if (current.controller.signal.aborted) return false;
      throw error;
    } finally { if (playing === current) stop(); }
  }
  function button(text, handler, className = "secondary-button") {
    const item = node("button", className, text); item.type = "button";
    item.addEventListener("click", handler); return item;
  }
  function render(list, data, { api, refreshStatus, showNotice, safeMessage }) {
    const settings = data.voice_settings;
    if (!settings || typeof settings !== "object") return;
    const active = ["yandex_speechkit", "elevenlabs"].includes(settings.provider);
    const providerName = settings.provider === "yandex_speechkit" ? "Яндекс SpeechKit"
      : settings.provider === "elevenlabs" ? "ElevenLabs" : "базовый голос";
    const card = node("article", "connection-card voice-settings-card");
    card.append(node("h2", "", "Голос помощницы"), node("span", `connection-status${settings.status === "ready" ? " connected" : ""}`,
      `${String(settings.voice_name || "Женский голос")} · ${providerName}`));
    if (active && settings.status !== "ready") {
      card.append(node("p", "setup-hint", settings.provider === "yandex_speechkit" && settings.status === "configured"
        ? "Голос выбран. После перезапуска доступ проверится при первом голосовом ответе."
        : `Подключение голоса требует проверки. Проверь ключ, доступ и баланс аккаунта ${providerName}.`));
    }
    card.append(node("p", "", "Выбери женский голос и послушай короткую пробу. Выбор сохранится для следующих разговоров."));
    if (active) {
      const actions = node("div", "message-actions");
      const listen = button("Послушать голос", async () => {
        listen.disabled = true;
        try { await preview((signal) => api("/api/speech", { method: "POST", binary: true, signal,
          body: { text: SAMPLE }, timeout: 20000 })); }
        catch (error) { showNotice(safeMessage(error, "Не получилось воспроизвести пробу. Попробуй ещё раз."), true); }
        finally { listen.disabled = false; }
      });
      const disable = button("Вернуть базовый голос", async () => {
        disable.disabled = true; stop();
        try { await api("/api/voice-settings/disable", { method: "POST", body: {} }); await refreshStatus(); }
        catch (error) { showNotice(safeMessage(error, "Не удалось изменить голос. Проверь подключение."), true); }
        finally { disable.disabled = false; }
      });
      actions.append(listen, disable); card.append(actions);
    }
    function setup(provider) {
      const yandex = provider === "yandex_speechkit", saved = (yandex ? settings.yandex : settings.cloud) || {};
      const name = yandex ? "Яндекс SpeechKit" : "ElevenLabs";
      const details = node("details", "setup-details");
      // Yandex is the primary setup. The regional alternative stays optional.
      details.open = yandex && settings.provider !== "yandex_speechkit";
      details.append(node("summary", "", yandex
        ? (settings.provider === provider ? "Выбрать другой голос Яндекса" : "Подключить голос Яндекса")
        : "Дополнительные настройки · ElevenLabs"));
      if (!yandex) details.append(node("p", "setup-hint", "Доступность ElevenLabs зависит от региона. Если сервис недоступен в твоём регионе, используй Яндекс SpeechKit."));
      details.append(node("p", "", yandex
        ? "Подключи свой Яндекс Cloud / AI Studio. Текст ответов будет передаваться SpeechKit для озвучивания; используется баланс твоего аккаунта."
        : "Нужен ключ твоего аккаунта ElevenLabs. Текст ответов будет передаваться сервису для озвучивания; используется лимит этого аккаунта."));
      details.append(node("p", "setup-hint", yandex
        ? "Нужен секретный API-ключ сервисного аккаунта с доступом к синтезу SpeechKit, а не ID ключа. Короткая проба проверит доступ перед сохранением."
        : "В кабинете ElevenLabs открой Developers → API Keys → Create Key. Нужны озвучивание текста и чтение списка голосов."));
      const account = node("a", "text-button", yandex ? "Открыть Яндекс Cloud" : "Открыть ElevenLabs");
      account.href = yandex ? "https://console.yandex.cloud/" : "https://elevenlabs.io/app";
      account.target = "_blank"; account.rel = "noopener noreferrer";
      details.append(account);
      const label = node("label", "voice-field", saved.configured ? "Ключ сохранён — можно оставить поле пустым" : `Ключ API ${name}`);
      const key = document.createElement("input"); key.type = "password"; key.autocomplete = "off";
      key.setAttribute("autocapitalize", "none"); key.spellcheck = false; key.maxLength = 512;
      key.placeholder = saved.configured ? "Сохранённый ключ" : "Вставь ключ здесь";
      label.append(key); details.append(label);
      const selection = node("label", "voice-field", "Женский голос");
      const voices = document.createElement("select"); voices.setAttribute("aria-label", `Выбери женский голос ${name}`);
      selection.append(voices);
      const catalogueHint = node("p", "setup-hint", yandex
        ? "Софья и Вера — женские голоса Яндекса. Список статический: он не проверяет ключ и не расходует баланс."
        : "Список показывает женские голоса, доступные с этим ключом.");
      const enable = button("Включить и послушать", async () => {
        enable.disabled = true; load.disabled = true;
        try {
          const heard = await preview(async (signal) => {
            const result = await api("/api/voice-settings/configure", { method: "POST", signal, timeout: 40000,
              body: { provider, api_key: key.value.trim(), voice_id: voices.value } });
            key.value = "";
            const sample = result.preview_wav_base64;
            if (typeof sample !== "string" || sample.length > 700000) throw new Error("Preview unavailable");
            const decoded = atob(sample), bytes = new Uint8Array(decoded.length);
            for (let i = 0; i < decoded.length; i += 1) bytes[i] = decoded.charCodeAt(i);
            return bytes.buffer;
          });
          await refreshStatus();
          if (heard) showNotice("Женский голос сохранён. Он будет звучать в следующих ответах.");
        } catch (error) {
          showNotice(safeMessage(error, "Проверь состояние голоса: не удалось завершить подключение или прослушать пробу."), true);
          await refreshStatus();
        } finally { key.value = ""; enable.disabled = false; load.disabled = false; }
      }, "primary-button wide-button");
      function fill(candidates) {
        voices.replaceChildren();
        for (const voice of Array.isArray(candidates) ? candidates : []) {
          if (voice.gender !== "female" || !/^[A-Za-z0-9_-]{1,128}$/.test(voice.id || "")) continue;
          if (yandex && !["sofia", "vera"].includes(voice.id)) continue;
          const option = node("option", "", String(voice.name || "Женский голос").slice(0, 80));
          option.value = voice.id; voices.append(option);
        }
        selection.hidden = voices.options.length === 0; enable.hidden = selection.hidden;
        if (saved.voice_id) voices.value = saved.voice_id;
        if (voices.selectedIndex < 0 && voices.options.length) voices.selectedIndex = 0;
      }
      const load = button(yandex ? "Обновить список голосов Яндекса" : "Показать женские голоса", async () => {
        load.disabled = true; stop();
        try {
          const result = await api("/api/voice-settings/voices", { method: "POST",
            body: { provider, api_key: yandex ? "" : key.value.trim() } });
          fill(result.voices);
          if (selection.hidden) showNotice(yandex ? "Не удалось получить список голосов Яндекса. Попробуй обновить страницу."
            : "В аккаунте не найден женский голос. Добавь его в ElevenLabs и обнови список.");
        } catch (error) { showNotice(safeMessage(error, "Не удалось получить голоса. Проверь соединение."), true); }
        finally { load.disabled = false; }
      }, "secondary-button wide-button");
      fill(yandex ? [{ id: "sofia", name: "Софья", gender: "female" }, { id: "vera", name: "Вера", gender: "female" }] : []);
      details.append(catalogueHint, selection, load, enable); card.append(details);
    }
    setup("yandex_speechkit");
    setup("elevenlabs");
    list.append(card);
  }
  window.JumaVoiceSettings = { render, stop };
})();
