import asyncio
import io
import json
import os
import stat
import subprocess
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import httpx

from personal.cloud_speech import (
    API_ROOT, AUDITION_TEXT, FFMPEG_PATH, MAX_VOICES, MODEL_ID, OUTPUT_FORMAT,
    CloudSpeech, CloudSpeechError,
)
from personal.speech import SpeechError


KEY = "sk_fixture_not_a_real_key_1234567890"
VOICE = "FemaleVoice0123456789"
OTHER = "SecondFemale01234567"
PCM = b"\x00\x00\x01\x00" * 2400
OGG = b"OggS" + b"\x00" * 24 + b"OpusHead" + b"\x00" * 50


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class CloudSpeechTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "elevenlabs.json"
        self.store = types.SimpleNamespace(path=str(Path(self.tmp.name) / "personal.sqlite3"))
        self.environment = patch.dict(os.environ, {"ELEVENLABS_API_KEY": "", "ELEVENLABS_VOICE_ID": ""})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.requests = []
        self.rows = [
            {"voice_id": VOICE, "name": "Анна", "labels": {"gender": "female", "language": "ru"},
             "preview_url": "https://untrusted.example/should-never-be-fetched"},
            {"voice_id": "MaleVoice01234567890", "name": "Мужской", "labels": {"gender": "male"}},
        ]
        self.reply = None

        async def handler(request):
            self.requests.append(request)
            if self.reply is not None:
                result = self.reply(request)
                return await result if hasattr(result, "__await__") else result
            if request.method == "GET":
                return httpx.Response(200, json={"voices": self.rows, "has_more": False})
            return httpx.Response(200, content=PCM, headers={"content-type": "audio/pcm"})

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
        self.addAsyncCleanup(self.client.aclose)
        self.speech = CloudSpeech(self.client, self.store)

    def assert_safe(self, value):
        rendered = str(value)
        self.assertNotIn(KEY, rendered)
        self.assertNotIn("provider-private-body", rendered)
        self.assertNotIn("untrusted.example", rendered)

    def assert_wav(self, audio):
        with wave.open(io.BytesIO(audio), "rb") as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()), (1, 2, 24000))
            self.assertEqual(wav.readframes(wav.getnframes()), PCM)

    async def test_unconfigured_start_has_no_requests_or_files(self):
        status = await self.speech.warmup()
        self.assertEqual(status["status"], "not_configured")
        self.assertFalse(status["configured"])
        self.assertFalse(status["enabled"])
        self.assertIsNone(status["last_latency_ms"])
        self.assertEqual(self.requests, [])
        self.assertFalse(self.path.exists())
        with self.assertRaises(CloudSpeechError) as error:
            await self.speech.synthesize_wav("Привет")
        self.assertEqual(error.exception.code, "not_configured")

    async def test_inspection_is_read_only_female_only_and_ignores_urls(self):
        self.rows.extend([
            {"voice_id": "NoLabels", "name": "Неизвестный"},
            {"voice_id": "BadGender", "labels": {"gender": ["female"]}},
            {"voice_id": "../injection", "labels": {"gender": "female"}},
            {"voice_id": VOICE, "name": "Дубликат", "labels": {"gender": "female"}},
        ])
        result = await self.speech.inspect_key(KEY)
        self.assertEqual(result["voices"], [{"id": VOICE, "name": "Анна", "gender": "female"}])
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(str(request.url).split("?")[0], API_ROOT + "/v2/voices")
        self.assertEqual(request.url.params["gender"], "female")
        self.assertEqual(request.url.params["page_size"], "100")
        self.assertEqual(request.headers["xi-api-key"], KEY)
        self.assertEqual(self.speech.config_status()["status"], "not_configured")
        self.assertFalse(self.path.exists())
        self.assert_safe(result)

    async def test_inspection_bounds_and_sanitizes_provider_metadata(self):
        self.rows = [{"voice_id": f"Female{i}", "name": "<b>Анна</b> https://untrusted.example/x\n",
                      "labels": {"gender": "female"}} for i in range(MAX_VOICES + 5)]
        result = await self.speech.inspect_key(KEY)
        self.assertEqual(len(result["voices"]), MAX_VOICES)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["voices"][0]["name"], "Анна")
        self.assert_safe(result)

    async def test_configure_auditions_before_atomic_private_save_and_preview_is_free(self):
        async def reply(request):
            self.assertFalse(self.path.exists())
            self.assertFalse(self.speech.config_status()["enabled"])
            if request.method == "GET":
                return httpx.Response(200, json={"voices": self.rows})
            self.assertEqual(json.loads(request.content), {
                "text": AUDITION_TEXT, "model_id": MODEL_ID, "language_code": "ru",
            })
            self.assertEqual(request.url.params["output_format"], OUTPUT_FORMAT)
            self.assertEqual(request.url.path, "/v1/text-to-speech/" + VOICE)
            return httpx.Response(200, content=PCM, headers={"content-type": "application/octet-stream"})
        self.reply = reply
        status = await self.speech.configure(KEY, VOICE)
        self.assertEqual(status["status"], "ready")
        self.assertEqual(status["voice_name"], "Анна")
        self.assertEqual(status["gender"], "female")
        self.assertIsInstance(status["last_latency_ms"], int)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["api_key"], KEY)
        self.assertTrue(saved["enabled"])
        self.assert_wav(self.speech.take_preview())
        self.assertIsNone(self.speech.take_preview())
        self.assertEqual([r.method for r in self.requests], ["GET", "POST"])
        self.assert_safe(status)
        self.assert_safe(repr(self.speech._settings))
        self.assertEqual(list(self.path.parent.glob(".elevenlabs-*")), [])

    async def test_restart_warmup_only_lists_voices_and_never_charges_audition(self):
        await self.speech.configure(KEY, VOICE)
        restarted = CloudSpeech(self.client, self.store)
        self.assertEqual(restarted.config_status()["status"], "configured")
        self.requests.clear()
        first = await restarted.warmup()
        second = await restarted.warmup()
        self.assertEqual(first["status"], "ready")
        self.assertEqual(first, second)
        self.assertEqual([r.method for r in self.requests], ["GET"])
        self.assertIsNone(first["last_latency_ms"])
        self.assertIsNone(restarted.take_preview())

    async def test_saved_key_can_be_reused_without_being_returned(self):
        with self.assertRaises(CloudSpeechError):
            await self.speech.inspect_key()
        await self.speech.configure(KEY, VOICE)
        self.rows.append({"voice_id": OTHER, "name": "Елена", "labels": {"gender": "female"}})
        inspected = await self.speech.inspect_key()
        changed = await self.speech.configure(voice_id=OTHER)
        self.assertEqual(changed["voice_id"], OTHER)
        self.assertEqual(changed["voice_name"], "Елена")
        self.assert_safe(inspected)
        self.assert_safe(changed)
        self.assertEqual(json.loads(self.path.read_text())["api_key"], KEY)

    async def test_male_and_unknown_voices_never_audition_or_save(self):
        for identifier in ("MaleVoice01234567890", "UnknownVoice12345"):
            with self.subTest(identifier=identifier):
                with self.assertRaises(CloudSpeechError) as error:
                    await self.speech.configure(KEY, identifier)
                self.assertEqual(error.exception.code, "voice_unavailable")
        self.assertTrue(all(r.method == "GET" for r in self.requests))
        self.assertFalse(self.path.exists())

    async def test_invalid_key_voice_and_text_fail_before_network(self):
        for key in ("", "short", "sk_key\r\nAuthorization: leak", None, "a" * 513):
            with self.subTest(key=repr(key)):
                with self.assertRaises(CloudSpeechError):
                    await self.speech.inspect_key(key)
        for identifier in ("", "../voices", "https://bad.example/x", "v?key=leak", None):
            with self.assertRaises(CloudSpeechError):
                await self.speech.configure(KEY, identifier)
        for text in ("", "a" * 801, None, "***"):
            with self.assertRaises(CloudSpeechError) as error:
                await self.speech.synthesize_wav(text)
            self.assertEqual(error.exception.code, "invalid_text")
        self.assertEqual(self.requests, [])

    async def test_synthesis_cleans_markdown_and_returns_pcm24k_mono_wav(self):
        await self.speech.configure(KEY, VOICE)
        self.requests.clear()
        audio = await self.speech.synthesize_wav("**Готово.** [План](https://untrusted.example/x) — здесь.")
        self.assert_wav(audio)
        self.assertEqual([r.method for r in self.requests], ["POST"])
        body = json.loads(self.requests[0].content)
        self.assertEqual(body["text"], "Готово. План — здесь.")
        self.assertEqual(body["model_id"], "eleven_flash_v2_5")
        self.assertEqual(body["language_code"], "ru")
        self.assert_safe(body)

    async def test_full_existing_800_character_limit_is_supported(self):
        await self.speech.configure(KEY, VOICE)
        await self.speech.synthesize_wav("а" * 800)
        self.assertEqual(len(json.loads(self.requests[-1].content)["text"]), 800)

    async def test_http_errors_are_safe_stable_and_never_retried(self):
        for code, expected in [(401, "authentication_failed"), (403, "authentication_failed"),
                               (402, "quota_limited"), (429, "rate_limited"),
                               (503, "provider_unavailable"), (400, "request_rejected")]:
            with self.subTest(code=code):
                self.requests.clear()
                self.reply = lambda request: httpx.Response(code, json={"detail": KEY + " provider-private-body"})
                with self.assertRaises(CloudSpeechError) as error:
                    await self.speech.inspect_key(KEY)
                self.assertEqual(error.exception.code, expected)
                self.assertIsInstance(error.exception, SpeechError)
                self.assert_safe(error.exception)
                self.assertEqual(len(self.requests), 1)

    async def test_redirect_is_not_followed_even_if_client_enables_redirects(self):
        self.reply = lambda request: httpx.Response(302, headers={"location": "https://untrusted.example/"})
        with self.assertRaises(CloudSpeechError) as error:
            await self.speech.inspect_key(KEY)
        self.assertEqual(error.exception.code, "request_rejected")
        self.assertEqual(len(self.requests), 1)

    async def test_network_timeout_contains_no_provider_internals(self):
        def fail(request):
            raise httpx.ReadTimeout(KEY + " provider-private-body", request=request)
        self.reply = fail
        with self.assertRaises(CloudSpeechError) as error:
            await self.speech.inspect_key(KEY)
        self.assertEqual(error.exception.code, "request_timeout")
        self.assert_safe(error.exception)
        self.assertEqual(len(self.requests), 1)

    async def test_absolute_request_deadline_bounds_slow_service(self):
        async def slow(request):
            await asyncio.sleep(10)
        self.reply = slow
        with patch("personal.cloud_speech.REQUEST_TIMEOUT", 0.01):
            with self.assertRaises(CloudSpeechError) as error:
                await self.speech.inspect_key(KEY)
        self.assertEqual(error.exception.code, "request_timeout")
        self.assertEqual(len(self.requests), 1)

    async def test_stream_and_content_length_are_bounded_and_closed(self):
        stream = Chunks([b"x" * 100, b"y" * 100])
        self.reply = lambda request: httpx.Response(200, stream=stream)
        with patch("personal.cloud_speech.MAX_JSON_BYTES", 150):
            with self.assertRaises(CloudSpeechError) as error:
                await self.speech.inspect_key(KEY)
        self.assertEqual(error.exception.code, "response_too_large")
        self.assertTrue(stream.closed)
        self.reply = lambda request: httpx.Response(200, content=b"", headers={"content-length": "999999999"})
        with self.assertRaises(CloudSpeechError) as error:
            await self.speech.inspect_key(KEY)
        self.assertEqual(error.exception.code, "response_too_large")

    async def test_malformed_voice_json_does_not_expose_provider_body(self):
        for content in (b"not json", b"[]", b'{"voices":null}', b'{"voices":"provider-private-body"}'):
            self.reply = lambda request: httpx.Response(200, content=content)
            with self.assertRaises(CloudSpeechError) as error:
                await self.speech.inspect_key(KEY)
            self.assertEqual(error.exception.code, "invalid_response")
            self.assert_safe(error.exception)

    async def test_failed_activation_preserves_previous_configuration(self):
        await self.speech.configure(KEY, VOICE)
        previous = self.path.read_bytes()
        self.rows.append({"voice_id": OTHER, "name": "Елена", "labels": {"gender": "female"}})
        self.reply = lambda request: (
            httpx.Response(200, json={"voices": self.rows}) if request.method == "GET" else
            httpx.Response(403, content=(KEY + " provider-private-body").encode())
        )
        with self.assertRaises(CloudSpeechError):
            await self.speech.configure(KEY, OTHER)
        self.assertEqual(self.path.read_bytes(), previous)
        self.assertEqual(self.speech.config_status()["voice_id"], VOICE)
        self.assertEqual(self.speech.config_status()["status"], "ready")

    async def test_atomic_save_failure_keeps_old_settings_and_removes_tempfile(self):
        await self.speech.configure(KEY, VOICE)
        previous = self.path.read_bytes()
        self.rows.append({"voice_id": OTHER, "name": "Елена", "labels": {"gender": "female"}})
        with patch("personal.cloud_speech.os.replace", side_effect=OSError(KEY)):
            with self.assertRaises(CloudSpeechError) as error:
                await self.speech.configure(KEY, OTHER)
        self.assertEqual(error.exception.code, "storage_unavailable")
        self.assert_safe(error.exception)
        self.assertEqual(self.path.read_bytes(), previous)
        self.assertEqual(self.speech.config_status()["voice_id"], VOICE)
        self.assertEqual(list(self.path.parent.glob(".elevenlabs-*")), [])

    async def test_invalid_audio_cannot_activate_or_replace_voice(self):
        for raw, kind in [(b"", "audio/pcm"), (b"odd", "audio/pcm"),
                          (b"{}", "application/json"), (b"RIFF12345678", "audio/pcm"),
                          (b"OggS12345678", "audio/pcm")]:
            with self.subTest(kind=kind, raw=raw):
                self.reply = lambda request: (
                    httpx.Response(200, json={"voices": self.rows}) if request.method == "GET" else
                    httpx.Response(200, content=raw, headers={"content-type": kind})
                )
                with self.assertRaises(CloudSpeechError) as error:
                    await self.speech.configure(KEY, VOICE)
                self.assertEqual(error.exception.code, "invalid_audio")
                self.assertFalse(self.path.exists())

    async def test_env_configuration_is_checked_read_only_before_use(self):
        with patch.dict(os.environ, {"ELEVENLABS_API_KEY": KEY, "ELEVENLABS_VOICE_ID": VOICE}):
            speech = CloudSpeech(self.client, self.store)
        self.assertEqual(speech.config_status()["status"], "configured")
        self.assertEqual(speech.config_status()["gender"], "unverified")
        status = await speech.warmup()
        self.assertEqual(status["status"], "ready")
        self.assertEqual(status["source"], "environment")
        self.assertTrue(status["environment_key_present"])
        self.assertEqual([r.method for r in self.requests], ["GET"])
        self.assertFalse(self.path.exists())
        self.assert_safe(status)

    async def test_warmup_failure_is_safe_and_does_not_fallback_or_throw(self):
        with patch.dict(os.environ, {"ELEVENLABS_API_KEY": KEY, "ELEVENLABS_VOICE_ID": VOICE}):
            speech = CloudSpeech(self.client, self.store)
        self.reply = lambda request: httpx.Response(401, text=KEY + " provider-private-body")
        status = await speech.warmup()
        self.assertEqual(status["status"], "unavailable")
        self.assertEqual(status["last_error"], "authentication_failed")
        self.assertTrue(status["enabled"])
        self.assertTrue(status["configured"])
        self.assert_safe(status)

    async def test_disable_and_clear_override_env_across_restart(self):
        with patch.dict(os.environ, {"ELEVENLABS_API_KEY": KEY, "ELEVENLABS_VOICE_ID": VOICE}):
            speech = CloudSpeech(self.client, self.store)
            disabled = await speech.disable()
            self.assertEqual(disabled["status"], "disabled")
            self.assertFalse(disabled["enabled"])
            self.assertNotIn(KEY, self.path.read_text())
            restarted = CloudSpeech(self.client, self.store)
            self.assertEqual((await restarted.warmup())["status"], "disabled")
            with self.assertRaises(CloudSpeechError) as error:
                await restarted.synthesize_wav("Привет")
            self.assertEqual(error.exception.code, "disabled")
            await restarted.configure(voice_id=VOICE)
            self.assertIn(KEY, self.path.read_text())
            await restarted.clear()
            self.assertNotIn(KEY, self.path.read_text())
            self.assertEqual(os.environ["ELEVENLABS_API_KEY"], KEY)
            again = CloudSpeech(self.client, self.store)
            self.assertFalse(again.config_status()["enabled"])
            self.assertEqual(again.config_status()["status"], "disabled")
            self.assertIsNone(restarted.take_preview())

    async def test_clear_removes_file_key_and_cannot_reuse_it(self):
        await self.speech.configure(KEY, VOICE)
        cleared = await self.speech.clear()
        self.assertFalse(cleared["configured"])
        self.assertFalse(cleared["enabled"])
        self.assertNotIn(KEY, self.path.read_text())
        self.assertIsNone(self.speech.take_preview())
        with self.assertRaises(CloudSpeechError):
            await self.speech.configure(voice_id=VOICE)
        with self.assertRaises(CloudSpeechError):
            await self.speech.inspect_key()

    async def test_concurrent_clear_wins_over_pending_configuration(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def reply(request):
            if request.method == "GET":
                return httpx.Response(200, json={"voices": self.rows})
            entered.set()
            await release.wait()
            return httpx.Response(200, content=PCM, headers={"content-type": "audio/pcm"})
        self.reply = reply
        configuring = asyncio.create_task(self.speech.configure(KEY, VOICE))
        await entered.wait()
        clearing = asyncio.create_task(self.speech.clear())
        await asyncio.sleep(0)
        self.assertFalse(clearing.done())
        release.set()
        await configuring
        await clearing
        self.assertFalse(self.speech.config_status()["enabled"])
        self.assertNotIn(KEY, self.path.read_text())
        self.assertIsNone(self.speech.take_preview())

    async def test_parallel_synthesis_fails_busy_without_duplicate_provider_call(self):
        await self.speech.configure(KEY, VOICE)
        entered, release = asyncio.Event(), asyncio.Event()
        async def reply(request):
            entered.set()
            await release.wait()
            return httpx.Response(200, content=PCM, headers={"content-type": "audio/pcm"})
        self.reply = reply
        self.requests.clear()
        first = asyncio.create_task(self.speech.synthesize_wav("Первый ответ"))
        await entered.wait()
        with self.assertRaises(CloudSpeechError) as error:
            await self.speech.synthesize_wav("Второй ответ")
        self.assertEqual(error.exception.code, "busy")
        release.set()
        await first
        self.assertEqual(len(self.requests), 1)

    async def test_cancelled_activation_never_saves_late_credentials(self):
        entered = asyncio.Event()
        async def reply(request):
            if request.method == "GET":
                return httpx.Response(200, json={"voices": self.rows})
            entered.set()
            await asyncio.sleep(10)
        self.reply = reply
        task = asyncio.create_task(self.speech.configure(KEY, VOICE))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.path.exists())
        self.assertFalse(self.speech.config_status()["enabled"])

    async def test_unsafe_or_malformed_file_cannot_enable_environment_config(self):
        self.path.write_text(json.dumps({"version": 1, "enabled": True, "api_key": KEY, "voice_id": VOICE}))
        self.path.chmod(0o644)
        with patch.dict(os.environ, {"ELEVENLABS_API_KEY": KEY, "ELEVENLABS_VOICE_ID": VOICE}):
            unsafe = CloudSpeech(self.client, self.store)
            self.assertFalse(unsafe.config_status()["enabled"])
            self.assertEqual(unsafe.config_status()["last_error"], "unsafe_storage")
            await unsafe.warmup()
        self.path.chmod(0o600)
        self.path.write_text("provider-private-body" + KEY)
        broken = CloudSpeech(self.client, self.store)
        self.assertEqual(broken.config_status()["last_error"], "unsafe_storage")
        self.assert_safe(broken.config_status())
        self.assertEqual(self.requests, [])

    async def test_symlink_config_is_not_followed(self):
        other = self.path.parent / "other.json"
        other.write_text("do not read or replace")
        self.path.symlink_to(other)
        speech = CloudSpeech(self.client, self.store)
        self.assertEqual(speech.config_status()["last_error"], "unsafe_storage")
        with self.assertRaises(CloudSpeechError):
            await speech.clear()
        self.assertEqual(other.read_text(), "do not read or replace")

    async def test_memory_store_needs_explicit_path_before_billed_audition(self):
        speech = CloudSpeech(self.client, types.SimpleNamespace(path=":memory:"))
        with self.assertRaises(CloudSpeechError) as error:
            await speech.configure(KEY, VOICE)
        self.assertEqual(error.exception.code, "storage_unavailable")
        self.assertEqual(self.requests, [])

    async def test_ogg_uses_fixed_ffmpeg_command_and_safe_binary_stdin(self):
        await self.speech.configure(KEY, VOICE)
        with patch("personal.cloud_speech.subprocess.run", return_value=types.SimpleNamespace(returncode=0, stdout=OGG)) as run:
            audio = await self.speech.synthesize("Готово. $(touch /tmp/no) `echo no`")
        self.assertEqual(audio, OGG)
        args, kwargs = run.call_args
        self.assertEqual(args[0][0], FFMPEG_PATH)
        self.assertNotIn("touch", " ".join(args[0]))
        self.assertNotIn(KEY, " ".join(args[0]))
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["timeout"], 15)
        self.assertEqual(args[0][args[0].index("-protocol_whitelist") + 1], "pipe")
        self.assert_wav(kwargs["input"])

    async def test_encoder_failures_are_safe_without_fallback(self):
        await self.speech.configure(KEY, VOICE)
        for result in (types.SimpleNamespace(returncode=1, stdout=(KEY + " provider-private-body").encode()),
                       types.SimpleNamespace(returncode=0, stdout=b"not ogg")):
            with patch("personal.cloud_speech.subprocess.run", return_value=result):
                with self.assertRaises(CloudSpeechError) as error:
                    await self.speech.synthesize("Привет")
            self.assertEqual(error.exception.code, "encoding_failed")
            self.assert_safe(error.exception)
        with patch("personal.cloud_speech.subprocess.run", side_effect=subprocess.TimeoutExpired(KEY, 15)):
            with self.assertRaises(CloudSpeechError) as error:
                await self.speech.synthesize("Привет")
        self.assertEqual(error.exception.code, "encoding_failed")
        self.assert_safe(error.exception)


if __name__ == "__main__":
    unittest.main()
