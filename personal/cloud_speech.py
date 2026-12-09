"""Optional ElevenLabs speech, selected explicitly by the account owner.

Only the owner-authenticated web controller may expose configuration methods.
This module has no HTTP routes and never sends Telegram messages. Inspecting a
key and warming up are read-only; configure performs one short, billed audition
before it commits credentials. There is no automatic voice/provider fallback.

Official API documentation, checked 2026-12-09:
https://elevenlabs.io/docs/api-reference/voices/search
https://elevenlabs.io/docs/api-reference/text-to-speech/convert
https://elevenlabs.io/docs/overview/models
Flash v2.5 supports Russian via the ordinary TTS endpoint. v4 Turbo requires a
different websocket protocol. Provider latency claims are not measured app
latencies; last_latency_ms below measures a completed request in this process.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import stat
import subprocess
import tempfile
import time
import unicodedata
import wave
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .speech import SpeechError, prepare_speech_text


API_ROOT = "https://api.elevenlabs.io"
MODEL_ID = "eleven_flash_v2_5"
OUTPUT_FORMAT = "pcm_24000"
SAMPLE_RATE = 24000
REQUEST_TIMEOUT = 15.0
MAX_AUDIO_SECONDS = 120
MAX_PCM_BYTES = SAMPLE_RATE * 2 * MAX_AUDIO_SECONDS
MAX_JSON_BYTES = 1024 * 1024
MAX_CONFIG_BYTES = 8192
MAX_VOICES = 40
MAX_OGG_BYTES = 2 * 1024 * 1024
FFMPEG_PATH = "/usr/bin/ffmpeg"
AUDITION_TEXT = "Привет. Я готова помочь."

_KEY = re.compile(r"[A-Za-z0-9._-]{8,512}\Z")
_VOICE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_ERRORS = {
    "not_configured": "Облачный голос ещё не подключён.",
    "disabled": "Облачный голос выключен в настройках.",
    "invalid_key": "Проверьте формат ключа ElevenLabs.",
    "invalid_voice": "Выберите женский голос из полученного списка.",
    "voice_unavailable": "Выбранный женский голос недоступен для этого ключа.",
    "authentication_failed": "ElevenLabs отклонил ключ или его права доступа.",
    "quota_limited": "Для этого голоса недоступна оплаченная квота ElevenLabs.",
    "rate_limited": "ElevenLabs временно ограничил число запросов.",
    "request_timeout": "Облачный голос не ответил вовремя. Ответ доступен в тексте.",
    "provider_unavailable": "Облачный голос временно недоступен. Ответ доступен в тексте.",
    "request_rejected": "ElevenLabs не принял запрос голосового ответа.",
    "invalid_response": "Сервис голоса вернул некорректный ответ.",
    "response_too_large": "Ответ сервиса голоса превысил допустимый размер.",
    "invalid_audio": "Сервис голоса вернул некорректное аудио.",
    "invalid_text": "Для голосового ответа нужен текст до 800 символов.",
    "busy": "Помощница ещё готовит предыдущий голосовой ответ.",
    "storage_unavailable": "Не удалось безопасно сохранить настройки голоса.",
    "unsafe_storage": "Хранилище настроек голоса недоступно для безопасного чтения.",
    "encoding_failed": "Не удалось подготовить голосовое сообщение. Ответ доступен в тексте.",
}


class CloudSpeechError(SpeechError):
    """Stable code and fixed safe text; never contains provider errors or keys."""

    def __init__(self, code: str):
        self.code = code if code in _ERRORS else "provider_unavailable"
        super().__init__(_ERRORS[self.code])


@dataclass(frozen=True)
class _Settings:
    key: str = field(repr=False)
    voice_id: str
    name: str = ""
    source: str = "file"


def _key(value: object) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise CloudSpeechError("invalid_key")
    return value


def _voice_id(value: object) -> str:
    if not isinstance(value, str) or not _VOICE_ID.fullmatch(value):
        raise CloudSpeechError("invalid_voice")
    return value


def _name(value: object) -> str:
    if not isinstance(value, str):
        return "Женский голос"
    # Provider-owned metadata is untrusted display text, never HTML or a URL.
    value = re.sub(r"https?://\S+|www\.\S+|<[^>]*>", " ", value, flags=re.I)
    value = "".join(c for c in value if unicodedata.category(c)[0] != "C")
    return " ".join(value.split())[:80] or "Женский голос"


class CloudSpeech:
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
            self._path = root / "elevenlabs.json"
        self._lock = asyncio.Lock()
        self._settings: _Settings | None = None
        self._env: _Settings | None = None
        self._enabled = False
        self._explicitly_disabled = False
        self._verified = False
        self._last_error: str | None = None
        self._latency_ms: int | None = None
        self._saved: dict | None = None
        self._preview: bytes | None = None
        env_key = os.getenv("ELEVENLABS_API_KEY", "")
        env_voice = os.getenv("ELEVENLABS_VOICE_ID", "")
        self._environment_key_present = bool(env_key)
        if env_key or env_voice:
            try:
                self._env = _Settings(_key(env_key), _voice_id(env_voice), source="environment")
            except CloudSpeechError as exc:
                self._last_error = exc.code
        try:
            self._apply(self._read_config())
        except CloudSpeechError as exc:
            # A malformed or permissive file must not enable an environment key.
            self._last_error = exc.code
            self._enabled = False

    def _read_config(self) -> dict | None:
        if self._path is None:
            return None
        try:
            fd = os.open(self._path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError:
            raise CloudSpeechError("unsafe_storage") from None
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                    or info.st_uid != os.getuid() or info.st_size > MAX_CONFIG_BYTES):
                raise CloudSpeechError("unsafe_storage")
            with os.fdopen(fd, "rb") as source:
                fd = -1
                raw = source.read(MAX_CONFIG_BYTES + 1)
            if len(raw) > MAX_CONFIG_BYTES:
                raise CloudSpeechError("unsafe_storage")
            value = json.loads(raw)
            if (not isinstance(value, dict) or value.get("version") != 1
                    or type(value.get("enabled")) is not bool):
                raise CloudSpeechError("unsafe_storage")
            return value
        except CloudSpeechError:
            raise
        except (OSError, ValueError, UnicodeError, RecursionError):
            raise CloudSpeechError("unsafe_storage") from None
        finally:
            if fd >= 0:
                os.close(fd)

    def _apply(self, saved: dict | None) -> None:
        settings = self._env
        if saved and (saved.get("api_key") or saved.get("voice_id")):
            try:
                settings = _Settings(_key(saved.get("api_key")), _voice_id(saved.get("voice_id")),
                                     _name(saved.get("voice_name")), "file")
            except CloudSpeechError:
                raise CloudSpeechError("unsafe_storage") from None
        self._saved = saved
        self._settings = settings
        self._explicitly_disabled = saved is not None and saved.get("enabled") is False
        self._enabled = bool(settings) and not self._explicitly_disabled
        self._verified = False

    def _save(self, payload: dict) -> None:
        if self._path is None:
            raise CloudSpeechError("storage_unavailable")
        temporary: str | None = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self._path.is_symlink():
                raise CloudSpeechError("unsafe_storage")
            fd, temporary = tempfile.mkstemp(prefix=".elevenlabs-", dir=self._path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                os.fchmod(target.fileno(), 0o600)
                json.dump(payload, target, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, self._path)
            temporary = None
        except CloudSpeechError:
            raise
        except (OSError, ValueError, UnicodeError):
            raise CloudSpeechError("storage_unavailable") from None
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
        elif not self._settings:
            status = "not_configured"
        else:
            status = "ready" if self._verified else "configured"
        return {
            "backend": "elevenlabs", "status": status,
            "configured": self._settings is not None, "enabled": self._enabled,
            "verified": self._verified, "model": MODEL_ID,
            "voice_id": self._settings.voice_id if self._settings else "",
            "voice_name": self._settings.name if self._settings else "",
            "gender": "female" if self._verified else "unverified",
            "source": self._settings.source if self._settings else "none",
            "environment_key_present": self._environment_key_present,
            "last_error": self._last_error, "last_latency_ms": self._latency_ms,
        }

    async def _request(self, method: str, path: str, key: str, *, limit: int,
                       params: dict | None = None, payload: dict | None = None) -> tuple[bytes, str]:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with self._client.stream(
                    method, API_ROOT + path, headers={"xi-api-key": key},
                    params=params, json=payload, timeout=httpx.Timeout(REQUEST_TIMEOUT, connect=5),
                    follow_redirects=False,
                ) as response:
                    code = response.status_code
                    if code in (401, 403):
                        raise CloudSpeechError("authentication_failed")
                    if code == 402:
                        raise CloudSpeechError("quota_limited")
                    if code == 429:
                        raise CloudSpeechError("rate_limited")
                    if code >= 500:
                        raise CloudSpeechError("provider_unavailable")
                    if code != 200:
                        raise CloudSpeechError("request_rejected")
                    length = response.headers.get("content-length", "")
                    if length.isdigit() and int(length) > limit:
                        raise CloudSpeechError("response_too_large")
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > limit:
                            raise CloudSpeechError("response_too_large")
                        data.extend(chunk)
                    return bytes(data), response.headers.get("content-type", "").split(";", 1)[0].lower()
        except CloudSpeechError:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise CloudSpeechError("request_timeout") from None
        except (httpx.HTTPError, OSError, ValueError):
            raise CloudSpeechError("provider_unavailable") from None

    async def _voices(self, key: str, voice_id: str | None = None) -> dict:
        params = {"gender": "female", "page_size": 100, "include_total_count": "false"}
        if voice_id:
            params["voice_ids"] = voice_id
        raw, _ = await self._request("GET", "/v2/voices", key, limit=MAX_JSON_BYTES, params=params)
        try:
            payload = json.loads(raw)
            rows = payload.get("voices") if isinstance(payload, dict) else None
            if not isinstance(rows, list) or len(rows) > 1000:
                raise CloudSpeechError("invalid_response")
            voices, seen = [], set()
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("labels"), dict):
                    continue
                gender = row["labels"].get("gender")
                if not isinstance(gender, str) or gender.casefold() != "female":
                    continue
                try:
                    identifier = _voice_id(row.get("voice_id"))
                except CloudSpeechError:
                    continue
                if identifier in seen or (voice_id and identifier != voice_id):
                    continue
                seen.add(identifier)
                voices.append({"id": identifier, "name": _name(row.get("name")), "gender": "female"})
            return {"voices": voices[:MAX_VOICES], "truncated": bool(payload.get("has_more")) or len(voices) > MAX_VOICES,
                    "model": MODEL_ID}
        except CloudSpeechError:
            raise
        except (ValueError, UnicodeError, RecursionError):
            raise CloudSpeechError("invalid_response") from None

    def _resolve_key(self, key: str) -> str:
        if key == "" and self._settings is not None:
            return self._settings.key
        return _key(key)

    async def inspect_key(self, key: str = "") -> dict:
        """Only list voices; do not save credentials or consume synthesis credits."""
        return await self._voices(self._resolve_key(key))

    async def _checked_voice(self, key: str, voice_id: str) -> dict:
        fetched = await self._voices(key, voice_id)
        for voice in fetched["voices"]:
            if voice["id"] == voice_id:
                return voice
        raise CloudSpeechError("voice_unavailable")

    async def _audio(self, settings: _Settings, spoken: str) -> bytes:
        start = time.monotonic()
        raw, content_type = await self._request(
            "POST", f"/v1/text-to-speech/{settings.voice_id}", settings.key,
            params={"output_format": OUTPUT_FORMAT}, limit=MAX_PCM_BYTES,
            payload={"text": spoken, "model_id": MODEL_ID, "language_code": "ru"},
        )
        # PCM is raw S16LE, mono. Never relabel a JSON error or compressed audio
        # as PCM/WAV. Some provider gateways use application/octet-stream.
        if (content_type not in ("application/octet-stream", "audio/pcm", "audio/x-pcm", "audio/raw", "")
                or not 2 <= len(raw) <= MAX_PCM_BYTES or len(raw) % 2
                or raw.startswith((b"RIFF", b"OggS", b"ID3", b"<!", b"<html"))):
            raise CloudSpeechError("invalid_audio")
        # A PCM sample may legitimately start with ASCII '{' or '['. Reject an
        # actual JSON document, rather than rejecting that single sample value.
        if raw.lstrip().startswith((b"{", b"[")):
            try:
                json.loads(raw)
            except (ValueError, UnicodeError, RecursionError):
                pass
            else:
                raise CloudSpeechError("invalid_audio")
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(SAMPLE_RATE)
            output.writeframes(raw)
        self._latency_ms = max(0, round((time.monotonic() - start) * 1000))
        return buffer.getvalue()

    async def configure(self, key: str = "", voice_id: str = "") -> dict:
        """Explicit activation: verify a female voice, audition, then atomically save."""
        voice_id = _voice_id(voice_id)
        if self._path is None:
            raise CloudSpeechError("storage_unavailable")
        if self._lock.locked():
            raise CloudSpeechError("busy")
        async with self._lock:
            key = self._resolve_key(key)
            selected = await self._checked_voice(key, voice_id)
            candidate = _Settings(key, voice_id, selected["name"])
            audition = await self._audio(candidate, AUDITION_TEXT)
            payload = {"version": 1, "enabled": True, "api_key": key, "voice_id": voice_id,
                       "voice_name": candidate.name, "model": MODEL_ID}
            self._save(payload)
            self._apply(payload)
            self._verified = True
            self._last_error = None
            self._preview = audition
            return self.config_status()

    def take_preview(self) -> bytes | None:
        """Consume only the already-generated activation sample, without API calls."""
        preview, self._preview = self._preview, None
        return preview

    async def disable(self) -> dict:
        """Persist explicit opt-out, including when credentials came from env."""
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
        """Remove saved credentials; retain only a disabled tombstone for env keys."""
        async with self._lock:
            payload = {"version": 1, "enabled": False}
            self._save(payload)
            self._apply(payload)
            self._last_error = None
            self._latency_ms = None
            self._preview = None
            return self.config_status()

    async def warmup(self) -> dict:
        """Validate key/voice read-only. Never create an audition on process start."""
        if not self._enabled or not self._settings:
            return self.config_status()
        async with self._lock:
            try:
                await self._ensure_ready()
            except CloudSpeechError as exc:
                self._last_error = exc.code
            return self.config_status()

    async def _ensure_ready(self) -> _Settings:
        if self._explicitly_disabled:
            raise CloudSpeechError("disabled")
        if not self._settings or not self._enabled:
            raise CloudSpeechError("not_configured")
        if not self._verified:
            selected = await self._checked_voice(self._settings.key, self._settings.voice_id)
            self._settings = _Settings(self._settings.key, self._settings.voice_id,
                                       selected["name"], self._settings.source)
            self._verified = True
        self._last_error = None
        return self._settings

    @staticmethod
    def _encode_ogg(wav_bytes: bytes) -> bytes:
        command = [FFMPEG_PATH, "-hide_banner", "-loglevel", "error", "-nostdin",
                   "-protocol_whitelist", "pipe", "-f", "wav", "-i", "pipe:0",
                   "-vn", "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "32k",
                   "-vbr", "on", "-application", "voip", "-compression_level", "5",
                   "-t", str(MAX_AUDIO_SECONDS), "-f", "ogg", "pipe:1"]
        try:
            result = subprocess.run(command, input=wav_bytes, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=15, check=False, shell=False)
            audio = result.stdout
            if (result.returncode != 0 or not isinstance(audio, bytes)
                    or not 32 < len(audio) <= MAX_OGG_BYTES or not audio.startswith(b"OggS")
                    or b"OpusHead" not in audio[:256]):
                raise CloudSpeechError("encoding_failed")
            return audio
        except (OSError, subprocess.SubprocessError):
            raise CloudSpeechError("encoding_failed") from None

    async def _synthesize(self, text: str, *, ogg: bool) -> bytes:
        try:
            spoken = prepare_speech_text(text)
        except SpeechError:
            raise CloudSpeechError("invalid_text") from None
        if self._lock.locked():
            raise CloudSpeechError("busy")
        async with self._lock:
            try:
                settings = await self._ensure_ready()
                wav_bytes = await self._audio(settings, spoken)
                return await asyncio.to_thread(self._encode_ogg, wav_bytes) if ogg else wav_bytes
            except CloudSpeechError as exc:
                self._last_error = exc.code
                if exc.code in ("authentication_failed", "voice_unavailable"):
                    self._verified = False
                raise

    async def synthesize_wav(self, text: str) -> bytes:
        return await self._synthesize(text, ogg=False)

    async def synthesize(self, text: str) -> bytes:
        return await self._synthesize(text, ogg=True)
