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
    const cloud = settings.cloud || {}, active = settings.provider === "elevenlabs";
    const card = node("article", "connection-card voice-settings-card");
    card.append(node("h2", "", "Голос помощницы"), node("span", `connection-status${settings.status === "ready" ? " connected" : ""}`,
      `${String(settings.voice_name || "Ирина")} · ${active ? "ElevenLabs" : "базовый голос"}`));
    if (active && settings.status !== "ready") card.append(node("p", "setup-hint", "Подключение голоса требует проверки. Проверь ключ и лимит аккаунта ElevenLabs."));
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
    const details = node("details", "setup-details");
    details.append(node("summary", "", active ? "Выбрать другой женский голос" : "Подключить естественный голос"));
    details.append(node("p", "", "Нужен ключ твоего аккаунта ElevenLabs. Текст ответов будет передаваться сервису для озвучивания; используется лимит этого аккаунта."));
    details.append(node("p", "setup-hint", "В кабинете ElevenLabs открой Developers → API Keys → Create Key. Для помощницы нужны озвучивание текста и чтение списка голосов."));
    const account = node("a", "text-button", "Открыть ElevenLabs");
    account.href = "https://elevenlabs.io/app"; account.target = "_blank"; account.rel = "noopener noreferrer";
    details.append(account);
    const label = node("label", "voice-field", cloud.configured ? "Ключ сохранён — можно оставить поле пустым" : "Ключ API ElevenLabs");
    const key = document.createElement("input"); key.type = "password"; key.autocomplete = "off";
    key.setAttribute("autocapitalize", "none"); key.spellcheck = false; key.maxLength = 512;
    key.placeholder = cloud.configured ? "Сохранённый ключ" : "Вставь ключ здесь";
    label.append(key); details.append(label);
    const selection = node("label", "voice-field", "Женский голос");
    const voices = document.createElement("select"); voices.setAttribute("aria-label", "Выбери женский голос");
    selection.append(voices); selection.hidden = true;
    const enable = button("Включить и послушать", async () => {
      enable.disabled = true; load.disabled = true;
      try {
        const heard = await preview(async (signal) => {
          const result = await api("/api/voice-settings/configure", { method: "POST", signal, timeout: 40000,
            body: { api_key: key.value.trim(), voice_id: voices.value } });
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
    enable.hidden = true;
    const load = button("Показать женские голоса", async () => {
      load.disabled = true; stop();
      try {
        const result = await api("/api/voice-settings/voices", { method: "POST", body: { api_key: key.value.trim() } });
        voices.replaceChildren();
        for (const voice of Array.isArray(result.voices) ? result.voices : []) {
          if (voice.gender !== "female" || !/^[A-Za-z0-9_-]{1,128}$/.test(voice.id || "")) continue;
          const option = node("option", "", String(voice.name || "Женский голос").slice(0, 80));
          option.value = voice.id; voices.append(option);
        }
        selection.hidden = voices.options.length === 0; enable.hidden = selection.hidden;
        if (selection.hidden) showNotice("В аккаунте не найден женский голос. Добавь его в ElevenLabs и обнови список.");
        else if (cloud.voice_id) voices.value = cloud.voice_id;
        if (voices.selectedIndex < 0 && voices.options.length) voices.selectedIndex = 0;
      } catch (error) { showNotice(safeMessage(error, "Не удалось получить голоса. Проверь ключ и соединение."), true); }
      finally { load.disabled = false; }
    }, "secondary-button wide-button");
    details.append(load, selection, enable); card.append(details); list.append(card);
  }
  window.JumaVoiceSettings = { render, stop };
})();
