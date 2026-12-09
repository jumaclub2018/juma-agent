import asyncio
import io
import math
import struct
import subprocess
import tempfile
import threading
import types
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from personal.speech import (
    DEFAULT_MODEL_PATH,
    FFMPEG_PATH,
    MAX_SPEECH_CHARS,
    SpeechError,
    SpeechSynthesizer,
    _cpu_thread_count,
    prepare_speech_text,
)


OGG_BYTES = b"OggS" + b"\x00" * 24 + b"OpusHead" + b"\x00" * 50


class SpeechTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ru_RU-irina-medium.onnx"
        self.path.write_bytes(b"mock-model")
        Path(str(self.path) + ".json").write_text(
            '{"phoneme_type":"espeak","espeak":{"voice":"ru"},"audio":{"sample_rate":22050}}',
            encoding="utf-8",
        )
        self.addCleanup(self.tmp.cleanup)

    def fake_voice(self, calls=None):
        def synthesize(text, output):
            if calls is not None:
                calls.append(text)
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(22050)
            samples = b"".join(
                struct.pack("<h", int(4000 * math.sin(2 * math.pi * 440 * i / 22050)))
                for i in range(2205)
            )
            output.writeframes(samples)

        return types.SimpleNamespace(synthesize_wav=synthesize)

    async def test_warmup_loads_local_cpu_model_once(self):
        calls = []

        def load(*args, **kwargs):
            calls.append((args, kwargs))
            return "fixture-session"

        class Options:
            def __init__(self):
                self.entries = {}

            def add_session_config_entry(self, key, value):
                self.entries[key] = value

        voice_args = []
        def voice(**kwargs):
            voice_args.append(kwargs)
            return self.fake_voice()

        module = types.SimpleNamespace(PiperVoice=voice, PiperConfig=types.SimpleNamespace(from_dict=lambda value: value))
        ort = types.SimpleNamespace(SessionOptions=Options, InferenceSession=load,
            ExecutionMode=types.SimpleNamespace(ORT_SEQUENTIAL="sequential"))
        with patch("personal.speech._cpu_thread_count", return_value=2):
            speech = SpeechSynthesizer(str(self.path))
        with patch.dict("sys.modules", {"piper_tts": module, "onnxruntime": ort}):
            first = await speech.warmup()
            second = await speech.warmup()
        self.assertEqual(first["status"], "ready")
        self.assertEqual(first["format"], "ogg")
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], (str(self.path),))
        self.assertEqual(calls[0][1]["providers"], ["CPUExecutionProvider"])
        options = calls[0][1]["sess_options"]
        self.assertEqual(options.intra_op_num_threads, 2)
        self.assertEqual(options.inter_op_num_threads, 1)
        self.assertEqual(options.execution_mode, "sequential")
        self.assertEqual(options.entries, {"session.intra_op.allow_spinning": "0", "session.inter_op.allow_spinning": "0"})
        self.assertEqual(voice_args[0]["session"], "fixture-session")
        self.assertEqual(voice_args[0]["download_dir"], self.path.parent)
        self.assertEqual(first["cpu_threads"], 2)
        self.assertEqual(DEFAULT_MODEL_PATH, "/opt/tts/ru_RU-irina-medium.onnx")

    def test_cpu_count_respects_v2_quotas_instead_of_host_core_count(self):
        root = Path(self.tmp.name)
        proc = root / "proc-cgroup"
        proc.write_text("0::/\n")
        with patch("personal.speech.os.sched_getaffinity", return_value=set(range(64))):
            for quota, expected in [("200000 100000", 2), ("100000 100000", 1),
                                    ("50000 100000", 1), ("max 100000", 2), ("bad", 2)]:
                with self.subTest(quota=quota):
                    (root / "cpu.max").write_text(quota)
                    self.assertEqual(_cpu_thread_count(root, proc), expected)

    def test_cpu_count_respects_nested_parent_quota_and_affinity(self):
        root = Path(self.tmp.name)
        (root / "cpu.max").write_text("max 100000")
        (root / "service" / "worker").mkdir(parents=True)
        (root / "service" / "cpu.max").write_text("100000 100000")
        (root / "service" / "worker" / "cpu.max").write_text("max 100000")
        proc = root / "proc-cgroup"
        proc.write_text("0::/service/worker\n")
        with patch("personal.speech.os.sched_getaffinity", return_value=set(range(64))):
            self.assertEqual(_cpu_thread_count(root, proc), 1)
        proc.write_text("0::/\n")
        with patch("personal.speech.os.sched_getaffinity", return_value={0}):
            self.assertEqual(_cpu_thread_count(root, proc), 1)

    def test_cpu_count_respects_legacy_cgroup_quota(self):
        root = Path(self.tmp.name)
        (root / "cpu" / "service").mkdir(parents=True)
        (root / "cpu" / "service" / "cpu.cfs_quota_us").write_text("100000")
        (root / "cpu" / "service" / "cpu.cfs_period_us").write_text("100000")
        proc = root / "proc-cgroup"
        proc.write_text("2:cpu,cpuacct:/service\n")
        with patch("personal.speech.os.sched_getaffinity", return_value=set(range(64))):
            self.assertEqual(_cpu_thread_count(root, proc), 1)

    async def test_warmup_exercises_real_synthesis_path_once(self):
        spoken = []
        speech = SpeechSynthesizer(str(self.path))
        speech._voice = self.fake_voice(spoken)
        first = await speech.warmup()
        second = await speech.warmup()
        self.assertEqual(first, second)
        self.assertEqual(first["voice"], "ru_RU-irina-medium")
        self.assertEqual(spoken, ["Я готова помочь.",
                                 "Я готова помочь. Скажи, что нужно сделать, и я проверю результат."])

    async def test_failed_warmup_never_reports_ready_on_retry(self):
        def malformed(text, output):
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(22050)
            output.writeframes(b"\0" * 400)

        speech = SpeechSynthesizer(str(self.path))
        speech._voice = types.SimpleNamespace(synthesize_wav=malformed)
        for _ in range(2):
            with self.assertRaises(SpeechError):
                await speech.warmup()
        self.assertFalse(speech._warmed)

    async def test_missing_model_never_triggers_download_or_loader(self):
        module = types.SimpleNamespace(PiperVoice=types.SimpleNamespace(load=lambda *a, **k: self.fail("No model download or loader should run")))
        with patch.dict("sys.modules", {"piper_tts": module}), self.assertRaises(SpeechError):
            await SpeechSynthesizer(str(self.path.parent / "missing.onnx")).warmup()

    async def test_nonlocal_and_nonrussian_models_are_rejected(self):
        with self.assertRaises(SpeechError):
            await SpeechSynthesizer("https://example.org/model.onnx").warmup()
        Path(str(self.path) + ".json").write_text('{"phoneme_type":"g2pw","espeak":{"voice":"zh"}}')
        with self.assertRaises(SpeechError):
            await SpeechSynthesizer(str(self.path)).warmup()

    def test_spoken_text_removes_markup_urls_and_emoji(self):
        result = prepare_speech_text("✅ **Записал встречу.** [Открыть календарь](https://calendar.google.com/event?id=private).\n- Расходы: 1500 ₽.\nhttps://secret.example/token\n`готово`")
        self.assertIn("Записал встречу", result)
        self.assertIn("Открыть календарь", result)
        self.assertIn("1500 рублей", result)
        self.assertNotIn("https", result)
        self.assertNotIn("private", result)
        self.assertNotIn("secret", result)
        self.assertNotIn("**", result)
        self.assertNotIn("✅", result)
        self.assertNotIn("`", result)

    def test_code_and_email_stay_in_text_instead_of_being_spelled(self):
        result = prepare_speech_text("Ответ для user@example.com. ```sh\nrm -rf /\n``` Всё готово.")
        self.assertNotIn("user@", result)
        self.assertNotIn("rm", result)
        self.assertIn("Код оставил в тексте", result)

    async def test_invalid_or_long_text_never_starts_inference(self):
        speech = SpeechSynthesizer(str(self.path))
        speech._voice = types.SimpleNamespace(synthesize_wav=lambda *a, **k: self.fail("Inference must not run"))
        for value in ("", "  ", "✅", "x" * (MAX_SPEECH_CHARS + 1), None):
            with self.subTest(value_type=type(value).__name__), self.assertRaises(SpeechError):
                await speech.synthesize(value)

    async def test_ffmpeg_receives_only_wav_bytes_with_fixed_arguments(self):
        spoken = []
        speech = SpeechSynthesizer(str(self.path))
        speech._voice = self.fake_voice(spoken)
        calls = []

        def encode(command, **kwargs):
            calls.append((command, kwargs))
            self.assertEqual(command[0], FFMPEG_PATH)
            self.assertIn("libopus", command)
            self.assertIn("pipe:0", command)
            self.assertIn("pipe:1", command)
            self.assertNotIn("Сделал", " ".join(command))
            self.assertIs(kwargs["shell"], False)
            self.assertTrue(kwargs["input"].startswith(b"RIFF"))
            self.assertGreater(kwargs["timeout"], 0)
            self.assertLessEqual(kwargs["timeout"], 15)
            return subprocess.CompletedProcess(command, 0, stdout=OGG_BYTES, stderr=b"")

        with patch("personal.speech.subprocess.run", side_effect=encode):
            result = await speech.synthesize("**Сделал**. Всё готово.")
        self.assertEqual(result, OGG_BYTES)
        self.assertEqual(spoken, ["Сделал. Всё готово."])
        self.assertEqual(len(calls), 1)

    @unittest.skipUnless(Path(FFMPEG_PATH).is_file(), "ffmpeg unavailable in test host")
    async def test_real_ffmpeg_produces_telegram_ogg_opus(self):
        speech = SpeechSynthesizer(str(self.path))
        speech._voice = self.fake_voice()
        result = await speech.synthesize("Проверка.")
        self.assertTrue(result.startswith(b"OggS"))
        self.assertIn(b"OpusHead", result[:256])
        self.assertGreater(len(result), 100)

    async def test_browser_wav_is_pcm_and_does_not_invoke_ffmpeg(self):
        spoken = []
        speech = SpeechSynthesizer(str(self.path))
        speech._voice = self.fake_voice(spoken)
        with patch("personal.speech.subprocess.run", side_effect=AssertionError("WAV must not invoke ffmpeg")):
            result = await speech.synthesize_wav("**Встреча записана.**")
        self.assertTrue(result.startswith(b"RIFF"))
        with wave.open(io.BytesIO(result), "rb") as audio:
            self.assertEqual(audio.getnchannels(), 1)
            self.assertEqual(audio.getsampwidth(), 2)
            self.assertEqual(audio.getframerate(), 22050)
            self.assertEqual(audio.getnframes(), 2205)
        self.assertEqual(spoken, ["Встреча записана."])

    async def test_browser_rejects_invalid_wav_without_leaking_details(self):
        def malformed(text, output):
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(22050)
            output.writeframes(b"\0" * 400)

        speech = SpeechSynthesizer(str(self.path))
        speech._voice = types.SimpleNamespace(synthesize_wav=malformed)
        with self.assertRaises(SpeechError) as caught:
            await speech.synthesize_wav("Личный текст")
        self.assertNotIn("Личный", str(caught.exception))

    async def test_wav_and_telegram_share_the_same_busy_guard(self):
        started, release = threading.Event(), threading.Event()
        speech = SpeechSynthesizer(str(self.path))

        def slow(text, deadline):
            started.set()
            release.wait(2)
            return b"RIFF-test"

        speech._synthesize_wav_sync = slow
        call = asyncio.create_task(speech.synthesize_wav("Первый ответ"))
        try:
            await asyncio.to_thread(started.wait, 1)
            with self.assertRaisesRegex(SpeechError, "предыдущий"):
                await speech.synthesize("Второй ответ")
        finally:
            release.set()
            await call

    async def test_encoder_failures_do_not_expose_stderr(self):
        speech = SpeechSynthesizer(str(self.path))
        speech._voice = self.fake_voice()
        result = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"private text or path")
        with patch("personal.speech.subprocess.run", return_value=result):
            with self.assertRaises(SpeechError) as caught:
                await speech.synthesize("Привет")
        self.assertNotIn("private", str(caught.exception))

    async def test_invalid_audio_response_is_rejected(self):
        speech = SpeechSynthesizer(str(self.path))
        speech._voice = self.fake_voice()
        result = subprocess.CompletedProcess([], 0, stdout=b"not-an-ogg-file" * 10, stderr=b"")
        with patch("personal.speech.subprocess.run", return_value=result), self.assertRaises(SpeechError):
            await speech.synthesize("Привет")

    async def test_native_inference_error_is_safe(self):
        def fail(*args):
            raise RuntimeError("Private text and filesystem details")

        speech = SpeechSynthesizer(str(self.path))
        speech._voice = types.SimpleNamespace(synthesize_wav=fail)
        with self.assertRaises(SpeechError) as caught:
            await speech.synthesize("Приватный текст")
        self.assertNotIn("Private", str(caught.exception))
        self.assertNotIn("Приватный", str(caught.exception))

    async def test_timeout_keeps_worker_serialized_until_native_thread_finishes(self):
        started, release = threading.Event(), threading.Event()
        calls = []
        speech = SpeechSynthesizer(str(self.path))

        def slow(text, deadline):
            calls.append(text)
            started.set()
            release.wait(2)
            return OGG_BYTES

        speech._synthesize_sync = slow
        try:
            with patch("personal.speech.SPEECH_TIMEOUT_SECONDS", 0.02):
                with self.assertRaises(SpeechError):
                    await speech.synthesize("Первый ответ")
            self.assertTrue(started.is_set())
            self.assertIsNotNone(speech._inflight)
            with self.assertRaisesRegex(SpeechError, "предыдущий"):
                await speech.synthesize("Второй ответ")
            self.assertEqual(calls, ["Первый ответ"])
        finally:
            worker = speech._inflight
            release.set()
            if worker:
                await asyncio.shield(worker)

    async def test_caller_cancellation_does_not_allow_concurrent_inference(self):
        started, release = threading.Event(), threading.Event()
        speech = SpeechSynthesizer(str(self.path))

        def slow(text, deadline):
            started.set()
            release.wait(2)
            return OGG_BYTES

        speech._synthesize_sync = slow
        call = asyncio.create_task(speech.synthesize("Первый ответ"))
        try:
            await asyncio.to_thread(started.wait, 1)
            call.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await call
            with self.assertRaisesRegex(SpeechError, "предыдущий"):
                await speech.synthesize("Второй ответ")
        finally:
            worker = speech._inflight
            release.set()
            if worker:
                await asyncio.shield(worker)


if __name__ == "__main__":
    unittest.main()
