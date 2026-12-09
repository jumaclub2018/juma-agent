import asyncio
import base64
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

from personal.speech import SpeechError, prepare_speech_text
from personal.yandex_speech import (
    AUDITION_TEXT, ENDPOINT, FFMPEG_PATH, MODEL_ID, SEGMENT_CHARS,
    YandexSpeech, YandexSpeechError, _PCMRecords, _segments,
)


KEY = "AQVN_fixture_not_a_real_secret_123456"
PCM = b"\x00\x00\x01\x00" * 2400
OGG = b"OggS" + b"\x00" * 24 + b"OpusHead" + b"\x00" * 50


def record(result):
    return (json.dumps({"result": result}, ensure_ascii=False) + "\n").encode()


def audio_record(data=PCM, kind="AUDIO_ONLY"):
    result = {"audioChunk": {"data": base64.b64encode(data).decode()}}
    if kind is not None:
        result["chunkType"] = kind
    return record(result)


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks, self.closed = chunks, False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class YandexSpeechTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "yandex_speech.json"
        self.store = types.SimpleNamespace(path=str(Path(self.tmp.name) / "personal.sqlite3"))
        environment = patch.dict(os.environ, {"YANDEX_SPEECHKIT_API_KEY": "", "YANDEX_SPEECHKIT_VOICE": ""})
        environment.start()
        self.addCleanup(environment.stop)
        self.requests, self.reply = [], None

        async def handler(request):
            self.requests.append(request)
            if self.reply:
                result = self.reply(request)
                return await result if hasattr(result, "__await__") else result
            data = record({"textChunk": {"text": "Служебный текст"}, "chunkType": "TEXT_ONLY"}) + audio_record()
            return httpx.Response(200, content=data, headers={"content-type": "application/json"})

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
        self.addAsyncCleanup(self.client.aclose)
        self.speech = YandexSpeech(self.client, self.store)

    def assert_safe(self, value):
        self.assertNotIn(KEY, str(value))
        self.assertNotIn("provider-private-body", str(value))

    def assert_wav(self, value, pcm=PCM):
        with wave.open(io.BytesIO(value), "rb") as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()), (1, 2, 24000))
            self.assertEqual(wav.readframes(wav.getnframes()), pcm)

    async def test_unconfigured_and_static_voices_do_not_make_requests(self):
        status = await self.speech.warmup()
        self.assertEqual(status["status"], "not_configured")
        self.assertFalse(status["enabled"])
        self.assertFalse(status["verified"])
        self.assertIsNone(status["last_latency_ms"])
        voices = self.speech.voices()
        self.assertEqual([v["id"] for v in voices["voices"]], ["sofia", "vera"])
        self.assertTrue(all(v["gender"] == "female" and v["role"] == "casual" for v in voices["voices"]))
        self.assertFalse(voices["verified"])
        self.assertEqual(voices["source"], "official_catalogue")
        self.assertEqual(self.requests, [])
        self.assertFalse(self.path.exists())
        with self.assertRaises(YandexSpeechError) as error:
            await self.speech.synthesize_wav("Привет")
        self.assertEqual(error.exception.code, "not_configured")

    async def test_activation_exact_contract_private_atomic_save_and_free_preview(self):
        async def reply(request):
            self.assertFalse(self.path.exists())
            self.assertFalse(self.speech.config_status()["enabled"])
            self.assertEqual(str(request.url), ENDPOINT)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.headers["authorization"], "Api-Key " + KEY)
            self.assertNotIn("x-folder-id", request.headers)
            self.assertEqual(json.loads(request.content), {
                "model": "livetts", "text": AUDITION_TEXT,
                "hints": [{"voice": "sofia"}, {"role": "casual"}],
                "outputAudioSpec": {"rawAudio": {"audioEncoding": "LINEAR16_PCM", "sampleRateHertz": "24000"}},
                "loudnessNormalizationType": "LUFS",
            })
            return httpx.Response(200, content=audio_record())
        self.reply = reply
        status = await self.speech.configure(KEY)
        self.assertEqual(status["status"], "ready")
        self.assertEqual(status["voice_name"], "Софья")
        self.assertEqual(status["backend"], "yandex_speechkit")
        self.assertTrue(status["verified"])
        self.assertIsInstance(status["last_latency_ms"], int)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.path.read_text())["api_key"], KEY)
        self.assert_wav(self.speech.take_preview())
        self.assertIsNone(self.speech.take_preview())
        self.assertEqual(len(self.requests), 1)
        self.assert_safe(status)
        self.assert_safe(repr(self.speech._settings))
        self.assertEqual(list(self.path.parent.glob(".yandex-speech-*")), [])

    async def test_restart_warmup_never_bills_or_claims_live_verification(self):
        await self.speech.configure(KEY)
        self.assertEqual((await self.speech.warmup())["status"], "ready")
        restarted = YandexSpeech(self.client, self.store)
        self.requests.clear()
        first = await restarted.warmup()
        second = await restarted.warmup()
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "configured")
        self.assertFalse(first["verified"])
        self.assertIsNone(first["last_latency_ms"])
        self.assertEqual(self.requests, [])
        self.assertIsNone(restarted.take_preview())
        await restarted.synthesize_wav("Привет")
        self.assertTrue(restarted.config_status()["verified"])

    async def test_saved_key_changes_voice_without_returning_the_key(self):
        with self.assertRaises(YandexSpeechError) as error:
            await self.speech.configure()
        self.assertEqual(error.exception.code, "invalid_key")
        await self.speech.configure(KEY)
        status = await self.speech.configure(voice_id="vera")
        self.assertEqual(status["voice_name"], "Вера")
        self.assertEqual(json.loads(self.requests[-1].content)["hints"][0], {"voice": "vera"})
        self.assert_safe(status)

    async def test_invalid_key_voice_and_text_fail_without_network(self):
        for key in ("", "short", "a" * 513, "valid_key\r\nAuthorization: leak", None):
            with self.assertRaises(YandexSpeechError):
                await self.speech.configure(key)
        for voice in ("vasily", "marina", "https://bad.example/x", "../sofia", None):
            with self.assertRaises(YandexSpeechError) as error:
                await self.speech.configure(KEY, voice)
            self.assertEqual(error.exception.code, "invalid_voice")
        for text in ("", "a" * 801, None, "***"):
            with self.assertRaises(YandexSpeechError) as error:
                await self.speech.synthesize_wav(text)
            self.assertEqual(error.exception.code, "invalid_text")
        self.assertEqual(self.requests, [])

    def test_segmentation_preserves_short_text_and_every_word_of_long_text(self):
        self.assertEqual(_segments("Привет! Как дела?"), ["Привет! Как дела?"])
        text = ("Сегодня встретились с друзьями и обсудили планы. " * 16).strip()
        chunks = _segments(text)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(0 < len(c) <= SEGMENT_CHARS for c in chunks))
        self.assertEqual(" ".join(chunks), prepare_speech_text(text))
        self.assertTrue(all(c.endswith(".") for c in chunks))
        self.assertEqual("".join(_segments("а" * 800)), "а" * 800)
        self.assertEqual([len(c) for c in _segments("а" * 800)], [240, 240, 240, 80])

    async def test_800_character_reply_is_split_and_pcm_combined_in_order(self):
        await self.speech.configure(KEY)
        self.requests.clear()
        chunks = []
        def reply(request):
            chunks.append(bytes([len(chunks) + 1, 0]) * 100)
            return httpx.Response(200, content=audio_record(chunks[-1]))
        self.reply = reply
        output = await self.speech.synthesize_wav("а" * 800)
        self.assertEqual(len(self.requests), 4)
        texts = [json.loads(r.content)["text"] for r in self.requests]
        self.assertEqual("".join(texts), "а" * 800)
        self.assertTrue(all(len(t) <= 240 for t in texts))
        self.assert_wav(output, b"".join(chunks))
        self.assertTrue(all(json.loads(r.content)["hints"][0]["voice"] == "sofia" for r in self.requests))

    async def test_prepares_spoken_text_without_markdown_or_urls(self):
        await self.speech.configure(KEY)
        await self.speech.synthesize_wav("**Готово.** [План](https://private.example/task) — здесь.")
        text = json.loads(self.requests[-1].content)["text"]
        self.assertEqual(text, "Готово. План — здесь.")

    def test_parser_handles_network_splits_text_and_metadata_records(self):
        metadata = record({"textChunk": {"text": "Готово"}, "chunkType": "TEXT_ONLY"})
        metadata += record({"startMs": "0", "lengthMs": "0"})
        metadata += record({"data": "this-is-not-base64", "metadata": {"audio": "not audio"}})
        metadata += record({"audioChunk": {}, "chunkType": "TEXT_ONLY"})
        metadata += record({"chunkType": "NO_SPEAKABLE_TEXT"})
        body = b"\n" + metadata + audio_record(PCM[:4000]) + audio_record(PCM[4000:], 1).rstrip()
        parser = _PCMRecords()
        for i in range(0, len(body), 17):
            parser.feed(body[i:i + 17])
        self.assertEqual(parser.finish(), PCM)

    def test_parser_accepts_only_documented_audio_path(self):
        cases = [
            {"data": base64.b64encode(PCM).decode()},
            {"audioChunk": {"data": base64.b64encode(PCM).decode()}},
            {"result": {"payload": {"audioChunk": {"data": base64.b64encode(PCM).decode()}}}},
            {"result": {"audio_chunk": {"data": base64.b64encode(PCM).decode()}}},
        ]
        for value in cases:
            with self.subTest(value=list(value)):
                parser = _PCMRecords()
                with self.assertRaises(YandexSpeechError):
                    parser.feed(json.dumps(value).encode())
                    parser.finish()

    def test_parser_rejects_bad_base64_and_contradictory_types(self):
        cases = [
            {"audioChunk": {"data": "not valid base64"}, "chunkType": "AUDIO_ONLY"},
            {"audioChunk": {"data": "☃"}, "chunkType": "AUDIO_ONLY"},
            {"audioChunk": {"data": []}, "chunkType": "AUDIO_ONLY"},
            {"audioChunk": {"data": "AAAA"}, "chunkType": "TEXT_ONLY"},
            {"audioChunk": {"data": "AAAA"}, "chunkType": "AUDIO_TEXT_COMBINED"},
            {"audioChunk": {"data": "AAAA"}, "chunkType": "UNKNOWN"},
            {"audioChunk": {"data": "AAAA"}, "chunkType": True},
            {"audioChunk": {"data": "AAAA"}, "chunkType": 1.0},
            {"audioChunk": {"data": "AAAA"}, "chunkType": "AUDIO_ONLY", "textChunk": {"text": "contradiction"}},
            {"audioChunk": "AAAA"},
        ]
        for value in cases:
            with self.subTest(value=value):
                with self.assertRaises(YandexSpeechError):
                    parser = _PCMRecords()
                    parser.feed(record(value))
                    parser.finish()

    def test_parser_rejects_empty_odd_or_container_audio(self):
        for data in (b"", b"odd", b"RIFF12345678", b"OggS12345678", b"ID3x", b"fLaC1234"):
            with self.subTest(data=data):
                with self.assertRaises(YandexSpeechError) as error:
                    parser = _PCMRecords()
                    parser.feed(audio_record(data))
                    parser.finish()
                self.assertEqual(error.exception.code, "invalid_audio")

    def test_parser_bounds_wire_record_count_record_size_and_pcm(self):
        tests = [
            ("MAX_RESPONSE_BYTES", 10, audio_record()),
            ("MAX_RECORD_BYTES", 10, b"x" * 11),
            ("MAX_RECORDS", 1, record({}) + record({})),
            ("MAX_SEGMENT_PCM_BYTES", 10, audio_record(b"\x00" * 12)),
        ]
        for constant, limit, data in tests:
            with self.subTest(constant=constant), patch("personal.yandex_speech." + constant, limit):
                with self.assertRaises(YandexSpeechError) as error:
                    parser = _PCMRecords()
                    parser.feed(data)
                    parser.finish()
                self.assertEqual(error.exception.code, "response_too_large")

    def test_parser_error_envelopes_never_expose_messages_or_partial_audio(self):
        for code, expected in [(16, "authentication_failed"), (7, "permission_denied"),
                               (8, "rate_limited"), (4, "request_timeout"), (14, "provider_unavailable")]:
            parser = _PCMRecords()
            parser.feed(audio_record())
            data = json.dumps({"error": {"code": code, "message": KEY + " provider-private-body"}}).encode()
            with self.assertRaises(YandexSpeechError) as error:
                parser.feed(data)
                parser.finish()
            self.assertEqual(error.exception.code, expected)
            self.assert_safe(error.exception)

    def test_parser_rejects_malformed_and_truncated_json(self):
        for data in (b"[]", b"null", b"not JSON", b'{"result":', b'{"result":null}', b'{"result":[]}', b'{"error":"private"}'):
            with self.subTest(data=data):
                with self.assertRaises(YandexSpeechError):
                    parser = _PCMRecords()
                    parser.feed(data)
                    parser.finish()

    async def test_http_errors_safe_and_not_retried(self):
        for status, expected in [(401, "authentication_failed"), (403, "permission_denied"),
                                 (402, "quota_limited"), (429, "rate_limited"),
                                 (504, "request_timeout"), (500, "provider_unavailable"), (400, "request_rejected")]:
            with self.subTest(status=status):
                self.requests.clear()
                self.reply = lambda request: httpx.Response(status, text=KEY + " provider-private-body")
                with self.assertRaises(YandexSpeechError) as error:
                    await self.speech.configure(KEY)
                self.assertEqual(error.exception.code, expected)
                self.assertIsInstance(error.exception, SpeechError)
                self.assert_safe(error.exception)
                self.assertEqual(len(self.requests), 1)
                self.assertFalse(self.path.exists())

    async def test_redirect_is_never_followed_with_credentials(self):
        self.reply = lambda request: httpx.Response(302, headers={"location": "https://other.example/"})
        with self.assertRaises(YandexSpeechError) as error:
            await self.speech.configure(KEY)
        self.assertEqual(error.exception.code, "request_rejected")
        self.assertEqual(len(self.requests), 1)

    async def test_bad_content_type_content_length_and_stream_close(self):
        self.reply = lambda request: httpx.Response(200, content=PCM, headers={"content-type": "audio/wav"})
        with self.assertRaises(YandexSpeechError) as error:
            await self.speech.configure(KEY)
        self.assertEqual(error.exception.code, "invalid_response")
        self.reply = lambda request: httpx.Response(200, content=b"", headers={"content-length": "999999999"})
        with self.assertRaises(YandexSpeechError) as error:
            await self.speech.configure(KEY)
        self.assertEqual(error.exception.code, "response_too_large")
        stream = Chunks([b"x" * 200])
        self.reply = lambda request: httpx.Response(200, stream=stream)
        with patch("personal.yandex_speech.MAX_RESPONSE_BYTES", 100):
            with self.assertRaises(YandexSpeechError):
                await self.speech.configure(KEY)
        self.assertTrue(stream.closed)

    async def test_transport_timeout_is_safe_without_retry(self):
        def fail(request):
            raise httpx.ReadTimeout(KEY + " provider-private-body", request=request)
        self.reply = fail
        with self.assertRaises(YandexSpeechError) as error:
            await self.speech.configure(KEY)
        self.assertEqual(error.exception.code, "request_timeout")
        self.assert_safe(error.exception)
        self.assertEqual(len(self.requests), 1)

    async def test_absolute_request_deadline_and_whole_operation_deadline(self):
        async def slow(request):
            await asyncio.sleep(10)
        self.reply = slow
        with patch("personal.yandex_speech.REQUEST_TIMEOUT", 0.01):
            with self.assertRaises(YandexSpeechError) as error:
                await self.speech.configure(KEY)
        self.assertEqual(error.exception.code, "request_timeout")
        self.reply = None
        await self.speech.configure(KEY)
        self.requests.clear()
        async def short_delay(request):
            await asyncio.sleep(0.03)
            return httpx.Response(200, content=audio_record())
        self.reply = short_delay
        with patch("personal.yandex_speech.OPERATION_TIMEOUT", 0.05):
            with self.assertRaises(YandexSpeechError) as error:
                await self.speech.synthesize_wav("а" * 800)
        self.assertEqual(error.exception.code, "request_timeout")
        self.assertEqual(len(self.requests), 2)

    async def test_failure_after_first_segment_does_not_retry_or_return_partial_audio(self):
        await self.speech.configure(KEY)
        self.requests.clear()
        self.reply = lambda request: httpx.Response(200, content=audio_record()) if len(self.requests) == 1 else httpx.Response(503)
        with self.assertRaises(YandexSpeechError) as error:
            await self.speech.synthesize_wav("а" * 800)
        self.assertEqual(error.exception.code, "provider_unavailable")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.speech.config_status()["voice_id"], "sofia")
        self.assertTrue(self.speech.config_status()["enabled"])

    async def test_total_audio_cap_spans_multiple_segments(self):
        await self.speech.configure(KEY)
        self.requests.clear()
        with patch("personal.yandex_speech.MAX_PCM_BYTES", len(PCM) + 1):
            with self.assertRaises(YandexSpeechError) as error:
                await self.speech.synthesize_wav("а" * 800)
        self.assertEqual(error.exception.code, "response_too_large")
        self.assertEqual(len(self.requests), 2)

    async def test_failed_activation_preserves_previous_settings_preview_and_file(self):
        await self.speech.configure(KEY)
        original, status = self.path.read_bytes(), self.speech.config_status()
        self.reply = lambda request: httpx.Response(403, text=KEY)
        with self.assertRaises(YandexSpeechError):
            await self.speech.configure(voice_id="vera")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.speech.config_status(), status)
        self.assert_wav(self.speech.take_preview())

    async def test_atomic_save_error_preserves_old_config_and_removes_temporary(self):
        await self.speech.configure(KEY)
        original = self.path.read_bytes()
        with patch("personal.yandex_speech.os.replace", side_effect=OSError(KEY)):
            with self.assertRaises(YandexSpeechError) as error:
                await self.speech.configure(voice_id="vera")
        self.assertEqual(error.exception.code, "storage_unavailable")
        self.assert_safe(error.exception)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.speech.config_status()["voice_id"], "sofia")
        self.assertEqual(list(self.path.parent.glob(".yandex-speech-*")), [])

    async def test_env_defaults_to_sofia_without_startup_validation_or_billing(self):
        with patch.dict(os.environ, {"YANDEX_SPEECHKIT_API_KEY": KEY}):
            speech = YandexSpeech(self.client, self.store)
        status = await speech.warmup()
        self.assertEqual(status["status"], "configured")
        self.assertEqual(status["voice_id"], "sofia")
        self.assertEqual(status["source"], "environment")
        self.assertFalse(status["verified"])
        self.assertEqual(self.requests, [])
        self.assertFalse(self.path.exists())
        self.assert_safe(status)

    async def test_disable_and_clear_override_env_across_restart(self):
        with patch.dict(os.environ, {"YANDEX_SPEECHKIT_API_KEY": KEY, "YANDEX_SPEECHKIT_VOICE": "vera"}):
            speech = YandexSpeech(self.client, self.store)
            await speech.disable()
            self.assertNotIn(KEY, self.path.read_text())
            restarted = YandexSpeech(self.client, self.store)
            self.assertEqual((await restarted.warmup())["status"], "disabled")
            with self.assertRaises(YandexSpeechError) as error:
                await restarted.synthesize_wav("Привет")
            self.assertEqual(error.exception.code, "disabled")
            self.assertEqual(self.requests, [])
            await restarted.configure(voice_id="vera")
            await restarted.clear()
            self.assertNotIn(KEY, self.path.read_text())
            self.assertEqual(os.environ["YANDEX_SPEECHKIT_API_KEY"], KEY)
            again = YandexSpeech(self.client, self.store)
            self.assertFalse(again.config_status()["enabled"])
            self.assertIsNone(restarted.take_preview())

    async def test_clear_removes_saved_key_and_prevents_reuse(self):
        await self.speech.configure(KEY)
        result = await self.speech.clear()
        self.assertFalse(result["enabled"])
        self.assertFalse(result["configured"])
        self.assertNotIn(KEY, self.path.read_text())
        with self.assertRaises(YandexSpeechError) as error:
            await self.speech.configure()
        self.assertEqual(error.exception.code, "invalid_key")

    async def test_pending_clear_wins_over_running_configure(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def reply(request):
            entered.set()
            await release.wait()
            return httpx.Response(200, content=audio_record())
        self.reply = reply
        configuring = asyncio.create_task(self.speech.configure(KEY))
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

    async def test_parallel_synthesis_is_busy_and_does_not_duplicate_requests(self):
        await self.speech.configure(KEY)
        entered, release = asyncio.Event(), asyncio.Event()
        async def reply(request):
            entered.set()
            await release.wait()
            return httpx.Response(200, content=audio_record())
        self.reply = reply
        self.requests.clear()
        task = asyncio.create_task(self.speech.synthesize_wav("Первый ответ"))
        await entered.wait()
        with self.assertRaises(YandexSpeechError) as error:
            await self.speech.synthesize_wav("Второй ответ")
        self.assertEqual(error.exception.code, "busy")
        release.set()
        await task
        self.assertEqual(len(self.requests), 1)

    async def test_cancelled_activation_cannot_save_after_cancellation(self):
        entered = asyncio.Event()
        async def reply(request):
            entered.set()
            await asyncio.sleep(10)
        self.reply = reply
        task = asyncio.create_task(self.speech.configure(KEY))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.path.exists())
        self.assertFalse(self.speech.config_status()["enabled"])

    async def test_unsafe_permissions_malformed_config_and_symlink_are_fail_closed(self):
        self.path.write_text(json.dumps({"version": 1, "enabled": True, "api_key": KEY, "voice_id": "sofia"}))
        self.path.chmod(0o644)
        with patch.dict(os.environ, {"YANDEX_SPEECHKIT_API_KEY": KEY}):
            unsafe = YandexSpeech(self.client, self.store)
            self.assertFalse(unsafe.config_status()["enabled"])
            self.assertEqual(unsafe.config_status()["last_error"], "unsafe_storage")
        self.path.chmod(0o600)
        self.path.write_text(KEY + " provider-private-body")
        broken = YandexSpeech(self.client, self.store)
        self.assertEqual(broken.config_status()["last_error"], "unsafe_storage")
        self.assert_safe(broken.config_status())
        self.path.unlink()
        other = self.path.parent / "other"
        other.write_text("unchanged")
        self.path.symlink_to(other)
        symlink = YandexSpeech(self.client, self.store)
        with self.assertRaises(YandexSpeechError):
            await symlink.configure(KEY)
        with self.assertRaises(YandexSpeechError):
            await symlink.clear()
        self.assertEqual(other.read_text(), "unchanged")
        self.assertEqual(self.requests, [])

    async def test_invalid_env_and_saved_male_voice_never_become_ready(self):
        with patch.dict(os.environ, {"YANDEX_SPEECHKIT_API_KEY": KEY, "YANDEX_SPEECHKIT_VOICE": "vasily"}):
            speech = YandexSpeech(self.client, self.store)
            self.assertEqual((await speech.warmup())["last_error"], "invalid_voice")
            self.assertFalse(speech.config_status()["enabled"])
        self.path.write_text(json.dumps({"version": 1, "enabled": True, "api_key": KEY, "voice_id": "vasily"}))
        self.path.chmod(0o600)
        speech = YandexSpeech(self.client, self.store)
        self.assertEqual(speech.config_status()["last_error"], "unsafe_storage")
        self.assertEqual(self.requests, [])

    async def test_valid_file_takes_precedence_over_invalid_environment_settings(self):
        await self.speech.configure(KEY, "vera")
        self.requests.clear()
        with patch.dict(os.environ, {"YANDEX_SPEECHKIT_API_KEY": "invalid\nkey", "YANDEX_SPEECHKIT_VOICE": "vasily"}):
            speech = YandexSpeech(self.client, self.store)
        status = await speech.warmup()
        self.assertEqual(status["status"], "configured")
        self.assertEqual(status["source"], "file")
        self.assertEqual(status["voice_id"], "vera")
        self.assertIsNone(status["last_error"])
        self.assertEqual(self.requests, [])

    async def test_memory_store_requires_explicit_persistent_path_before_audition(self):
        speech = YandexSpeech(self.client, types.SimpleNamespace(path=":memory:"))
        with self.assertRaises(YandexSpeechError) as error:
            await speech.configure(KEY)
        self.assertEqual(error.exception.code, "storage_unavailable")
        self.assertEqual(self.requests, [])

    async def test_fixed_ffmpeg_command_encodes_wave_on_stdin_without_shell(self):
        await self.speech.configure(KEY)
        with patch("personal.yandex_speech.subprocess.run", return_value=types.SimpleNamespace(returncode=0, stdout=OGG)) as run:
            output = await self.speech.synthesize("Готово. $(touch /tmp/no) `echo no`")
        self.assertEqual(output, OGG)
        args, kwargs = run.call_args
        self.assertEqual(args[0][0], FFMPEG_PATH)
        self.assertNotIn("touch", " ".join(args[0]))
        self.assertNotIn(KEY, " ".join(args[0]))
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["timeout"], 15)
        self.assertEqual(args[0][args[0].index("-protocol_whitelist") + 1], "pipe")
        self.assert_wav(kwargs["input"])

    async def test_encoding_errors_are_safe_without_changing_provider_or_voice(self):
        await self.speech.configure(KEY)
        for result in (types.SimpleNamespace(returncode=1, stdout=KEY.encode()),
                       types.SimpleNamespace(returncode=0, stdout=b"not ogg")):
            with patch("personal.yandex_speech.subprocess.run", return_value=result):
                with self.assertRaises(YandexSpeechError) as error:
                    await self.speech.synthesize("Привет")
            self.assertEqual(error.exception.code, "encoding_failed")
            self.assert_safe(error.exception)
        with patch("personal.yandex_speech.subprocess.run", side_effect=subprocess.TimeoutExpired(KEY, 15)):
            with self.assertRaises(YandexSpeechError):
                await self.speech.synthesize("Привет")
        self.assertEqual(self.speech.config_status()["voice_id"], "sofia")
        self.assertTrue(self.speech.config_status()["enabled"])


if __name__ == "__main__":
    unittest.main()
