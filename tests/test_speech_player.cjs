"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { splitSpeech, playReply } = require("../web/speech-player.js");

const tick = () => new Promise((resolve) => setImmediate(resolve));
function deferred() { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; }
function fixture() {
  const sources = [], calls = [], pending = [];
  const context = {
    destination: {}, resume: async () => {}, decodeAudioData: async (bytes) => ({ bytes }),
    createBufferSource() {
      const source = { started: false, stopped: false, connect() {}, disconnect() {},
        start() { this.started = true; }, stop() { this.stopped = true; }, end() { if (this.onended) this.onended(); } };
      sources.push(source); return source;
    },
  };
  const controller = new AbortController();
  const states = [];
  const input = {
    text: "Первая фраза уже готова. " + "Уточнение о результате и необходимые подробности. ".repeat(12),
    context, signal: controller.signal, onState: (state) => states.push(state),
    fetchAudio: (chunk, signal) => {
      const d = deferred(); calls.push({ chunk, signal }); pending.push(d); return d.promise;
    },
  };
  return { input, controller, context, sources, calls, pending, states };
}

test("chunks preserve the reply and keep the first part short", () => {
  const text = "Не удалось отправить сообщение. " + "Адресата нужно уточнить по имени и фамилии. ".repeat(15);
  const parts = splitSpeech(text);
  assert.equal(parts[0], "Не удалось отправить сообщение.");
  assert.ok(parts[0].length <= 160);
  assert.ok(parts.every((part) => part.length <= 240));
  assert.equal(parts.join(" "), text.trim());
  assert.deepEqual(splitSpeech(""), []);
  assert.equal(splitSpeech("я".repeat(800)).join("").length, 800);
});

test("starts first audio while second is loading; prefetch is bounded to one", async () => {
  const f = fixture();
  const run = playReply(f.input);
  assert.equal(f.calls.length, 1);
  f.pending[0].resolve(new ArrayBuffer(16)); await tick();
  assert.equal(f.sources.length, 1); assert.equal(f.sources[0].started, true);
  assert.equal(f.calls.length, 2);
  f.pending[1].resolve(new ArrayBuffer(16)); await tick();
  assert.equal(f.calls.length, 2); assert.equal(f.sources.length, 1);
  const total = splitSpeech(f.input.text).length;
  for (let index = 0; index < total; index += 1) {
    if (f.pending[index + 1]) f.pending[index + 1].resolve(new ArrayBuffer(16));
    f.sources[index].end(); await tick();
  }
  await run;
  assert.equal(f.sources.length, total);
  assert.ok(f.sources.every((source) => source.started));
});

test("cancelling while audio downloads never starts stale audio", async () => {
  const f = fixture(); const run = playReply(f.input);
  const rejected = assert.rejects(run, { name: "AbortError" });
  f.controller.abort();
  await rejected;
  assert.equal(f.sources.length, 0); assert.equal(f.calls.length, 1);
});

test("interrupt stops playback and queued prefetch cannot speak later", async () => {
  const f = fixture(); const run = playReply(f.input);
  const rejected = assert.rejects(run, { name: "AbortError" });
  f.pending[0].resolve(new ArrayBuffer(16)); await tick();
  f.controller.abort(); await rejected;
  f.pending[1].resolve(new ArrayBuffer(16)); await tick();
  assert.equal(f.sources[0].stopped, true);
  assert.equal(f.sources.length, 1); assert.equal(f.calls.length, 2);
});

test("prefetch failure is handled after current phrase ends", async () => {
  const f = fixture(); const run = playReply(f.input);
  const rejected = assert.rejects(run, /network unavailable/);
  f.pending[0].resolve(new ArrayBuffer(16)); await tick();
  f.pending[1].reject(new Error("network unavailable")); await tick();
  assert.equal(f.sources[0].started, true);
  f.sources[0].end(); await rejected;
  assert.equal(f.sources.length, 1);
});

test("cancellation while iPhone audio resumes prevents starting a source", async () => {
  const f = fixture(), resumed = deferred();
  f.context.resume = () => resumed.promise;
  const run = playReply(f.input), rejected = assert.rejects(run, { name: "AbortError" });
  f.pending[0].resolve(new ArrayBuffer(16)); await tick();
  f.controller.abort(); await rejected;
  assert.equal(f.sources.length, 0);
});

test("cancellation also finishes when the browser decoder never returns", async () => {
  const f = fixture();
  f.context.decodeAudioData = () => new Promise(() => {});
  const run = playReply(f.input), rejected = assert.rejects(run, { name: "AbortError" });
  f.pending[0].resolve(new ArrayBuffer(16)); await tick();
  f.controller.abort(); await rejected;
  assert.equal(f.sources.length, 0);
});
