"""Owner-configured Yandex SpeechKit LiveTTS, with no automatic fallback.

Only owner-authenticated handlers may expose configure/disable/clear. Voices is
a static public catalogue, not a credential check. Warmup never makes a billed
request; only explicit activation or a requested speech reply contacts Yandex.

Official contracts checked 2026-12-09:
https://aistudio.yandex.ru/ru/docs/speechkit/tts/api/tts-v3-rest
https://aistudio.yandex.ru/ru/docs/speechkit/tts-v3/api-ref/Synthesizer/utteranceSynthesis
https://aistudio.yandex.ru/ru/docs/speechkit/tts/voices
https://github.com/yandex-cloud/cloudapi/blob/master/yandex/cloud/ai/tts/v3/tts.proto

The REST gateway emits JSON records with a result envelope, containing audio
and text separately. Only result.audioChunk.data is audio. LiveTTS uses
AUDIO_ONLY/TEXT_ONLY/NO_SPEAKABLE_TEXT; metadata records are not errors.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import os
import re
import stat
import subprocess
import tempfile
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .speech import SpeechError, prepare_speech_text


ENDPOINT = "https://tts.api.cloud.yandex.net/tts/v3/utteranceSynthesis"
MODEL_ID = "livetts"
SAMPLE_RATE = 24000
SEGMENT_CHARS = 240
REQUEST_TIMEOUT = 15.0
OPERATION_TIMEOUT = 45.0
MAX_SEGMENT_PCM_BYTES = SAMPLE_RATE * 2 * 24
MAX_PCM_BYTES = SAMPLE_RATE * 2 * 120
MAX_RECORD_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_RECORDS = 512
MAX_CONFIG_BYTES = 8192
MAX_OGG_BYTES = 2 * 1024 * 1024
FFMPEG_PATH = "/usr/bin/ffmpeg"
AUDITION_TEXT = "Привет. Я готова помочь."
FEMALE_VOICES = {"sofia": "Софья", "vera": "Вера"}

_KEY = re.compile(r"[A-Za-z0-9._-]{8,512}\Z")
_ERRORS = {
    "not_configured": "Голос Яндекса ещё не подключён.",
    "disabled": "Голос Яндекса выключен в настройках.",
    "invalid_key": "Нужна секретная часть API-ключа Yandex SpeechKit.",
    "invalid_voice": "Выберите женский голос Софьи или Веры.",
    "authentication_failed": "Яндекс отклонил API-ключ. Проверьте ключ и срок его действия.",
    "permission_denied": "Проверьте права ключа на синтез речи и платёжный аккаунт Яндекса.",
    "quota_limited": "Для синтеза недоступна оплаченная квота Яндекса.",
    "rate_limited": "Яндекс временно ограничил число запросов или доступную квоту.",
    "request_timeout": "Яндекс не подготовил голосовой ответ вовремя. Ответ доступен в тексте.",
    "provider_unavailable": "Голос Яндекса временно недоступен. Ответ доступен в тексте.",
    "request_rejected": "Яндекс не принял запрос голосового ответа.",
    "invalid_response": "Сервис голоса вернул некорректный ответ.",
    "response_too_large": "Ответ сервиса голоса превысил допустимый размер.",
    "invalid_audio": "Сервис голоса вернул некорректное аудио.",
    "invalid_text": "Для голосового ответа нужен текст до 800 символов.",
    "busy": "Помощница ещё готовит предыдущий голосовой ответ.",
    "storage_unavailable": "Не удалось безопасно сохранить настройки голоса.",
    "unsafe_storage": "Хранилище настроек голоса недоступно для безопасного чтения.",
    "encoding_failed": "Не удалось подготовить голосовое сообщение. Ответ доступен в тексте.",
}
_HTTP_ERRORS = {401: "authentication_failed", 403: "permission_denied", 402: "quota_limited",
                429: "rate_limited", 408: "request_timeout", 504: "request_timeout"}
_GRPC_ERRORS = {3: "request_rejected", 4: "request_timeout", 7: "permission_denied",
                8: "rate_limited", 14: "provider_unavailable", 16: "authentication_failed"}


class YandexSpeechError(SpeechError):
    """Fixed safe message and machine code, never provider body or credentials."""

    def __init__(self, code: str):
        self.code = code if code in _ERRORS else "provider_unavailable"
        super().__init__(_ERRORS[self.code])


@dataclass(frozen=True)
class _Settings:
    key: str = field(repr=False)
    voice_id: str
    source: str = "file"


def _key(value: object) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise YandexSpeechError("invalid_key")
    return value


def _voice(value: object) -> str:
    if not isinstance(value, str) or value not in FEMALE_VOICES:
        raise YandexSpeechError("invalid_voice")
    return value


def _segments(text: str) -> list[str]:
    """Preserve all speakable content; prefer sentence/word boundaries <=240."""
    try:
        remaining = prepare_speech_text(text)
    except SpeechError:
        raise YandexSpeechError("invalid_text") from None
    chunks = []
    while len(remaining) > SEGMENT_CHARS:
        window = remaining[:SEGMENT_CHARS]
        boundaries = [m.end() for m in re.finditer(r"[.!?;…](?:\s|$)", window)]
        split = next((p for p in reversed(boundaries) if p >= SEGMENT_CHARS // 2), 0)
        if not split:
            split = window.rfind(" ")
        if split < SEGMENT_CHARS // 2:
            split = SEGMENT_CHARS
        chunks.append(remaining[:split].strip())
        remaining = remaining[split:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


class _PCMRecords:
    """Bounded NDJSON/result decoder. Never searches arbitrary JSON for Base64."""

    def __init__(self):
        self._pending = bytearray()
        self._audio = bytearray()
        self._received = 0
        self._count = 0

    def feed(self, chunk: bytes) -> None:
        self._received += len(chunk)
        if self._received > MAX_RESPONSE_BYTES:
            raise YandexSpeechError("response_too_large")
        self._pending.extend(chunk)
        while True:
            end = self._pending.find(b"\n")
            if end < 0:
                break
            if end > MAX_RECORD_BYTES:
                raise YandexSpeechError("response_too_large")
            line = bytes(self._pending[:end])
            del self._pending[:end + 1]
            self._record(line)
        if len(self._pending) > MAX_RECORD_BYTES:
            raise YandexSpeechError("response_too_large")

    def _record(self, line: bytes) -> None:
        if not line.strip():
            return
        self._count += 1
        if self._count > MAX_RECORDS:
            raise YandexSpeechError("response_too_large")
        try:
            envelope = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            raise YandexSpeechError("invalid_response") from None
        if not isinstance(envelope, dict):
            raise YandexSpeechError("invalid_response")
        if "error" in envelope:
            error = envelope["error"]
            number = error.get("code") if isinstance(error, dict) else None
            code = _GRPC_ERRORS.get(number, "provider_unavailable") if type(number) is int else "provider_unavailable"
            raise YandexSpeechError(code)
        result = envelope.get("result")
        if not isinstance(result, dict):
            raise YandexSpeechError("invalid_response")
        audio = result.get("audioChunk")
        if audio is None:
            # Text, timings and other metadata do not carry audio.
            return
        if not isinstance(audio, dict):
            raise YandexSpeechError("invalid_response")
        encoded = audio.get("data")
        if encoded in (None, ""):
            return
        # Enum strings are normal protobuf JSON; numeric enum 1 is also valid.
        # An absent type is accepted for the documented result.audioChunk form.
        kind = result.get("chunkType")
        if not (kind is None or kind == "AUDIO_ONLY" or type(kind) is int and kind == 1):
            raise YandexSpeechError("invalid_response")
        if result.get("textChunk"):
            raise YandexSpeechError("invalid_response")
        if not isinstance(encoded, str):
            raise YandexSpeechError("invalid_audio")
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError, UnicodeError):
            raise YandexSpeechError("invalid_audio") from None
        if len(self._audio) + len(decoded) > MAX_SEGMENT_PCM_BYTES:
            raise YandexSpeechError("response_too_large")
        self._audio.extend(decoded)

    def finish(self) -> bytes:
        self._record(bytes(self._pending))
        self._pending.clear()
        raw = bytes(self._audio)
        if (len(raw) < 2 or len(raw) % 2
                or raw.startswith((b"RIFF", b"OggS", b"ID3", b"fLaC"))):
            raise YandexSpeechError("invalid_audio")
        return raw


class YandexSpeech:
    def __init__(self, client: httpx.AsyncClient, store=None,
                 config_path: str | Path | None = None):
        self._client = client
        if config_path is not None:
            self._path: Path | None = Path(config_path)
        elif store is not None and getattr(store, "path", None) == ":memory:":
            self._path = None
        else:
            store_path = getattr(store, "path", None)
            root = Path(store_path).parent if store_path else Path(os.getenv("ASSISTANT_DATA_DIR", "/data"))
            self._path = root / "yandex_speech.json"
        self._lock = asyncio.Lock()
        self._settings: _Settings | None = None
        self._env: _Settings | None = None
        self._saved: dict | None = None
        self._enabled = False
        self._explicitly_disabled = False
        self._verified = False
        self._last_error: str | None = None
        self._latency_ms: int | None = None
        self._preview: bytes | None = None
        env_key = os.getenv("YANDEX_SPEECHKIT_API_KEY", "")
        env_voice = os.getenv("YANDEX_SPEECHKIT_VOICE", "") or "sofia"
        self._environment_key_present = bool(env_key)
        if env_key:
            try:
                self._env = _Settings(_key(env_key), _voice(env_voice), "environment")
            except YandexSpeechError as exc:
                self._last_error = exc.code
        try:
            self._apply(self._read())
            if self._settings is not None:
                # A valid saved key takes precedence over a stale env setting.
                self._last_error = None
        except YandexSpeechError as exc:
            # Unsafe local state cannot silently activate an environment key.
            self._last_error = exc.code
            self._enabled = False

    def _read(self) -> dict | None:
        if self._path is None:
            return None
        try:
            fd = os.open(self._path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return None
        except OSError:
            raise YandexSpeechError("unsafe_storage") from None
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                    or info.st_uid != os.getuid() or info.st_size > MAX_CONFIG_BYTES):
                raise YandexSpeechError("unsafe_storage")
            with os.fdopen(fd, "rb") as source:
                fd = -1
                raw = source.read(MAX_CONFIG_BYTES + 1)
            if len(raw) > MAX_CONFIG_BYTES:
                raise YandexSpeechError("unsafe_storage")
            value = json.loads(raw)
            if (not isinstance(value, dict) or value.get("version") != 1
                    or type(value.get("enabled")) is not bool):
                raise YandexSpeechError("unsafe_storage")
            return value
        except YandexSpeechError:
            raise
        except (OSError, ValueError, UnicodeError, RecursionError):
            raise YandexSpeechError("unsafe_storage") from None
        finally:
            if fd >= 0:
                os.close(fd)

    def _apply(self, saved: dict | None) -> None:
        settings = self._env
        if saved and (saved.get("api_key") or saved.get("voice_id")):
            try:
                settings = _Settings(_key(saved.get("api_key")), _voice(saved.get("voice_id")))
            except YandexSpeechError:
                raise YandexSpeechError("unsafe_storage") from None
        self._saved = saved
        self._settings = settings
        self._explicitly_disabled = saved is not None and saved.get("enabled") is False
        self._enabled = settings is not None and not self._explicitly_disabled
        self._verified = False

    def _save(self, payload: dict) -> None:
        if self._path is None:
            raise YandexSpeechError("storage_unavailable")
        temporary = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self._path.is_symlink():
                raise YandexSpeechError("unsafe_storage")
            fd, temporary = tempfile.mkstemp(prefix=".yandex-speech-", dir=self._path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                os.fchmod(target.fileno(), 0o600)
                json.dump(payload, target, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, self._path)
            temporary = None
        except YandexSpeechError:
            raise
        except (OSError, ValueError, UnicodeError):
            raise YandexSpeechError("storage_unavailable") from None
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def config_status(self) -> dict:
        if self._explicitly_disabled:
            status = "disabled"
        elif self._last_error:
            status = "unavailable"
        elif self._settings is None:
            status = "not_configured"
        else:
            status = "ready" if self._verified else "configured"
        return {
            "backend": "yandex_speechkit", "status": status,
            "configured": self._settings is not None, "enabled": self._enabled,
            "verified": self._verified, "model": MODEL_ID, "role": "casual",
            "voice_id": self._settings.voice_id if self._settings else "",
            "voice_name": FEMALE_VOICES[self._settings.voice_id] if self._settings else "",
            "gender": "female", "source": self._settings.source if self._settings else "none",
            "environment_key_present": self._environment_key_present,
            "last_error": self._last_error, "last_latency_ms": self._latency_ms,
        }

    @staticmethod
    def voices() -> dict:
        """Public fixed choices; this makes no request and never verifies a key."""
        return {"voices": [{"id": key, "name": name, "gender": "female", "role": "casual"}
                           for key, name in FEMALE_VOICES.items()],
                "model": MODEL_ID, "verified": False, "source": "official_catalogue"}

    async def warmup(self) -> dict:
        """No network/credits on startup; verification is process-local only."""
        return self.config_status()

    def _resolve_key(self, key: str) -> str:
        if key == "" and self._settings:
            return self._settings.key
        return _key(key)

    def _active(self) -> _Settings:
        if self._explicitly_disabled:
            raise YandexSpeechError("disabled")
        if not self._enabled or self._settings is None:
            raise YandexSpeechError("not_configured")
        return self._settings

    async def _request_pcm(self, settings: _Settings, text: str) -> bytes:
        payload = {
            "model": MODEL_ID, "text": text,
            "hints": [{"voice": settings.voice_id}, {"role": "casual"}],
            "outputAudioSpec": {"rawAudio": {"audioEncoding": "LINEAR16_PCM", "sampleRateHertz": "24000"}},
            "loudnessNormalizationType": "LUFS",
        }
        parser = _PCMRecords()
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with self._client.stream(
                    "POST", ENDPOINT, json=payload,
                    headers={"Authorization": "Api-Key " + settings.key, "Accept": "application/json"},
                    timeout=httpx.Timeout(REQUEST_TIMEOUT, connect=5), follow_redirects=False,
                ) as response:
                    code = response.status_code
                    if code != 200:
                        raise YandexSpeechError(_HTTP_ERRORS.get(code, "provider_unavailable" if code >= 500 else "request_rejected"))
                    kind = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if kind not in ("", "application/json", "application/x-ndjson"):
                        raise YandexSpeechError("invalid_response")
                    size = response.headers.get("content-length", "")
                    if size.isdigit() and int(size) > MAX_RESPONSE_BYTES:
                        raise YandexSpeechError("response_too_large")
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        parser.feed(chunk)
                    return parser.finish()
        except YandexSpeechError:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise YandexSpeechError("request_timeout") from None
        except (httpx.HTTPError, OSError, ValueError):
            raise YandexSpeechError("provider_unavailable") from None

    async def _wav(self, settings: _Settings, parts: list[str]) -> tuple[bytes, int]:
        start = time.monotonic()
        audio = bytearray()
        for part in parts:
            chunk = await self._request_pcm(settings, part)
            if len(audio) + len(chunk) > MAX_PCM_BYTES:
                raise YandexSpeechError("response_too_large")
            audio.extend(chunk)
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            wav.writeframes(audio)
        return output.getvalue(), max(0, round((time.monotonic() - start) * 1000))

    async def configure(self, key: str = "", voice_id: str = "sofia") -> dict:
        """One explicitly requested audition before a credential/voice is saved."""
        voice_id = _voice(voice_id)
        if self._path is None:
            raise YandexSpeechError("storage_unavailable")
        if self._path.is_symlink():
            raise YandexSpeechError("unsafe_storage")
        if self._lock.locked():
            raise YandexSpeechError("busy")
        async with self._lock:
            candidate = _Settings(self._resolve_key(key), voice_id)
            try:
                async with asyncio.timeout(OPERATION_TIMEOUT):
                    audition, elapsed = await self._wav(candidate, [AUDITION_TEXT])
            except TimeoutError:
                raise YandexSpeechError("request_timeout") from None
            payload = {"version": 1, "enabled": True, "api_key": candidate.key,
                       "voice_id": voice_id, "model": MODEL_ID}
            self._save(payload)
            self._apply(payload)
            self._last_error = None
            self._latency_ms = elapsed
            self._verified = True
            self._preview = audition
            return self.config_status()

    def take_preview(self) -> bytes | None:
        preview, self._preview = self._preview, None
        return preview

    async def disable(self) -> dict:
        async with self._lock:
            payload = dict(self._saved or {"version": 1})
            payload["enabled"] = False
            self._save(payload)
            self._apply(payload)
            self._last_error = None
            self._latency_ms = None
            self._preview = None
            return self.config_status()

    async def clear(self) -> dict:
        async with self._lock:
            payload = {"version": 1, "enabled": False}
            self._save(payload)
            self._apply(payload)
            self._last_error = None
            self._latency_ms = None
            self._preview = None
            return self.config_status()

    @staticmethod
    def _encode_ogg(wav_bytes: bytes) -> bytes:
        command = [FFMPEG_PATH, "-hide_banner", "-loglevel", "error", "-nostdin",
                   "-protocol_whitelist", "pipe", "-f", "wav", "-i", "pipe:0",
                   "-vn", "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "32k",
                   "-vbr", "on", "-application", "voip", "-compression_level", "5",
                   "-t", "120", "-f", "ogg", "pipe:1"]
        try:
            result = subprocess.run(command, input=wav_bytes, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=15, check=False, shell=False)
        except (OSError, subprocess.SubprocessError):
            raise YandexSpeechError("encoding_failed") from None
        audio = result.stdout
        if (result.returncode != 0 or not isinstance(audio, bytes)
                or not 32 < len(audio) <= MAX_OGG_BYTES or not audio.startswith(b"OggS")
                or b"OpusHead" not in audio[:256]):
            raise YandexSpeechError("encoding_failed")
        return audio

    async def _synthesize(self, text: str, *, ogg: bool) -> bytes:
        parts = _segments(text)
        if self._lock.locked():
            raise YandexSpeechError("busy")
        async with self._lock:
            try:
                settings = self._active()
                async with asyncio.timeout(OPERATION_TIMEOUT):
                    wav_bytes, elapsed = await self._wav(settings, parts)
                    self._verified = True
                    self._latency_ms = elapsed
                    self._last_error = None
                    return await asyncio.to_thread(self._encode_ogg, wav_bytes) if ogg else wav_bytes
            except TimeoutError:
                self._last_error = "request_timeout"
                raise YandexSpeechError("request_timeout") from None
            except YandexSpeechError as exc:
                self._last_error = exc.code
                if exc.code in ("authentication_failed", "permission_denied"):
                    self._verified = False
                raise

    async def synthesize_wav(self, text: str) -> bytes:
        return await self._synthesize(text, ogg=False)

    async def synthesize(self, text: str) -> bytes:
        return await self._synthesize(text, ogg=True)
