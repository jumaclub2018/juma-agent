/* Independent live audio mode. No provider credential or automatic reconnect. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const targetRate = 24000;
  let generation = 0, current = null, available = false, token = "", edited = false;

  function status(text) { $("live-state").textContent = text; }
  function configure(data) {
    available = Boolean(data && data.configured);
    $("live-open").hidden = !available;
  }

  function resampler(rate) {
    let count = 0, sum = 0, phase = 0;
    return (samples) => {
      const result = [];
      for (let i = 0; i < samples.length; i++) {
        const x = samples[i];
        sum += x; count++; phase += targetRate;
        if (phase >= rate) {
          const value = Math.max(-1, Math.min(1, sum / count));
          result.push(value < 0 ? value * 32768 : value * 32767);
          phase -= rate; sum = 0; count = 0;
          while (phase >= rate) { result.push(value < 0 ? value * 32768 : value * 32767); phase -= rate; }
        }
      }
      const bytes = new ArrayBuffer(result.length * 2), view = new DataView(bytes);
      for (let i = 0; i < result.length; i++) view.setInt16(i * 2, result[i], true);
      return bytes;
    };
  }

  function clean(s) {
    if (!s) return;
    if (s.stream) s.stream.getTracks().forEach(t => t.stop());
    for (const n of [s.source, s.processor, s.silent]) {
      if (n) { try { n.disconnect(); } catch (_) {} }
    }
    for (const n of s.playing) { try { n.stop(); } catch (_) {} }
    s.playing.clear();
    if (s.socket) { try { s.socket.close(); } catch (_) {} }
    if (s.audio) { try { s.audio.close().catch(() => {}); } catch (_) {} }
  }

  function stop(message) {
    ++generation;
    const s = current; current = null;
    if (s && s.socket && s.socket.readyState === WebSocket.OPEN) {
      try { s.socket.send(JSON.stringify({type:"stop"})); } catch (_) {}
    }
    clean(s);
    token = ""; edited = false; $("live-review").hidden = true;
    $("live-start").hidden = false; $("live-start").disabled = false;
    $("live-stop").hidden = true; $("live-voice").disabled = false;
    status(message || "Разговор завершён. Микрофон выключен.");
  }

  function play(s, bytes) {
    if (!s.audio || bytes.byteLength % 2 || !bytes.byteLength) return;
    const view = new DataView(bytes), buffer = s.audio.createBuffer(1, bytes.byteLength / 2, targetRate);
    const samples = buffer.getChannelData(0);
    for (let i = 0; i < samples.length; i++) samples[i] = view.getInt16(i * 2, true) / 32768;
    const now = s.audio.currentTime;
    if (s.next > now + 5) { stop("Звук запаздывает из-за связи. Открой разговор заново."); return; }
    const source = s.audio.createBufferSource();
    source.buffer = buffer; source.connect(s.audio.destination);
    s.playing.add(source);
    source.onended = () => { s.playing.delete(source); try { source.disconnect(); } catch (_) {} };
    s.next = Math.max(now + .04, s.next);
    source.start(s.next);
    s.next += buffer.duration;
  }

  function resultCard(outcome) {
    const p = document.createElement("p");
    p.textContent = outcome.text || "Нет подтверждённого результата.";
    $("live-result").replaceChildren(p);
    for (const c of (outcome.call_contacts || []).slice(0,3)) {
      if (!/^\+[1-9]\d{7,14}$/.test(c.phone || "")) continue;
      const link = document.createElement("a");
      link.className = "primary-button wide-button"; link.href = "tel:" + c.phone;
      link.textContent = "Позвонить: " + c.name + " " + c.phone; $("live-result").append(link);
    }
    for (const source of (outcome.sources || []).slice(0, 5)) {
      try {
        const url = new URL(source.url);
        if (!["https:", "http:"].includes(url.protocol)) continue;
        const link = document.createElement("a"); link.href = url.href; link.target = "_blank";
        link.rel = "noopener noreferrer"; link.textContent = source.title || "Источник";
        $("live-result").append(link, document.createElement("br"));
      } catch (_) {}
    }
  }

  function receive(s, event) {
    if (current !== s) return;
    if (event.data instanceof ArrayBuffer) { play(s, event.data); return; }
    let data; try { data = JSON.parse(event.data); } catch (_) { return; }
    if (data.type === "ready") {
      s.ready = true; status("На связи. Говори — слушаю и отвечаю.");
    } else if (data.type === "caption") {
      const id = data.role === "user" ? "live-user" : "live-assistant";
      const field = $(id);
      if (s.lastRole !== data.role) field.textContent = "";
      field.textContent = (field.textContent + data.text).slice(-1800);
      s.lastRole = data.role;
    } else if (data.type === "draft") {
      const isNew = token !== data.token;
      if (isNew) { token = data.token; edited = false; }
      if (!edited) {
        $("live-command").value = data.text || "";
        const preview = data.preview;
        const el = $("live-send-preview");
        el.hidden = !preview;
        el.textContent = preview ? "Кому: " + preview.recipient + " · " +
          (preview.platform === "telegram" ? "Telegram" : "MAX") + "\nТекст: " + preview.body : "";
      }
      $("live-review").hidden = false;
      if (isNew) status("Проверь текст поручения и нажми «Выполнить».");
    } else if (data.type === "working") {
      token = ""; $("live-review").hidden = true; status("Выполняю поручение…");
    } else if (data.type === "result") {
      token = ""; $("live-review").hidden = true;
      resultCard(data.outcome || {});
      status(data.outcome && data.outcome.kind === "question" ? "Ответь только на уточнение, не повторяй всё поручение." : "На связи. Можно продолжать.");
    } else if (data.type === "notice") {
      status(data.message || "Результат доступен на экране.");
    } else if (data.type === "error" || data.type === "ending") {
      stop(data.message || "Соединение завершено.");
    }
  }

  async function start() {
    if (!available || current) return;
    if ($("start-button").hidden || $("start-button").disabled) {
      status("Сначала заверши обычный разговор."); return;
    }
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      status("Микрофон недоступен. Открой помощника в Safari."); return;
    }
    const g = ++generation, s = {playing:new Set(), ready:false, next:0};
    current = s; $("live-start").disabled = true; $("live-start").hidden = true;
    $("live-stop").hidden = false; $("live-voice").disabled = true;
    $("live-user").textContent = ""; $("live-assistant").textContent = "";
    $("live-result").replaceChildren(); status("Подключаю микрофон и голос OpenAI…");
    try {
      s.audio = new Audio();
      await s.audio.resume();
      const stream = await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,
        echoCancellation:true, noiseSuppression:true, autoGainControl:true},video:false});
      if (g !== generation) { stream.getTracks().forEach(t => t.stop()); return; }
      s.stream = stream;
      stream.getAudioTracks().forEach(t => t.addEventListener("ended", () => {
        if (current === s) stop("Микрофон отключён.");
      }));
      const response = await fetch("/api/status", {credentials:"same-origin", cache:"no-store"});
      if (!response.ok) throw new Error("Сессия входа истекла. Открой помощника через Telegram заново.");
      const config = await response.json();
      if (g !== generation) return;
      if (!config.live_voice || !config.live_voice.configured) throw new Error("Ключ OpenAI не настроен.");
      if (config.live_voice.remaining_seconds < 330) throw new Error("Лимит голосовых сеансов исчерпан.");
      const url = new URL("/api/live/ws", location.href);
      url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      s.socket = new WebSocket(url.href); s.socket.binaryType = "arraybuffer";
      s.socket.onopen = () => {
        if (current === s) s.socket.send(JSON.stringify({type:"start",csrf:config.csrf_token,voice:$("live-voice").value}));
      };
      s.socket.onmessage = event => receive(s, event);
      s.socket.onerror = () => { if (current === s) stop("Не удалось подключить живой голос. Проверь интернет или открой Safari."); };
      s.socket.onclose = () => { if (current === s) stop("Голосовой сеанс закрыт. Можно начать новый."); };
      const convert = resampler(s.audio.sampleRate);
      s.source = s.audio.createMediaStreamSource(stream);
      s.processor = s.audio.createScriptProcessor(2048, 1, 1);
      s.silent = s.audio.createGain(); s.silent.gain.value = 0;
      s.source.connect(s.processor); s.processor.connect(s.silent); s.silent.connect(s.audio.destination);
      s.processor.onaudioprocess = event => {
        if (current !== s || !s.ready || s.socket.readyState !== WebSocket.OPEN) return;
        if (s.socket.bufferedAmount > 128000) { stop("Связь слишком медленная для живого голоса."); return; }
        const data = convert(event.inputBuffer.getChannelData(0));
        if (data.byteLength) s.socket.send(data);
      };
      setTimeout(() => { if (current === s && !s.ready) stop("OpenAI не успел открыть разговор. Попробуй ещё раз."); }, 25000);
    } catch (error) {
      if (current === s) stop(error && error.name === "NotAllowedError" ? "Разреши доступ к микрофону." : "Не удалось начать голосовой разговор. Проверь подключение.");
    }
  }

  function command(kind) {
    const s = current, value = $("live-command").value.trim();
    if (!s || !token || !s.ready || s.socket.readyState !== WebSocket.OPEN || kind === "confirm" && !value) return;
    const message = {type:kind, token};
    if (kind === "confirm") message.text = value;
    s.socket.send(JSON.stringify(message));
    token = ""; $("live-review").hidden = true;
    if (kind === "confirm") status("Поручение передано…");
    else status("Поручение отменено.");
  }

  $("live-open").addEventListener("click", () => {
    if ($("start-button").hidden || $("start-button").disabled) {
      status("Сначала заверши обычный разговор.");
      $("live-dialog").showModal(); return;
    }
    status("Готова к разговору. Выбери голос и нажми «Начать разговор».");
    $("live-dialog").showModal();
  });
  $("live-close").addEventListener("click", () => { stop(); $("live-dialog").close(); });
  $("live-dialog").addEventListener("close", () => { if (current) stop(); });
  $("live-start").addEventListener("click", start);
  $("live-stop").addEventListener("click", () => stop());
  $("live-confirm").addEventListener("click", () => command("confirm"));
  $("live-cancel").addEventListener("click", () => command("cancel"));
  $("live-command").addEventListener("input", () => { edited = true; $("live-send-preview").hidden = true; });
  document.addEventListener("visibilitychange", () => { if (document.hidden && current) stop("Разговор завершён: приложение свёрнуто."); });
  window.addEventListener("pagehide", () => { if (current) stop(); });
  window.JumaLive = {configure};
})();
