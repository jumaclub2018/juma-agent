import tempfile
import types
import unittest
import importlib.util
from pathlib import Path
from unittest.mock import patch

import httpx

from personal.voice import MAX_AUDIO_BYTES, VoiceError, VoiceTranscriber, decoder_selftest


class VoiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.status = 200
        self.response = {"text": "  Позвони   завтра в двенадцать.  "}

        def handler(request):
            self.calls.append(request)
            return httpx.Response(self.status, json=self.response)

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.tmp = tempfile.TemporaryDirectory()
        self.model_path = Path(self.tmp.name)
        for name in ("model.bin", "config.json", "tokenizer.json"):
            (self.model_path / name).write_bytes(b"mock")

    async def asyncTearDown(self):
        await self.client.aclose()
        self.tmp.cleanup()

    def local(self, segments=None, duration=12, speech_duration=10):
        voice = VoiceTranscriber(self.client, str(self.model_path))
        if segments is None:
            segments = [types.SimpleNamespace(text="Запиши встречу", avg_logprob=-0.2, no_speech_prob=0.01, compression_ratio=1.1)]
        voice._model = types.SimpleNamespace(
            transcribe=lambda *args, **kwargs: (
                iter(segments),
                types.SimpleNamespace(duration=duration, duration_after_vad=speech_duration),
            )
        )
        return voice

    async def test_local_transcription_never_calls_network(self):
        voice = self.local()
        self.assertEqual(await voice.transcribe(b"test_audio"), "Запиши встречу")
        self.assertEqual(self.calls, [])

    async def test_missing_model_fails_without_download(self):
        voice = VoiceTranscriber(self.client, str(self.model_path / "missing"))
        with self.assertRaises(VoiceError):
            await voice.warmup()
        self.assertEqual(self.calls, [])

    async def test_warmup_uses_cpu_local_files_and_loads_once(self):
        calls = []

        def create(*args, **kwargs):
            calls.append((args, kwargs))
            return object()

        voice = VoiceTranscriber(self.client, str(self.model_path))
        with patch.dict("sys.modules", {"faster_whisper": types.SimpleNamespace(WhisperModel=create)}), patch(
            "personal.voice.decoder_selftest",
            return_value={"status": "ready", "av_version": "test", "decoded_samples": 1600, "sample_rate": 16000},
        ) as smoke:
            self.assertEqual((await voice.warmup())["status"], "ready")
            await voice.warmup()
            smoke.assert_called_once()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["device"], "cpu")
        self.assertEqual(calls[0][1]["compute_type"], "int8")
        self.assertIs(calls[0][1]["local_files_only"], True)

    async def test_silence_is_not_a_command(self):
        for voice in (self.local(segments=[]), self.local(speech_duration=0)):
            with self.assertRaises(VoiceError):
                await voice.transcribe(b"audio")

    async def test_uncertain_segment_rejects_complete_command(self):
        voice = self.local(segments=[
            types.SimpleNamespace(text="Отправь сообщение", avg_logprob=-0.2, no_speech_prob=0.1, compression_ratio=1.0),
            types.SimpleNamespace(text="неразборчивое имя", avg_logprob=-1.5, no_speech_prob=0.1, compression_ratio=1.0),
        ])
        with self.assertRaises(VoiceError):
            await voice.transcribe(b"audio")

    async def test_rejects_overlong_recording_and_bad_payloads(self):
        voice = self.local(duration=181)
        with self.assertRaises(VoiceError):
            await voice.transcribe(b"audio")
        for payload in (b"", b"a" * (MAX_AUDIO_BYTES + 1), "not bytes"):
            with self.assertRaises(VoiceError):
                await voice.transcribe(payload)

    async def test_openai_request_is_bounded_and_preserves_ogg(self):
        voice = VoiceTranscriber(self.client, openai_key="test-secret")
        result = await voice.transcribe(b"ogg-payload", "../../voice.ogg")
        self.assertEqual(result, "Позвони завтра в двенадцать.")
        request = self.calls[0]
        self.assertEqual(str(request.url), "https://api.openai.com/v1/audio/transcriptions")
        self.assertEqual(request.headers["authorization"], "Bearer test-secret")
        self.assertIn(b'name="languages[]"', request.content)
        self.assertIn(b'filename="voice.ogg"', request.content)
        self.assertIn(b"gpt-transcribe", request.content)
        self.assertNotIn(b"../../", request.content)

    async def test_provider_errors_do_not_leak_body_or_credentials(self):
        self.status = 401
        self.response = {"error": {"message": "test-secret in internal error"}}
        voice = VoiceTranscriber(self.client, openai_key="test-secret")
        with self.assertRaises(VoiceError) as caught:
            await voice.transcribe(b"audio")
        self.assertNotIn("test-secret", str(caught.exception))
        self.assertEqual(len(self.calls), 1)

    async def test_invalid_cloud_result_and_subtitle_artefact_are_rejected(self):
        voice = VoiceTranscriber(self.client, openai_key="test-secret")
        for response in (["bad"], {"text": "..."}, {"text": "Продолжение следует..."}):
            self.response = response
            with self.assertRaises(VoiceError):
                await voice.transcribe(b"audio")

    async def test_failed_real_decoder_gate_prevents_ready_status(self):
        voice = VoiceTranscriber(self.client, str(self.model_path))
        with patch("personal.voice.decoder_selftest", side_effect=VoiceError("decoder failed")):
            with self.assertRaises(VoiceError):
                await voice.warmup()
        self.assertIsNone(voice._model)

    async def test_runtime_diagnostics_do_not_log_exception_text_or_audio(self):
        voice = self.local()
        secret_text = "private-transcript-and-secret-token"

        def fail(*args, **kwargs):
            raise TypeError(secret_text)

        voice._model.transcribe = fail
        with self.assertLogs("personal.voice", level="ERROR") as logs:
            with self.assertRaises(VoiceError):
                await voice.transcribe(b"private-audio-payload")
        output = "\n".join(logs.output)
        self.assertIn("stage=transcribe", output)
        self.assertIn("exception=TypeError", output)
        self.assertNotIn(secret_text, output)
        self.assertNotIn("private-audio-payload", output)


class RealDecoderRegressionTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("faster_whisper") and importlib.util.find_spec("av"),
                         "Real runtime dependencies are exercised by mandatory startup decoder_selftest")
    def test_installed_faster_whisper_can_decode_real_synthetic_wav(self):
        result = decoder_selftest()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["decoded_samples"], 1600)
        self.assertEqual(result["sample_rate"], 16000)


if __name__ == "__main__":
    unittest.main()
