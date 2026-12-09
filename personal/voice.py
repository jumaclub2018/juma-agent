"""Bounded voice transcription for the personal Telegram assistant.

The local model is baked into the image; this module never downloads model
weights at runtime and never calls the former Mac/Instagram agent.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import re
import threading
import time
import wave
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx


MAX_AUDIO_BYTES = 20 * 1024 * 1024
MAX_AUDIO_SECONDS = 180
MAX_TRANSCRIPT_CHARS = 6000
LOG = logging.getLogger("personal.voice")


def _log_failure(stage: str, exc: BaseException) -> None:
    """Log code locations only: never exception messages, audio, text or locals."""
    frames = []
    tb = exc.__traceback__
    while tb is not None and len(frames) < 12:
        code = tb.tb_frame.f_code
        filename = re.sub(r"[^A-Za-z0-9_.-]", "_", Path(code.co_filename).name)[:80]
        function = re.sub(r"[^A-Za-z0-9_]", "_", code.co_name)[:80]
        frames.append(f"{filename}:{tb.tb_lineno}:{function}")
        tb = tb.tb_next
    error_type = re.sub(r"[^A-Za-z0-9_]", "_", type(exc).__name__)[:80]
    LOG.error("voice_failure stage=%s exception=%s frames=%s", stage, error_type, json.dumps(frames))


def decoder_selftest() -> dict:
    """Exercise the real installed decoder on synthetic 100 ms PCM silence.

    Loading Whisper weights alone does not test PyAV compatibility. In particular,
    faster-whisper 1.2.1 passes metadata_errors to av.open; PyAV 19 removed that
    parameter. This small, non-user fixture must decode before voice is ready.
    """
    try:
        import av
        import numpy as np
        from faster_whisper.audio import decode_audio

        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(16000)
            writer.writeframes(b"\x00\x00" * 1600)
        buffer.seek(0)
        decoded = decode_audio(buffer, sampling_rate=16000)
        if decoded.ndim != 1 or len(decoded) != 1600 or decoded.dtype != np.float32 or not np.isfinite(decoded).all():
            raise RuntimeError("Unexpected synthetic decoder result")
        return {"status": "ready", "decoded_samples": len(decoded), "sample_rate": 16000,
                "av_version": re.sub(r"[^A-Za-z0-9_.+-]", "_", str(av.__version__))[:40]}
    except Exception as exc:
        _log_failure("decoder_selftest", exc)
        raise VoiceError("Голосовой модуль не прошёл проверку декодирования. Пока можно написать текстом.") from None


class VoiceError(RuntimeError):
    """An error safe to display to the owner, with no upstream response body."""


class VoiceTranscriber:
    def __init__(
        self,
        client: httpx.AsyncClient,
        model_path: str = "/opt/voice-model",
        openai_key: str = "",
        openai_model: str = "gpt-transcribe",
    ) -> None:
        self.client = client
        self.model_path = Path(model_path)
        self.openai_key = openai_key.strip()
        self.openai_model = openai_model.strip() or "gpt-transcribe"
        self._model: Any = None
        self._decoder_checked = False
        self._lock = threading.RLock()
        self._semaphore = asyncio.Semaphore(1)

    @property
    def backend(self) -> str:
        return "openai" if self.openai_key else "local"

    async def warmup(self) -> dict:
        """Validate configuration and load the CPU model before accepting voice.

        Cloud mode probes only model availability; no paid audio request is made.
        The exception intentionally does not include credentials, URL parameters,
        local paths, or provider error response bodies.
        """
        if self.openai_key:
            try:
                response = await self.client.get(
                    "https://api.openai.com/v1/models/" + quote(self.openai_model, safe=""),
                    headers={"Authorization": "Bearer " + self.openai_key},
                    timeout=20.0,
                    follow_redirects=False,
                )
            except httpx.HTTPError:
                raise VoiceError("Сервис распознавания временно недоступен.") from None
            self._check_cloud_status(response.status_code)
            return {"status": "ready", "backend": "openai", "model": self.openai_model}
        async with self._semaphore:
            await asyncio.to_thread(self._warmup_local)
        return {"status": "ready", "backend": "local", "device": "cpu", "precision": "int8", "decoder": "ready"}

    def _warmup_local(self) -> None:
        with self._lock:
            if not self._decoder_checked:
                result = decoder_selftest()
                self._decoder_checked = True
                LOG.info("voice_decoder_ready av_version=%s decoded_samples=%s sample_rate=%s",
                         result["av_version"], result["decoded_samples"], result["sample_rate"])
            self._load_local()

    def _load_local(self) -> Any:
        # A thread lock also covers cancellation of asyncio.to_thread: cancellation
        # must not allow a second inference to race the still-running first one.
        with self._lock:
            if self._model is not None:
                return self._model
            required = ("model.bin", "config.json", "tokenizer.json")
            if not self.model_path.is_dir() or any(
                not (self.model_path / name).is_file() for name in required
            ):
                raise VoiceError("Голосовой модуль ещё не готов. Пока можно написать текстом.")
            try:
                from faster_whisper import WhisperModel

                self._model = WhisperModel(
                    str(self.model_path),
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=2,
                    num_workers=1,
                    local_files_only=True,
                )
            except Exception as exc:
                _log_failure("model_load", exc)
                raise VoiceError("Не удалось запустить голосовой модуль. Пока можно написать текстом.") from None
            return self._model

    async def transcribe(self, audio: bytes, filename: str = "voice.ogg") -> str:
        if not isinstance(audio, bytes) or not audio:
            raise VoiceError("Голосовое сообщение пустое. Запиши его ещё раз.")
        if len(audio) > MAX_AUDIO_BYTES:
            raise VoiceError("Голосовое слишком большое. Пришли запись короче трёх минут.")
        started = time.perf_counter()
        ok = False
        try:
            async with self._semaphore:
                if self.openai_key:
                    result = await self._cloud_transcribe(audio, filename)
                else:
                    result = await asyncio.to_thread(self._local_transcribe, audio)
                ok = True
                return result
        finally:
            LOG.info("voice_timing backend=%s elapsed_ms=%d ok=%s", self.backend,
                     round((time.perf_counter() - started) * 1000), ok)

    async def _cloud_transcribe(self, audio: bytes, filename: str) -> str:
        # Do not let a caller provide a path or multipart header syntax.
        suffix = Path(filename).suffix.lower()
        mime_types = {
            ".ogg": "audio/ogg", ".oga": "audio/ogg", ".wav": "audio/wav",
            ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".mp4": "audio/mp4",
            ".webm": "audio/webm", ".flac": "audio/flac",
        }
        if suffix not in mime_types:
            suffix = ".ogg"
        try:
            response = await self.client.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers={"Authorization": "Bearer " + self.openai_key},
                data={"model": self.openai_model, "languages[]": "ru", "response_format": "json"},
                files={"file": ("voice" + suffix, audio, mime_types[suffix])},
                timeout=httpx.Timeout(90.0, connect=15.0),
                follow_redirects=False,
            )
        except httpx.TimeoutException:
            raise VoiceError("Распознавание заняло слишком много времени. Повтори голосовое или напиши текстом.") from None
        except httpx.HTTPError:
            raise VoiceError("Сервис распознавания временно недоступен. Можно написать текстом.") from None
        self._check_cloud_status(response.status_code)
        try:
            data = response.json()
        except ValueError:
            raise VoiceError("Не удалось прочитать результат распознавания. Повтори голосовое.") from None
        if not isinstance(data, dict):
            raise VoiceError("Не удалось прочитать результат распознавания. Повтори голосовое.")
        return self._clean_text(data.get("text"))

    @staticmethod
    def _check_cloud_status(status: int) -> None:
        if status in (401, 403):
            raise VoiceError("Доступ к облачному распознаванию не подтверждён. Нужно проверить подключение.")
        if status == 429:
            raise VoiceError("Достигнут лимит облачного распознавания. Пока можно написать текстом.")
        if not 200 <= status < 300:
            raise VoiceError("Не удалось распознать голосовое. Повтори запись или напиши текстом.")

    def _local_transcribe(self, audio: bytes) -> str:
        with self._lock:
            model = self._load_local()
            stage = "transcribe"
            try:
                segments, info = model.transcribe(
                    io.BytesIO(audio),
                    language="ru",
                    task="transcribe",
                    beam_size=3,
                    best_of=1,
                    temperature=0.0,
                    condition_on_previous_text=False,
                    vad_filter=True,
                    vad_parameters={"min_silence_duration_ms": 450},
                    no_speech_threshold=0.6,
                    log_prob_threshold=-1.0,
                    compression_ratio_threshold=2.4,
                )
                stage = "inspect_audio"
                duration = float(getattr(info, "duration", 0))
                speech_duration = float(getattr(info, "duration_after_vad", duration))
                if not math.isfinite(duration) or duration > MAX_AUDIO_SECONDS:
                    raise VoiceError("Пришли голосовое короче трёх минут, чтобы я обработал его целиком.")
                if speech_duration < 0.1:
                    raise VoiceError("Не расслышал речь. Запиши голосовое ещё раз.")
                parts = []
                stage = "iterate_segments"
                for segment in segments:
                    text = str(getattr(segment, "text", "")).strip()
                    if not text:
                        continue
                    no_speech = float(getattr(segment, "no_speech_prob", 0))
                    confidence = float(getattr(segment, "avg_logprob", 0))
                    compression = float(getattr(segment, "compression_ratio", 0))
                    # Reject the entire recording rather than silently dropping a
                    # doubtful clause and executing a partial/misheard command.
                    if (
                        not all(math.isfinite(x) for x in (no_speech, confidence, compression))
                        or confidence < -1.2
                        or (no_speech > 0.65 and confidence < -0.5)
                        or compression > 2.5
                    ):
                        raise VoiceError("Не уверен, что правильно расслышал поручение. Повтори его или напиши текстом.")
                    parts.append(text)
                    if sum(map(len, parts)) > MAX_TRANSCRIPT_CHARS:
                        raise VoiceError("Поручение слишком длинное. Раздели его на несколько сообщений.")
                return self._clean_text(" ".join(parts))
            except VoiceError:
                raise
            except Exception as exc:
                _log_failure(stage, exc)
                raise VoiceError("Не удалось распознать голосовое. Повтори запись или напиши текстом.") from None

    @staticmethod
    def _clean_text(value: Any) -> str:
        if not isinstance(value, str):
            raise VoiceError("Не расслышал речь. Запиши голосовое ещё раз.")
        text = re.sub(r"\s+", " ", value.replace("\x00", "")).strip()
        if not text or not any(c.isalnum() for c in text):
            raise VoiceError("Не расслышал речь. Запиши голосовое ещё раз.")
        if len(text) > MAX_TRANSCRIPT_CHARS:
            raise VoiceError("Поручение слишком длинное. Раздели его на несколько сообщений.")
        # Common empty-audio subtitle artefacts are never actionable commands.
        normalized = re.sub(r"[^\w\s]", "", text.casefold()).strip()
        if normalized in {"субтитры", "продолжение следует", "субтитры сделал dimatorzok"}:
            raise VoiceError("Не расслышал поручение. Запиши голосовое ещё раз.")
        return text
