/* Exercise real capture code with synthetic microphone frames, no browser/network. */
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8");
const captureCode = source.slice(source.indexOf("  function processAudio(event)"), source.indexOf("  function jobID(job)"));

function microphone({ clarification = false, rate = 48000, mode = "listening" } = {}) {
  const sent = [], state = { active: true, mode, cooldownUntil: 0, noiseFloor: 0.004,
    audio: { sampleRate: rate }, awaitingClarification: clarification };
  const resetVAD = () => { state.vad = { pre: [], preSamples: 0, chunks: [], frames: 0,
    voiced: 0, silence: 0, recording: false }; };
  resetVAD();
  const context = vm.createContext({ state, Float32Array, ArrayBuffer, DataView, Blob,
    SAMPLE_RATE: 16000, MAX_RECORD_SECONDS: 30, performance: { now: () => 1 },
    $: () => ({}), resetVAD, setMode: (value) => { state.mode = value; }, showNotice: () => {},
    submitTurn: async (turn) => { sent.push(turn); } });
  vm.runInContext(captureCode + "\nthis.feed = processAudio;", context);
  function samples(seconds, amplitude) {
    for (let count = 0; count < seconds * rate; count += 2048) {
      const input = new Float32Array(2048).fill(amplitude), output = new Float32Array(2048);
      context.feed({ inputBuffer: { getChannelData: () => input }, outputBuffer: { getChannelData: () => output } });
    }
  }
  return { sent, samples };
}

test("short clarification reaches recognition at both phone sample rates", async () => {
  for (const rate of [44100, 48000]) {
    const mic = microphone({ clarification: true, rate });
    mic.samples(0.25, 0); mic.samples(0.22, 0.08); mic.samples(0.9, 0);
    assert.equal(mic.sent.length, 1);
    const wav = new DataView(await mic.sent[0].wav.arrayBuffer());
    assert.equal(wav.getUint32(24, true), 16000);
    assert.equal(mic.sent[0].wav.type, "audio/wav");
  }
});

test("same short sound is not a new task outside a clarification", () => {
  const mic = microphone();
  mic.samples(0.22, 0.08); mic.samples(0.9, 0);
  assert.equal(mic.sent.length, 0);
});

test("noise bursts and assistant playback do not submit turns", () => {
  const burst = microphone({ clarification: true });
  burst.samples(0.06, 0.08); burst.samples(0.9, 0);
  assert.equal(burst.sent.length, 0);
  const playing = microphone({ clarification: true, mode: "speaking" });
  playing.samples(0.7, 0.08); playing.samples(1, 0);
  assert.equal(playing.sent.length, 0);
});
