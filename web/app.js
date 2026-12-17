(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  let tg = window.Telegram && window.Telegram.WebApp;
  let isTelegram = Boolean(tg && tg.initData);
  const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  const MAX_RECORD_SECONDS = 30;
  const SAMPLE_RATE = 16000;
  const messages = new Map();
  const noteDrafts = new Map();
  const noteRequests = new Map();
  const noteBusy = new Set();
  const openNotes = new Set();
  let statusGeneration = 0;
  const savedConversation = sessionGet("juma.conversation");
  const state = {
    authenticated: false, csrf: "", status: null, active: false, paused: false,
    mode: "idle", generation: 0, speechGeneration: 0, activeJob: null,
    awaitingClarification: false,
    pollController: null, postController: null, speechController: null,
    audio: null, stream: null, microphone: null, processor: null, silence: null,
    playback: null, vad: null, cooldownUntil: 0, noiseFloor: 0.004,
    conversation: savedConversation, thingsTab: "tasks", browserURL: "",
  };
  if (!UUID.test(state.conversation || "")) state.conversation = newID();
  sessionSet("juma.conversation", state.conversation);
  const fragment = new URLSearchParams(location.hash.slice(1));
  let loginToken = fragment.get("login") || "";
  if (loginToken.length > 1024) loginToken = "";
  const requestedTab = fragment.get("tab") || (fragment.has("google") ? "connections" : "talk");

  class RequestError extends Error {
    constructor(message, status = 0, details = null) { super(message); this.status = status; this.details = details; }
  }

  function sessionGet(key) { try { return sessionStorage.getItem(key); } catch (_) { return null; } }
  function sessionSet(key, value) { try { sessionStorage.setItem(key, value); } catch (_) { /* Private browsing may disable storage. */ } }
  function newID() {
    if (crypto.randomUUID) return crypto.randomUUID();
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  function icon(name, extraClass = "") {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", `icon ${extraClass}`.trim());
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `#i-${name}`); svg.append(use); return svg;
  }
  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function actionButton(text, handler, className = "secondary-button") {
    const button = element("button", className, text);
    button.type = "button"; button.addEventListener("click", handler); return button;
  }
  function showNotice(text, error = false) {
    $("notice-text").textContent = text;
    $("notice").classList.toggle("is-error", error); $("notice").hidden = false;
  }
  function clearNotice() { $("notice").hidden = true; }
  function safeMessage(error, fallback) {
    return error instanceof RequestError && error.status > 0 ? error.message : fallback;
  }
  function isAbort(error) { return error && error.name === "AbortError"; }

  async function api(path, options = {}) {
    const method = options.method || "GET";
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (options.signal) {
      if (options.signal.aborted) controller.abort();
      options.signal.addEventListener("abort", abort, { once: true });
    }
    const timeout = setTimeout(abort, options.timeout || 25000);
    const headers = { Accept: options.binary ? "audio/wav" : "application/json", ...options.headers };
    let body = options.body;
    if (body && !(body instanceof Blob) && !(body instanceof ArrayBuffer)) {
      headers["Content-Type"] = "application/json"; body = JSON.stringify(body);
    }
    if (method !== "GET" && !["/api/login", "/api/telegram"].includes(path)) {
      if (!state.csrf) { clearTimeout(timeout); throw new RequestError("Войди через Telegram, чтобы продолжить.", 401); }
      headers["X-CSRF-Token"] = state.csrf;
    }
    try {
      const response = await fetch(path, {
        method, headers, body, signal: controller.signal, credentials: "same-origin",
        cache: "no-store", redirect: "error",
      });
      if (!response.ok) {
        let detail = null;
        try { detail = await response.json(); } catch (_) { /* Never display an HTML error or raw upstream response. */ }
        const message = detail && typeof detail.message === "string" ? detail.message.slice(0, 300) :
          response.status === 401 ? "Срок входа закончился. Открой помощника через Telegram ещё раз." :
          response.status === 429 ? "Помощник ещё занят. Попробуй немного позже." : "Не удалось выполнить запрос. Попробуй ещё раз.";
        throw new RequestError(message, response.status, detail);
      }
      if (options.binary) {
        const audio = await response.arrayBuffer();
        if (audio.byteLength > 12 * 1024 * 1024) throw new RequestError("Голосовой ответ получился слишком длинным.", 422);
        return audio;
      }
      return await response.json();
    } finally {
      clearTimeout(timeout);
      if (options.signal) options.signal.removeEventListener("abort", abort);
    }
  }

  function showLogin(message) {
    statusGeneration += 1;
    stopSession({ quiet: true });
    state.authenticated = false; state.csrf = ""; setActiveJob(null);
    $("app").hidden = true; $("bottom-nav").hidden = true; $("auth-screen").hidden = false;
    $("auth-description").textContent = message || (loginToken ?
      "Твоя личная ссылка готова. Подтверди вход, чтобы продолжить на этом телефоне." :
      "Открой помощника через своего Telegram-бота. Он даст личную ссылку для входа.");
    $("login-button").hidden = !loginToken; $("telegram-login").hidden = Boolean(loginToken);
    $("connection-label").textContent = "Личный доступ";
    $("connection-pill").className = "connection-pill";
  }

  async function refreshStatus({ resume = false, initial = false } = {}) {
    const generation = ++statusGeneration;
    try {
      const data = await api("/api/status");
      if (generation !== statusGeneration) return null;
      if (data.authenticated === false) { showLogin(); return null; }
      state.authenticated = true; state.status = data;
      if (window.JumaLive) window.JumaLive.configure(data.live_voice);
      if (typeof data.csrf_token === "string") state.csrf = data.csrf_token;
      $("auth-screen").hidden = true; $("app").hidden = false; $("bottom-nav").hidden = false;
      $("browser-button").hidden = !isTelegram;
      renderConnections(data); renderThings(data);
      const recent = Array.isArray(data.recent_turns) ? data.recent_turns.slice(-10) : [];
      recent.sort((a, b) => String(a.created_at || "").localeCompare(String(b.created_at || "")));
      if (initial && !UUID.test(savedConversation || "")) {
        const latest = data.pending_turn || recent[recent.length - 1];
        if (latest && UUID.test(latest.conversation || "")) {
          state.conversation = latest.conversation; sessionSet("juma.conversation", state.conversation);
        }
      }
      for (const job of recent) renderJob(job);
      if (data.pending_turn && UUID.test(data.pending_turn.id || data.pending_turn.turn_id || "")) {
        if (!state.activeJob) setActiveJob(data.pending_turn);
        renderJob(data.pending_turn);
        if (resume && !state.pollController) startPolling(state.activeJob);
      } else if (state.activeJob && !state.pollController) {
        const finished = recent.find((job) => jobID(job) === jobID(state.activeJob) && job.status !== "running");
        if (finished) setActiveJob(null);
      }
      renderMode(); updateComposer();
      if (initial && ["connections", "things"].includes(requestedTab)) selectTab(requestedTab);
      if (initial && fragment.has("google")) {
        const connected = fragment.get("google") === "connected" && data.connections && data.connections.calendar && data.connections.calendar.status === "connected";
        showNotice(connected ? "Google Календарь подключён. Теперь можно смотреть планы и записывать встречи." : "Не удалось завершить подключение Google. Попробуй ещё раз.", !connected);
        history.replaceState(null, "", location.pathname + location.search);
      }
      return data;
    } catch (error) {
      if (generation !== statusGeneration) return null;
      if (error.status === 401) { showLogin(); return null; }
      if (initial) showLogin("Не получилось связаться с помощником. Открой его через Telegram или обнови страницу.");
      else if (!isAbort(error)) showNotice(safeMessage(error, "Нет связи с помощником. Проверь интернет и попробуй ещё раз."), true);
      return null;
    }
  }

  async function login() {
    $("login-button").disabled = true;
    $("auth-description").textContent = "Вхожу в твой личный кабинет…";
    try {
      const result = await api("/api/login", { method: "POST", body: { token: loginToken } });
      state.csrf = result.csrf_token || ""; loginToken = "";
      history.replaceState(null, "", location.pathname + location.search);
      await refreshStatus({ resume: true, initial: true });
    } catch (error) {
      showLogin(safeMessage(error, "Не получилось войти. Проверь интернет или получи новую ссылку в Telegram."));
      if ([401, 403, 410].includes(error.status)) {
        loginToken = ""; history.replaceState(null, "", location.pathname + location.search);
        $("login-button").hidden = true; $("telegram-login").hidden = false;
      }
    } finally { $("login-button").disabled = false; }
  }

  function renderMode() {
    const mode = state.mode;
    const copy = {
      idle: ["МЕСТО ДЛЯ ТВОИХ ПЛАНОВ", state.paused ? "Продолжим разговор?" : "Что сегодня сделаем?", "Начни разговор или напиши поручение."],
      starting: ["ЕЩЁ МГНОВЕНИЕ", "Подключаю микрофон", "Разреши доступ к микрофону на телефоне."],
      listening: ["Я РЯДОМ", "Слушаю тебя", "Говори спокойно. Я отвечу после небольшой паузы."],
      processing: ["Я РЯДОМ", "Сейчас разберусь", "Можно дождаться ответа здесь."],
      synthesizing: ["Я РЯДОМ", "Сейчас отвечу", "Ответ уже появился ниже."],
      speaking: ["ГОВОРЮ С ТОБОЙ", "Слушаю и помогаю", "Чтобы сказать что-то ещё, нажми «Перебить»."],
    }[mode] || ["", "", ""];
    $("voice-card").dataset.mode = mode;
    $("voice-eyebrow").textContent = copy[0]; $("voice-title").textContent = copy[1]; $("voice-description").textContent = copy[2];
    $("start-button").hidden = state.active || mode === "starting";
    $("start-label").textContent = state.paused ? "Продолжить разговор" : "Начать разговор";
    const capabilities = state.status && state.status.capabilities;
    $("start-button").disabled = !state.authenticated || Boolean(capabilities && capabilities.voice_input === false);
    $("end-button").hidden = !state.active && mode !== "starting";
    $("interrupt-button").hidden = !state.active || !["speaking", "synthesizing"].includes(mode);
    $("voice-hint").textContent = state.active ?
      "Пока готовлю и озвучиваю ответ, микрофон на паузе." :
      capabilities && capabilities.voice_input === false ? "Голос пока недоступен. Можно написать поручение ниже." :
      "После начала можно говорить без нажатий между ответами.";
    $("connection-pill").className = "connection-pill";
    if (state.active) {
      $("connection-pill").classList.add("is-ready");
      $("connection-label").textContent = mode === "listening" ? "Микрофон включён" : "Разговор открыт";
    } else if (state.authenticated) {
      const ready = state.status && state.status.ready;
      $("connection-label").textContent = ready ? "На связи" : "Нужно внимание";
      $("connection-pill").classList.add(ready ? "is-ready" : "is-error");
    }
  }
  function setMode(mode) { state.mode = mode; renderMode(); }
  function resetVAD() {
    state.vad = { pre: [], preSamples: 0, chunks: [], frames: 0, voiced: 0, silence: 0, recording: false };
    $("voice-orb").className = "voice-orb level-0";
  }
  function resumeListening() {
    if (!state.active || !state.audio) return;
    resetVAD(); state.cooldownUntil = performance.now() + 350;
    setMode(state.activeJob ? "processing" : "listening");
  }

  async function startSession() {
    if (state.active || state.mode === "starting" || !state.authenticated) return;
    window.JumaVoiceSettings.stop();
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.isSecureContext) {
      showNotice("Микрофон недоступен в этом окне. Открой помощника в Safari и попробуй ещё раз.", true); return;
    }
    clearNotice(); state.paused = false;
    const generation = ++state.generation;
    // AudioContext is created and resumed directly from the Start tap. This is
    // necessary on iPhone even though the first spoken reply arrives much later.
    try {
      const context = new Audio({ latencyHint: "interactive" });
      state.audio = context;
      const unlocked = context.createBufferSource();
      unlocked.buffer = context.createBuffer(1, 1, context.sampleRate);
      unlocked.connect(context.destination); unlocked.start();
      unlocked.onended = () => unlocked.disconnect();
      const resumed = context.resume();
      setMode("starting");
      const mediaPromise = navigator.mediaDevices.getUserMedia({ audio: {
        echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1,
      }, video: false });
      let stream;
      try { [stream] = await Promise.all([mediaPromise, resumed]); }
      catch (error) {
        // A permission prompt can outlive a failed/closed audio context.
        mediaPromise.then((lateStream) => lateStream.getTracks().forEach((track) => track.stop())).catch(() => {});
        throw error;
      }
      if (generation !== state.generation) { stream.getTracks().forEach((track) => track.stop()); return; }
      state.stream = stream;
      state.microphone = context.createMediaStreamSource(stream);
      state.processor = context.createScriptProcessor(4096, 1, 1);
      state.silence = context.createGain(); state.silence.gain.value = 0;
      state.processor.onaudioprocess = processAudio;
      state.microphone.connect(state.processor); state.processor.connect(state.silence); state.silence.connect(context.destination);
      for (const track of stream.getAudioTracks()) track.addEventListener("ended", microphoneEnded, { once: true });
      context.onstatechange = () => {
        if (state.active && context.state === "suspended" && !document.hidden) {
          stopSession({ paused: true, message: "Телефон приостановил звук. Нажми «Продолжить разговор»." });
        }
      };
      state.active = true; state.noiseFloor = 0.004; resumeListening();
      if (state.activeJob && !state.pollController) startPolling(state.activeJob);
      if (state.status && state.status.capabilities && state.status.capabilities.voice_output === false) {
        showNotice("Сейчас могу слушать, а отвечу текстом. Голосовые ответы временно недоступны.");
      }
    } catch (error) {
      if (generation !== state.generation) return;
      stopSession({ quiet: true });
      const message = error && ["NotAllowedError", "PermissionDeniedError"].includes(error.name) ?
        "Разреши доступ к микрофону в настройках сайта или открой помощника в Safari. Текстом можно пользоваться уже сейчас." :
        error && error.name === "NotFoundError" ? "Не нашёл микрофон. Проверь подключение гарнитуры или напиши поручение." :
        "Не получилось включить микрофон. Попробуй ещё раз или открой помощника в Safari.";
      showNotice(message, true);
    }
  }

  function microphoneEnded() {
    if (state.active) stopSession({ paused: true, message: "Микрофон отключился. Нажми «Продолжить разговор», когда будешь готов." });
  }
  function stopPlayback() {
    state.speechGeneration += 1;
    if (state.speechController) state.speechController.abort();
    state.speechController = null;
    if (state.playback) {
      state.playback.onended = null;
      try { state.playback.stop(); } catch (_) { /* It may already have ended. */ }
      state.playback.disconnect(); state.playback = null;
    }
  }
  function stopSession({ paused = false, message = "", quiet = false } = {}) {
    const wasOpen = state.active || state.mode === "starting";
    state.active = false; state.paused = paused; state.generation += 1;
    stopPlayback();
    window.JumaVoiceSettings.stop();
    if (state.pollController) state.pollController.abort();
    if (state.postController) state.postController.abort();
    state.pollController = null; state.postController = null;
    if (state.processor) { state.processor.onaudioprocess = null; state.processor.disconnect(); }
    if (state.microphone) state.microphone.disconnect();
    if (state.silence) state.silence.disconnect();
    if (state.stream) for (const track of state.stream.getTracks()) {
      track.removeEventListener("ended", microphoneEnded); track.stop();
    }
    if (state.audio) {
      state.audio.onstatechange = null;
      state.audio.close().catch(() => {});
    }
    state.audio = null; state.stream = null; state.microphone = null; state.processor = null; state.silence = null;
    state.vad = null; $("voice-orb").className = "voice-orb level-0";
    setMode("idle"); updateComposer();
    if (!quiet && (wasOpen || message)) {
      showNotice(message || (state.activeJob ? "Разговор завершён. Начатое поручение продолжит выполняться — его результат можно проверить ниже." : "Разговор завершён. Микрофон выключен."));
    }
  }

  function processAudio(event) {
    event.outputBuffer.getChannelData(0).fill(0);
    if (!state.active || state.mode !== "listening" || !state.vad || performance.now() < state.cooldownUntil) return;
    const samples = event.inputBuffer.getChannelData(0);
    let squares = 0;
    for (let i = 0; i < samples.length; i += 1) squares += samples[i] * samples[i];
    const rms = Math.sqrt(squares / samples.length);
    const vad = state.vad, rate = state.audio.sampleRate;
    const threshold = Math.max(vad.recording ? 0.009 : 0.013, state.noiseFloor * (vad.recording ? 2 : 3));
    const voiced = rms >= threshold;
    const level = Math.min(5, Math.max(0, Math.round((rms / Math.max(threshold, 0.001)) * 1.8)));
    $("voice-orb").className = `voice-orb level-${level}`;
    if (!vad.recording && !voiced) {
      state.noiseFloor = Math.min(0.035, state.noiseFloor * 0.95 + rms * 0.05);
      vad.pre.push(new Float32Array(samples)); vad.preSamples += samples.length;
      while (vad.preSamples > rate * 0.25 && vad.pre.length > 1) vad.preSamples -= vad.pre.shift().length;
      return;
    }
    if (!vad.recording) {
      vad.recording = true; vad.chunks = vad.pre; vad.frames = vad.preSamples;
      vad.pre = []; vad.preSamples = 0;
    }
    vad.chunks.push(new Float32Array(samples)); vad.frames += samples.length;
    if (voiced) { vad.voiced += samples.length; vad.silence = 0; }
    else vad.silence += samples.length;
    if (vad.silence >= rate * 0.8 || vad.frames >= rate * MAX_RECORD_SECONDS) {
      // Short yes/no answers are expected after a clarification. The server
      // still applies its no-speech/confidence checks before accepting a turn.
      if (vad.voiced < rate * (state.awaitingClarification ? 0.16 : 0.4)) { resetVAD(); return; }
      const chunks = vad.chunks, frameCount = vad.frames;
      setMode("processing"); resetVAD();
      const wav = encodeWav(chunks, frameCount, rate);
      submitTurn({ wav }).catch(() => showNotice("Не получилось передать поручение. Проверь соединение.", true));
    }
  }

  function encodeWav(chunks, frameCount, inputRate) {
    const input = new Float32Array(frameCount);
    let offset = 0;
    for (const chunk of chunks) { input.set(chunk, offset); offset += chunk.length; }
    const ratio = inputRate / SAMPLE_RATE;
    const count = Math.floor(frameCount / ratio);
    const bytes = new ArrayBuffer(44 + count * 2), view = new DataView(bytes);
    const ascii = (at, text) => { for (let i = 0; i < text.length; i += 1) view.setUint8(at + i, text.charCodeAt(i)); };
    ascii(0, "RIFF"); view.setUint32(4, bytes.byteLength - 8, true); ascii(8, "WAVE"); ascii(12, "fmt ");
    view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
    view.setUint32(24, SAMPLE_RATE, true); view.setUint32(28, SAMPLE_RATE * 2, true);
    view.setUint16(32, 2, true); view.setUint16(34, 16, true); ascii(36, "data"); view.setUint32(40, count * 2, true);
    // Average each source interval before reducing the sample rate. Handles both
    // 48 kHz and 44.1 kHz iPhone inputs without depending on compressed codecs.
    for (let i = 0; i < count; i += 1) {
      const start = i * ratio, end = Math.min(input.length, (i + 1) * ratio);
      let sum = 0;
      for (let j = Math.floor(start); j < Math.ceil(end); j += 1) {
        sum += input[j] * (Math.min(j + 1, end) - Math.max(j, start));
      }
      const sample = Math.max(-1, Math.min(1, sum / (end - start)));
      view.setInt16(44 + i * 2, Math.round(sample * (sample < 0 ? 32768 : 32767)), true);
    }
    return new Blob([bytes], { type: "audio/wav" });
  }

  function jobID(job) { return job && (job.id || job.turn_id); }
  function setActiveJob(job) { state.activeJob = job; updateComposer(); }
  function updateComposer() {
    const busy = Boolean(state.activeJob);
    $("send-button").disabled = !state.authenticated || busy || !$("message-input").value.trim();
    $("pending-button").hidden = !busy || Boolean(state.pollController) || Boolean(state.postController);
    $("composer-note").textContent = busy ? "Сначала завершу текущее поручение." : "Ответ и результат останутся здесь.";
  }
  function messageNode(id, role) {
    let entry = messages.get(id);
    if (!entry) { entry = {}; messages.set(id, entry); }
    if (entry[role]) return entry[role];
    const root = element("article", `message message-${role}`);
    root.append(element("span", "message-label", role === "user" ? "Ты" : "JUMA"));
    const body = element("div", "message-body"); root.append(body);
    const node = { root, body, actions: null, sources: null, calls: null, text: "" };
    entry[role] = node;
    $("conversation-empty").hidden = true; $("conversation").append(root);
    $("conversation-label").textContent = "Твои поручения и ответы";
    return node;
  }
  function plainReply(text) {
    return String(text || "").replace(/^#{1,6}\s+/gm, "").replace(/\*\*([^*]+)\*\*/g, "$1");
  }
  function scrollConversation() { $("conversation").scrollTop = $("conversation").scrollHeight; }
  function renderJob(job) {
    const id = jobID(job);
    if (!UUID.test(id || "")) return;
    const user = messageNode(id, "user");
    const transcript = typeof job.transcript === "string" && job.transcript.trim() ? job.transcript : user.text || "Распознаю твою речь…";
    if (user.text !== transcript) { user.body.textContent = transcript; user.text = transcript; }
    const reply = messageNode(id, "assistant");
    const outcome = job.outcome && typeof job.outcome === "object" ? job.outcome : {};
    const pending = job.status === "running";
    const text = outcome.text || (pending ? (job.phase === "transcribing" ? "Разбираю голосовое поручение…" : "Занимаюсь твоим вопросом…") :
      job.status === "unknown" ? "Не удалось подтвердить результат. Проверь календарь или список дел перед повтором поручения." :
      job.status === "failed" ? "Не получилось выполнить поручение. Попробуй уточнить его или проверь подключение." : "Готово.");
    if (reply.text !== text) { reply.body.textContent = plainReply(text); reply.text = text; }
    reply.root.classList.toggle("is-pending", pending);
    reply.root.classList.toggle("message-error", !pending && (job.status === "failed" || job.status === "unknown" || outcome.kind === "error"));
    if (!pending && outcome.confirmation && typeof outcome.confirmation === "string" && !reply.actions) {
      const actions = element("div", "message-actions");
      const confirm = actionButton("Подтвердить", async () => {
        if (state.activeJob) { showNotice("Сначала завершу текущее поручение."); return; }
        confirm.disabled = true;
        const accepted = await submitTurn({ confirmation: outcome.confirmation, conversation: job.conversation, text: "Подтверждаю действие." });
        if (accepted) confirm.textContent = "Подтверждение отправлено";
        else confirm.disabled = false;
      }, "primary-button");
      actions.append(confirm); reply.root.append(actions); reply.actions = actions;
    }
    if (!pending && Array.isArray(outcome.call_contacts) && !reply.calls) {
      const calls = element("div", "call-contacts");
      for (const contact of outcome.call_contacts.slice(0, 3)) {
        if (!contact || !/^\+[1-9][0-9]{7,14}$/.test(contact.phone || "")) continue;
        const card = element("div", "call-contact");
        card.append(element("strong", "", String(contact.name || "Организация").slice(0, 160)));
        if (contact.address) card.append(element("span", "call-address", String(contact.address).slice(0, 240)));
        const link = element("a", "primary-button call-button", "Позвонить · " + contact.phone);
        link.href = "tel:" + contact.phone;
        link.addEventListener("click", () => stopSession({ quiet: true }));
        card.append(link); calls.append(card);
      }
      if (calls.childElementCount) reply.root.append(calls);
      reply.calls = calls;
    }
    if (!pending && Array.isArray(outcome.sources) && !reply.sources) {
      const sources = element("div", "source-links");
      for (const source of outcome.sources.slice(0, 8)) {
        try {
          const url = new URL(source.url);
          if (!["http:", "https:"].includes(url.protocol)) continue;
          const link = element("a", "", String(source.title || url.hostname).slice(0, 120));
          link.href = url.href; link.target = "_blank"; link.rel = "noopener noreferrer"; sources.append(link);
        } catch (_) { /* Invalid citations are omitted; never interpret them as HTML. */ }
      }
      if (sources.childElementCount) reply.root.append(sources);
      reply.sources = sources;
    }
    scrollConversation();
  }

  async function submitTurn({ text = "", wav = null, confirmation = "", conversation = "" }) {
    if (!state.authenticated || state.activeJob) {
      showNotice(state.activeJob ? "Сначала завершу текущее поручение." : "Войди через Telegram, чтобы продолжить."); return false;
    }
    const id = newID();
    const conversationID = UUID.test(conversation) ? conversation : state.conversation;
    const job = { id, turn_id: id, conversation: conversationID, status: "running", phase: wav ? "transcribing" : "working", transcript: text };
    stopPlayback(); resetVAD(); setMode("processing"); setActiveJob(job); renderJob(job);
    const controller = new AbortController(); state.postController = controller;
    updateComposer();
    let result;
    try {
      if (wav) result = await api("/api/voice", { method: "POST", body: wav, signal: controller.signal,
        headers: { "Content-Type": "audio/wav", "X-Turn-Id": id, "X-Conversation-Id": conversationID } });
      else if (confirmation) result = await api("/api/confirm", { method: "POST", signal: controller.signal,
        body: { token: confirmation, conversation: conversationID, turn_id: id } });
      else result = await api("/api/turn", { method: "POST", signal: controller.signal,
        body: { turn_id: id, conversation: conversationID, text } });
    } catch (error) {
      if (controller.signal.aborted) return true;
      if (error.status === 401) { showLogin(error.message); return false; }
      if (error.status === 409 && error.details && error.details.pending_turn) {
        renderJob({ ...job, status: "failed", outcome: { kind: "error", text: "Это поручение не отправлено: предыдущее ещё выполняется." } });
        startPolling(error.details.pending_turn); showNotice("Сначала завершу предыдущее поручение."); return false;
      }
      if (error.status && error.status < 500 && error.status !== 409) {
        renderJob({ ...job, status: "failed", outcome: { kind: "error", text: error.message } });
        setActiveJob(null); state.active ? resumeListening() : setMode("idle"); return false;
      }
      // The server might have accepted a timed-out POST. Read the stable ID;
      // never retry an action submission automatically.
      showNotice("Связь прервалась. Проверяю, принято ли поручение, чтобы не выполнить его дважды.");
    } finally {
      if (state.postController === controller) state.postController = null;
      updateComposer();
    }
    if (controller.signal.aborted || !state.activeJob || jobID(state.activeJob) !== id) return true;
    startPolling({ ...job, ...(result || {}), id }); return true;
  }

  function wait(ms, signal) {
    return new Promise((resolve, reject) => {
      if (signal.aborted) { reject(new DOMException("Aborted", "AbortError")); return; }
      const abort = () => { clearTimeout(timer); reject(new DOMException("Aborted", "AbortError")); };
      const timer = setTimeout(() => { signal.removeEventListener("abort", abort); resolve(); }, ms);
      signal.addEventListener("abort", abort, { once: true });
    });
  }
  function startPolling(job) {
    if (!job || !UUID.test(jobID(job) || "")) return;
    if (state.pollController) state.pollController.abort();
    const controller = new AbortController(); state.pollController = controller;
    setActiveJob(job); pollJob(job, controller).catch(() => {
      if (!controller.signal.aborted) showNotice("Результат пока не получен. Его можно проверить ниже.", true);
    });
  }
  async function pollJob(initial, controller) {
    const id = jobID(initial), started = performance.now();
    let result = initial, failures = 0;
    try {
      while (!controller.signal.aborted) {
        if (result.status !== "running" && result.outcome) {
          renderJob(result); setActiveJob(null);
          state.awaitingClarification = result.outcome.kind === "question";
          const replyText = result.outcome.text || "Готово.";
          if (state.active) await speakReply(Array.isArray(result.outcome.call_contacts) && result.outcome.call_contacts.length ?
            "Нашла телефон. Название, адрес и кнопка «Позвонить» на экране." : replyText);
          else setMode("idle");
          if (!controller.signal.aborted) await refreshStatus();
          return;
        }
        try {
          result = await api(`/api/turn/${encodeURIComponent(id)}`, { signal: controller.signal });
          failures = 0; renderJob(result);
          if (result.status !== "running") {
            if (!result.outcome) result.outcome = { kind: "error", text: result.status === "unknown" ?
              "Не удалось подтвердить результат. Проверь календарь или задачи перед повтором." :
              "Не получилось выполнить поручение. Попробуй уточнить его." };
            continue;
          }
        } catch (error) {
          if (controller.signal.aborted) return;
          if (error.status === 401) { showLogin(error.message); return; }
          if (error.status === 404) {
            renderJob({ ...initial, status: "unknown", outcome: { kind: "error", text: "Не удалось найти результат поручения. Повторно его не отправляю — сначала проверь список дел или календарь." } });
            setActiveJob(null); state.active ? resumeListening() : setMode("idle"); return;
          }
          failures += 1;
          if (failures >= 4) { showNotice("Нет связи. Поручение могло продолжить выполняться; проверь результат ниже.", true); break; }
        }
        if (performance.now() - started > 240000) {
          showNotice("Поручение занимает больше времени. Можно проверить результат чуть позже."); break;
        }
        await wait(failures ? 2500 : performance.now() - started < 15000 ? 350 : 800, controller.signal);
      }
    } finally {
      if (state.pollController === controller) state.pollController = null;
      updateComposer();
    }
  }

  function shortSpeech(text) {
    const value = String(text || "").trim();
    if (value.length <= 800) return value;
    let first = value.slice(0, 710);
    const end = Math.max(first.lastIndexOf(". "), first.lastIndexOf("! "), first.lastIndexOf("? "), first.lastIndexOf("\n"));
    if (end > 250) first = first.slice(0, end + 1);
    else first = first.slice(0, first.lastIndexOf(" ")).replace(/[,:;—-]+$/, "") + ".";
    return `${first} Продолжение есть в тексте.`;
  }
  async function speakReply(text) {
    if (!state.active || !state.audio) return;
    if (state.status && state.status.capabilities && state.status.capabilities.voice_output === false) { resumeListening(); return; }
    stopPlayback();
    const generation = state.speechGeneration;
    const controller = new AbortController(); state.speechController = controller;
    const context = state.audio;
    setMode("synthesizing");
    try {
      await window.JumaSpeech.playReply({
        text: shortSpeech(text), context, signal: controller.signal,
        fetchAudio: (chunk, signal) => api("/api/speech", {
          method: "POST", body: { text: chunk }, binary: true, signal, timeout: 75000,
        }),
        onState: (mode) => { if (generation === state.speechGeneration && state.active) setMode(mode); },
        onSource: (source) => { if (generation === state.speechGeneration) state.playback = source; },
      });
      if (state.active && generation === state.speechGeneration && context === state.audio) resumeListening();
    } catch (error) {
      if (controller.signal.aborted || generation !== state.speechGeneration) return;
      if (error.status === 401) { showLogin(error.message); return; }
      showNotice("Ответ готов и остался в разговоре. Сейчас не получилось его озвучить.");
      resumeListening();
    } finally { if (state.speechController === controller) state.speechController = null; }
  }

  function selectTab(tab) {
    if (!["talk", "connections", "things"].includes(tab)) return;
    if (tab !== "connections") window.JumaVoiceSettings.stop();
    if (tab !== "talk" && (state.active || state.mode === "starting")) {
      stopSession({ paused: true, message: "Разговор на паузе. Продолжить можно во вкладке «Разговор»." });
    }
    for (const name of ["talk", "connections", "things"]) {
      $(`tab-${name}`).setAttribute("aria-selected", String(name === tab));
      $(`panel-${name}`).hidden = name !== tab;
    }
  }

  function connectionState(status) {
    if (["ready", "connected", "ok", "active"].includes(status)) return ["Подключено", true];
    if (["error", "failed", "unavailable"].includes(status)) return ["Нужно проверить", false];
    if (["not_configured", "needs_setup", "disconnected", "not_connected", "missing", "disabled"].includes(status)) return ["Нужно подключить", false];
    if (status === "bot_only") return ["Работает бот", false];
    if (status === "configured") return ["Настроено", false];
    return ["Подключение не подтверждено", false];
  }
  function renderConnections(data) {
    const list = $("connections-list"); list.replaceChildren();
    window.JumaVoiceSettings.render(list, data, { api, refreshStatus, showNotice, safeMessage });
    window.JumaTelegramAccount.render(list, data, { api, refreshStatus, showNotice, safeMessage });
    const names = { calendar: "Google Календарь", telegram: "Telegram", max: "MAX", web: "Интернет", juma_students: "База JUMA" };
    const keys = ["calendar", "telegram", "max"];
    if (data.connections && data.connections.web) keys.push("web");
    if (data.connections && data.connections.juma_students) keys.push("juma_students");
    for (const key of keys) {
      if (key === "telegram" && data.telegram_account && data.telegram_account.transport_enabled) continue;
      const connection = data.connections && data.connections[key] || {};
      const [status, connected] = connectionState(connection.status);
      const card = element("article", "connection-card");
      const header = element("div", "connection-card-header");
      const serviceIcon = element("span", `service-icon ${key}`); serviceIcon.append(icon(key === "max" ? "message" : key === "web" ? "external" : key === "juma_students" ? "note" : key));
      const heading = element("div", "connection-card-heading");
      heading.append(element("h2", "", key === "telegram" ? "Telegram через бота" : connection.label || names[key]), element("span", `connection-status${connected ? " connected" : ""}`, status));
      header.append(serviceIcon, heading); card.append(header);
      const fallback = key === "calendar" ? "После подключения смогу смотреть планы и записывать встречи." :
        key === "telegram" ? "Этот помощник работает через Telegram. Для действий в чатах нужны отдельные подключения." :
        "Для работы с MAX нужно отдельно подключить бота и разрешить доступ к нужным чатам.";
      card.append(element("p", "", connection.description || fallback));
      if (key === "calendar") renderGoogleSetup(card, data, connected);
      if (key === "telegram") {
        const actions = element("div", "message-actions");
        const contact = element("a", "secondary-button", "Выбрать человека");
        contact.href = "https://t.me/jumaagent_bot?start=contact"; contact.target = "_blank"; contact.rel = "noopener noreferrer";
        contact.addEventListener("click", (event) => {
          if (isTelegram && typeof tg.openTelegramLink === "function") { event.preventDefault(); tg.openTelegramLink(contact.href); }
        });
        actions.append(contact);
        const link = element("a", "secondary-button", "Подключить группу");
        link.href = "https://t.me/jumaagent_bot?start=group"; link.target = "_blank"; link.rel = "noopener noreferrer";
        link.addEventListener("click", (event) => {
          if (isTelegram && typeof tg.openTelegramLink === "function") { event.preventDefault(); tg.openTelegramLink(link.href); }
        });
        actions.append(link); card.append(actions);
        if (connection.status === "connected") {
          card.append(element("p", "setup-hint", `Адресатов в каталоге: ${Number(connection.personal_chats) || 0}. ` +
            (connection.can_reply ? "Разрешение на ответы включено. Доступность конкретного диалога проверяет Telegram." : "Разрешение на ответы выключено. Включи его в настройках подключения бота.")));
        }
        card.append(element("p", "setup-hint", "Если разрешения уже выданы, но помощник не находит человека, выбери его кнопкой выше. Прежняя переписка при этом не загружается."));
        const details = element("details", "setup-details"); details.append(element("summary", "", "Подключить личные диалоги"));
        if (connection.secretary_mode === "requires_botfather") {
          details.append(element("p", "", "Сначала включи у @BotFather для @jumaagent_bot режим Secretary Mode — подключение бота к аккаунтам."));
          const botFather = element("a", "text-button", "Открыть BotFather");
          botFather.href = "https://t.me/BotFather"; botFather.target = "_blank"; botFather.rel = "noopener noreferrer";
          details.append(botFather);
        }
        details.append(element("p", "", "Открой настройки Telegram и найди раздел подключённых чат-ботов. Выбери @jumaagent_bot и разреши нужные личные диалоги. В разных версиях этот раздел может находиться в «Telegram для бизнеса»."));
        card.append(details);
      }
      if (key === "telegram") {
        const advanced = element("details", "setup-details");
        advanced.append(element("summary", "", "Дополнительное подключение через бота"), card);
        list.append(advanced);
      } else list.append(card);
    }
  }

  function renderGoogleSetup(card, data, connected) {
    if (connected) {
      const calendar = element("a", "text-button", "Открыть календарь");
      calendar.href = "https://calendar.google.com/"; calendar.target = "_blank"; calendar.rel = "noopener noreferrer"; card.append(calendar); return;
    }
    const oauth = data.google_oauth;
    if (!oauth || typeof oauth !== "object") return;
    if (isTelegram) {
      card.append(actionButton("Продолжить подключение в браузере", () => openBrowser("connections"), "secondary-button wide-button"));
      card.append(element("p", "setup-hint", "Google попросит разрешение в обычном браузере телефона."));
      return;
    }
    if (oauth.configured) {
      const connect = actionButton("Подключить Google", () => beginGoogle(connect), "secondary-button wide-button");
      card.append(connect); return;
    }
    const details = element("details", "setup-details"); details.append(element("summary", "", "Настроить подключение Google"));
    details.append(element("p", "", "Нужен файл настройки Google для этого помощника. Пароль от аккаунта вводить здесь не нужно."));
    const steps = element("ol", "setup-steps");
    steps.append(element("li", "", "В Google Cloud создай OAuth-клиент типа «Веб-приложение»."));
    const step = element("li", "", "Добавь этот адрес в разрешённые URI перенаправления:");
    const uri = element("code", "redirect-uri", typeof oauth.redirect_uri === "string" ? oauth.redirect_uri : "Адрес пока недоступен"); step.append(uri); steps.append(step);
    steps.append(element("li", "", "Скачай JSON-файл клиента на телефон и выбери его здесь. Затем Google предложит разрешить доступ к календарю."));
    details.append(steps);
    const cloud = element("a", "text-button", "Открыть настройки Google Cloud");
    cloud.href = "https://console.cloud.google.com/apis/credentials"; cloud.target = "_blank"; cloud.rel = "noopener noreferrer"; details.append(cloud);
    const label = element("label", "secondary-button wide-button file-button", "Выбрать файл Google");
    const input = document.createElement("input"); input.type = "file"; input.accept = ".json,application/json";
    input.setAttribute("aria-label", "JSON-файл клиента Google типа Веб-приложение");
    input.addEventListener("change", async () => {
      const file = input.files && input.files[0]; if (!file) return;
      input.disabled = true;
      try {
        if (file.size > 256 * 1024) throw new RequestError("Этот файл слишком большой. Выбери JSON-файл клиента Google.", 422);
        let parsed;
        try { parsed = JSON.parse(await file.text()); } catch (_) { throw new RequestError("Не получилось прочитать файл. Нужен JSON-файл клиента Google.", 422); }
        if (!parsed || typeof parsed !== "object" || !parsed.web) throw new RequestError("Нужен файл клиента Google типа «Веб-приложение».", 422);
        await api("/api/google/configure", { method: "POST", body: { client_json: parsed } });
        input.value = "";
        await refreshStatus(); showNotice("Настройка сохранена. Нажми «Подключить Google», чтобы разрешить доступ к календарю.");
      } catch (error) { showNotice(safeMessage(error, "Не удалось сохранить настройку. Проверь связь и попробуй ещё раз."), true); }
      finally { input.value = ""; input.disabled = false; }
    });
    label.append(input); details.append(label); card.append(details);
  }
  async function beginGoogle(button) {
    button.disabled = true;
    try {
      const result = await api("/api/google/start", { method: "POST", body: {} });
      const url = new URL(result.url);
      if (url.protocol !== "https:" || url.hostname !== "accounts.google.com") throw new Error("Invalid authorization origin");
      stopSession({ quiet: true }); location.assign(url.href);
    } catch (error) { showNotice(safeMessage(error, "Не получилось открыть Google. Попробуй ещё раз."), true); button.disabled = false; }
  }

  function dueLabel(value) {
    if (!value) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value).slice(0, 80);
    return new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "long", timeZone: "Europe/Moscow" }).format(date);
  }
  function noteRequest(note, action, values) {
    const key = `${note.id}:${action}`;
    const fingerprint = JSON.stringify(values);
    const previous = noteRequests.get(key);
    if (previous && previous.fingerprint === fingerprint) return previous.body;
    const body = { request_id: newID(), ...values };
    noteRequests.set(key, { fingerprint, body });
    return body;
  }
  async function copyNote(note, card) {
    const text = `${note.title || "Заметка"}\n\n${note.body || ""}`;
    try {
      if (!navigator.clipboard || !navigator.clipboard.writeText) throw new Error("clipboard unavailable");
      await navigator.clipboard.writeText(text);
      showNotice("Список скопирован. Его можно вставить в Заметки или отправить нужному человеку.");
    } catch (_) {
      let copy = card.querySelector(".note-copy-text");
      if (!copy) {
        copy = element("textarea", "note-copy-text");
        copy.readOnly = true; copy.rows = 7; copy.setAttribute("aria-label", "Текст для копирования");
        card.append(copy);
      }
      copy.value = text; copy.focus(); copy.select();
      showNotice("Телефон не разрешил автоматическое копирование. Текст выделен — нажми «Копировать» в меню выделения.");
    }
  }
  function birthdaySummary(summary) {
    const count = (key) => Math.max(0, Number(summary && summary[key]) || 0);
    const pieces = [`Даты добавлены: ${count("matched")} из ${count("total")}.`];
    if (count("existing")) pieces.push(`Уже были в списке: ${count("existing")}.`);
    if (count("missing")) pieces.push(`Не найдены: ${count("missing")}.`);
    if (count("ambiguous")) pieces.push(`Нужно выбрать ученика: ${count("ambiguous")}.`);
    if (count("invalid")) pieces.push(`Нужно проверить дату: ${count("invalid")}.`);
    return pieces.join(" ");
  }
  async function changeNote(note, action, values) {
    if (noteBusy.has(note.id)) return;
    // A status request started before a write must never redraw older note data
    // after that write completes. Invalidate once more when the result arrives.
    statusGeneration += 1;
    noteBusy.add(note.id); openNotes.add(note.id);
    renderThings(state.status || {});
    try {
      const result = await api(`/api/notes/${encodeURIComponent(note.id)}/${action}`, {
        method: "POST", body: noteRequest(note, action, values), timeout: 45000,
      });
      statusGeneration += 1;
      noteRequests.delete(`${note.id}:${action}`);
      if (action === "update") noteDrafts.delete(note.id);
      if (result.note && state.status && Array.isArray(state.status.notes)) {
        state.status.notes = state.status.notes.map((item) => item.id === note.id ? result.note : item);
      }
      showNotice(action === "birthdays" ? birthdaySummary(result.summary) : "Изменения сохранены в помощнике.");
      await refreshStatus();
    } catch (error) {
      // Reusing an identical request after a lost response must not apply it twice.
      if (error instanceof RequestError && error.status > 0) noteRequests.delete(`${note.id}:${action}`);
      showNotice(safeMessage(error, "Ответ не получен. Изменение могло сохраниться; обнови список или повтори тот же запрос."), true);
      if (error instanceof RequestError && error.status === 409) await refreshStatus();
    } finally {
      noteBusy.delete(note.id); renderThings(state.status || {});
    }
  }
  function renderNote(note, data) {
    const card = element("details", "note-card"), summary = element("summary");
    card.open = openNotes.has(note.id) || noteDrafts.has(note.id);
    card.addEventListener("toggle", () => { if (card.open) openNotes.add(note.id); else openNotes.delete(note.id); });
    summary.append(icon("note"), element("span", "", note.title || "Заметка"), icon("arrow", "note-chevron"));
    card.append(summary, element("div", "note-body", note.body || ""));
    const actions = element("div", "note-actions");
    const copy = actionButton("Копировать", () => copyNote(note, card));
    const edit = actionButton("Изменить", () => {
      noteDrafts.set(note.id, { title: note.title || "", body: note.body || "", revision: note.revision });
      openNotes.add(note.id); renderThings(state.status || {});
      const field = $("note-title-" + note.id); if (field) field.focus();
    });
    edit.disabled = noteBusy.has(note.id) || noteDrafts.has(note.id) || !note.revision;
    actions.append(copy, edit);
    if (data.connections && data.connections.juma_students) {
      const birthdays = actionButton(noteBusy.has(note.id) ? "Обновляю список…" : "Добавить даты рождения", () =>
        changeNote(note, "birthdays", { expected_revision: note.revision }));
      birthdays.disabled = noteBusy.has(note.id) || noteDrafts.has(note.id) || !note.revision ||
        data.connections.juma_students.status === "not_configured";
      actions.append(birthdays);
    }
    card.append(actions);
    const draft = noteDrafts.get(note.id);
    if (draft) {
      const editor = element("form", "note-editor");
      const titleLabel = element("label", "", "Название"), title = element("input");
      title.id = "note-title-" + note.id; title.value = draft.title; title.maxLength = 500; title.required = true;
      title.addEventListener("input", () => { draft.title = title.value; }); titleLabel.append(title);
      const bodyLabel = element("label", "", "Список или заметка"), body = element("textarea");
      body.value = draft.body; body.rows = 12; body.maxLength = 16000;
      body.addEventListener("input", () => { draft.body = body.value; }); bodyLabel.append(body);
      const save = element("button", "secondary-button", noteBusy.has(note.id) ? "Сохраняю…" : "Сохранить");
      save.type = "submit"; save.disabled = noteBusy.has(note.id);
      const cancel = actionButton("Закрыть без сохранения", () => {
        noteDrafts.delete(note.id); renderThings(state.status || {});
      }, "text-button");
      cancel.disabled = noteBusy.has(note.id); title.disabled = noteBusy.has(note.id); body.disabled = noteBusy.has(note.id);
      editor.addEventListener("submit", (event) => {
        event.preventDefault();
        if (!draft.title.trim()) { title.focus(); return; }
        changeNote(note, "update", { expected_revision: draft.revision, title: draft.title, body: draft.body });
      });
      editor.append(titleLabel, bodyLabel, save, cancel); card.append(editor);
    }
    return card;
  }
  function renderThings(data) {
    const tasks = Array.isArray(data.tasks) ? data.tasks : [];
    const notes = Array.isArray(data.notes) ? data.notes : [];
    $("tasks-count").textContent = String(tasks.length); $("notes-count").textContent = String(notes.length);
    $("tasks-list").replaceChildren(); $("notes-list").replaceChildren();
    for (const task of tasks) {
      const done = ["done", "completed"].includes(task.status);
      const card = element("article", `task-card${done ? " done" : ""}`);
      const check = actionButton("", () => {
        if (state.activeJob) { showNotice("Сначала завершу текущее поручение."); return; }
        selectTab("talk"); submitTurn({ text: `Отметь выполненной задачу ${task.id}: ${String(task.title || "").slice(0, 500)}` });
      }, "task-check");
      check.setAttribute("aria-label", done ? "Задача выполнена" : `Выполнено: ${String(task.title || "задача")}`);
      if (done) { check.disabled = true; check.append(icon("check")); }
      const details = element("div", "task-details"); details.append(element("p", "task-title", task.title || "Задача"));
      if (task.due) details.append(element("p", "task-due", `Срок: ${dueLabel(task.due)}`));
      card.append(check, details); $("tasks-list").append(card);
    }
    for (const note of notes) $("notes-list").append(renderNote(note, data));
    if (!tasks.length) renderEmpty($("tasks-list"), "checklist", "Пока без задач", "Скажи, что нужно сделать, — и задача появится здесь.");
    if (!notes.length) renderEmpty($("notes-list"), "note", "Место для важных мыслей", "Попроси сохранить идею, список или заметку.");
  }
  function renderEmpty(parent, symbol, heading, body) {
    const box = element("div", "empty-state"); box.append(icon(symbol), element("h2", "", heading), element("p", "", body)); parent.append(box);
  }
  function selectThings(tab) {
    state.thingsTab = tab;
    for (const name of ["tasks", "notes"]) {
      $(`things-${name}`).setAttribute("aria-selected", String(name === tab)); $(`${name}-list`).hidden = name !== tab;
    }
    $("add-thing").lastElementChild.textContent = tab === "tasks" ? "Добавить задачу" : "Добавить заметку";
  }

  async function openBrowser(tab = "talk") {
    $("browser-button").disabled = true;
    try {
      const result = await api("/api/browser-link", { method: "POST", body: {} });
      const url = new URL(result.url, location.origin);
      if (url.origin !== location.origin || url.protocol !== "https:") throw new Error("Invalid handoff origin");
      const hash = new URLSearchParams(url.hash.slice(1)); hash.set("tab", tab); url.hash = hash.toString();
      state.browserURL = url.href; $("browser-open-link").href = state.browserURL;
      $("copy-browser-link").textContent = "Скопировать личную ссылку";
      if (typeof $("browser-dialog").showModal === "function") $("browser-dialog").showModal();
      else $("browser-dialog").setAttribute("open", "");
    } catch (error) { showNotice(safeMessage(error, "Не удалось подготовить ссылку. Попробуй ещё раз."), true); }
    finally { $("browser-button").disabled = false; }
  }

  $("login-button").addEventListener("click", login);
  $("dismiss-notice").addEventListener("click", clearNotice);
  $("start-button").addEventListener("click", startSession);
  $("end-button").addEventListener("click", () => stopSession());
  $("interrupt-button").addEventListener("click", () => { stopPlayback(); resumeListening(); });
  $("pending-button").addEventListener("click", () => { if (state.activeJob) { setMode("processing"); startPolling(state.activeJob); } });
  $("message-input").addEventListener("input", () => {
    const value = $("message-input").value;
    $("message-input").rows = Math.min(4, Math.max(1, value.split("\n").length + Math.floor(value.length / 45)));
    updateComposer();
  });
  $("text-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = $("message-input").value.trim();
    if (!text || state.activeJob) return;
    $("message-input").value = ""; $("message-input").rows = 1;
    await submitTurn({ text }); updateComposer();
  });
  $("message-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); $("text-form").requestSubmit(); }
  });
  document.querySelectorAll("[data-prompt]").forEach((button) => button.addEventListener("click", () => {
    $("message-input").value = button.dataset.prompt; $("message-input").focus(); updateComposer();
  }));
  document.querySelectorAll("[data-tab]").forEach((button) => button.addEventListener("click", () => selectTab(button.dataset.tab)));
  $("things-tasks").addEventListener("click", () => selectThings("tasks"));
  $("things-notes").addEventListener("click", () => selectThings("notes"));
  $("add-thing").addEventListener("click", () => {
    selectTab("talk"); $("message-input").value = state.thingsTab === "tasks" ? "Запиши задачу: " : "Сохрани заметку: ";
    $("message-input").focus(); updateComposer();
  });
  $("refresh-connections").addEventListener("click", async () => {
    $("refresh-connections").disabled = true; await refreshStatus(); $("refresh-connections").disabled = false;
  });
  $("browser-button").addEventListener("click", () => openBrowser());
  $("close-browser-dialog").addEventListener("click", () => {
    if (typeof $("browser-dialog").close === "function") $("browser-dialog").close();
    else $("browser-dialog").removeAttribute("open");
  });
  $("browser-open-link").addEventListener("click", (event) => {
    if (isTelegram && typeof tg.openLink === "function" && state.browserURL) { event.preventDefault(); tg.openLink(state.browserURL); }
    stopSession({ quiet: true });
  });
  $("copy-browser-link").addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(state.browserURL); $("copy-browser-link").textContent = "Ссылка скопирована"; }
    catch (_) { $("copy-browser-link").textContent = "Нажми и удерживай кнопку «Открыть в браузере», чтобы скопировать ссылку"; }
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && (state.active || state.mode === "starting")) stopSession({ paused: true, message: "Разговор на паузе. Вернись и нажми «Продолжить разговор»." });
  });
  window.addEventListener("pagehide", () => stopSession({ quiet: true }));
  window.addEventListener("offline", () => {
    if (state.authenticated) showNotice("Пропало соединение. Начатое поручение может продолжать выполняться на сервере.", true);
  });

  let bootRunning = false;
  let sdkRetryPending = false;
  let telegramPrepared = false;
  function prepareTelegram() {
    if (!isTelegram || telegramPrepared) return;
    telegramPrepared = true;
    try {
      tg.ready(); tg.expand();
      if (typeof tg.setHeaderColor === "function") tg.setHeaderColor("#0b0e18");
      if (typeof tg.setBackgroundColor === "function") tg.setBackgroundColor("#0b0e18");
      if (typeof tg.onEvent === "function") tg.onEvent("deactivated", () => {
        if (state.active || state.mode === "starting") stopSession({ paused: true, message: "Разговор на паузе. Нажми «Продолжить разговор», когда вернёшься." });
      });
    } catch (_) { /* Older Telegram versions may lack presentation helpers. */ }
  }
  async function boot() {
    if (bootRunning) return;
    bootRunning = true;
    tg = window.Telegram && window.Telegram.WebApp;
    isTelegram = Boolean(tg && tg.initData);
    prepareTelegram();
    // A magic link is exchanged only after the owner's tap. Merely opening or
    // previewing it must not consume the one-time token before Safari can use it.
    if (loginToken) { showLogin(); bootRunning = false; return; }
    if (isTelegram) {
      try {
        const result = await api("/api/telegram", { method: "POST", body: { init_data: tg.initData } });
        state.csrf = result.csrf_token || "";
      } catch (error) { showLogin(safeMessage(error, "Не удалось войти через Telegram. Открой личную ссылку из бота.")); bootRunning = false; return; }
    }
    await refreshStatus({ resume: true, initial: true });
    bootRunning = false;
    if (sdkRetryPending && !state.authenticated && !loginToken) {
      sdkRetryPending = false; await boot();
    }
  }
  $("telegram-sdk").addEventListener("load", () => {
    tg = window.Telegram && window.Telegram.WebApp;
    isTelegram = Boolean(tg && tg.initData);
    prepareTelegram();
    if (isTelegram && !state.authenticated && !loginToken) {
      if (bootRunning) sdkRetryPending = true;
      else boot().catch(() => {});
    }
    else if (state.authenticated) $("browser-button").hidden = !isTelegram;
  });
  boot().catch(() => showLogin("Не получилось загрузить помощника. Открой его через Telegram ещё раз."));
})();

