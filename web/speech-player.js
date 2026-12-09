/* Play verified reply text a phrase at a time, keeping just one phrase ahead. */
((root) => {
  "use strict";

  function splitSpeech(text) {
    let remaining = String(text || "").replace(/\s+/g, " ").trim();
    const chunks = [];
    while (remaining) {
      const limit = chunks.length ? 240 : 160;
      if (remaining.length <= limit) { chunks.push(remaining); break; }
      const head = remaining.slice(0, limit + 1);
      const endings = Array.from(head.matchAll(/[.!?][»”"\)]*(?=\s)/g));
      let end = endings.length ? endings[0].index + endings[0][0].length : 0;
      if (!end) {
        const pause = Math.max(head.lastIndexOf(", "), head.lastIndexOf("; "), head.lastIndexOf(": "));
        end = pause >= 60 ? pause + 1 : head.lastIndexOf(" ");
      }
      if (end < 1) end = limit;
      chunks.push(remaining.slice(0, end).trim());
      remaining = remaining.slice(end).trim();
    }
    return chunks;
  }

  function abortError() { const error = new Error("Speech cancelled"); error.name = "AbortError"; return error; }
  function check(signal) { if (signal.aborted) throw abortError(); }
  function abortable(promise, signal) {
    return new Promise((resolve, reject) => {
      const cancel = () => { signal.removeEventListener("abort", cancel); reject(abortError()); };
      signal.addEventListener("abort", cancel, { once: true });
      Promise.resolve(promise).then((value) => {
        signal.removeEventListener("abort", cancel); resolve(value);
      }, (error) => { signal.removeEventListener("abort", cancel); reject(error); });
      if (signal.aborted) cancel();
    });
  }

  async function playReply({ text, context, signal, fetchAudio, onState = () => {}, onSource = () => {} }) {
    const chunks = splitSpeech(text);
    if (!chunks.length) return;
    const load = async (chunk) => {
      check(signal);
      const bytes = await abortable(fetchAudio(chunk, signal), signal);
      check(signal);
      const buffer = await abortable(context.decodeAudioData(bytes), signal);
      check(signal);
      return buffer;
    };
    // Capture failures immediately: a prefetch can fail while the previous
    // phrase is still playing. It must not cause an unhandled rejection.
    const preload = (chunk) => load(chunk).then((buffer) => ({ buffer }), (error) => ({ error }));
    let pending = preload(chunks[0]);
    for (let index = 0; index < chunks.length; index += 1) {
      onState("synthesizing");
      const next = await abortable(pending, signal);
      check(signal);
      if (next.error) throw next.error;
      await abortable(context.resume(), signal);
      check(signal);
      const source = context.createBufferSource();
      source.buffer = next.buffer; source.connect(context.destination);
      const ended = new Promise((resolve, reject) => {
        let settled = false;
        const finish = (error) => {
          if (settled) return;
          settled = true; source.onended = null;
          signal.removeEventListener("abort", cancel);
          try { source.disconnect(); } catch (_) { /* Already detached. */ }
          onSource(null);
          error ? reject(error) : resolve();
        };
        const cancel = () => {
          try { source.stop(); } catch (_) { /* Already stopped. */ }
          finish(abortError());
        };
        source.onended = () => finish();
        signal.addEventListener("abort", cancel, { once: true });
        onSource(source); onState("speaking");
        try { source.start(); } catch (error) { finish(error); }
      });
      if (index + 1 < chunks.length && !signal.aborted) pending = preload(chunks[index + 1]);
      await ended;
      check(signal);
    }
  }

  const api = { splitSpeech, playReply };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.JumaSpeech = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
