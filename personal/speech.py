"""Offline Russian speech replies using a build-installed Piper model.

Runtime makes no network requests. Piper writes PCM/WAV in memory; a fixed
ffmpeg invocation encodes it as OGG/Opus for Telegram sendVoice. Text is never
passed as a command, a filename, an executable argument, or a URL.

Piper 1.9.0 API: https://github.com/OHF-Voice/piper1-gpl/blob/main/docs/API_PYTHON.md
Default voice model card:
https://huggingface.co/rhasspy/piper-voices/blob/7e394cbe8861b97c4b4bccbae60f2ce57dcd916f/ru/ru_RU/irina/medium/MODEL_CARD
"""

from __future__ import annotations

import asyncio
import html
import io
import json
import os
import re
import subprocess
import time
import unicodedata
import wave
from pathlib import Path
from typing import Callable, TypeVar


DEFAULT_MODEL_PATH = "/opt/tts/ru_RU-irina-medium.onnx"
FFMPEG_PATH = "/usr/bin/ffmpeg"
MAX_SPEECH_CHARS = 800
SPEECH_TIMEOUT_SECONDS = 60.0
FFMPEG_TIMEOUT_SECONDS = 15.0
MAX_AUDIO_SECONDS = 120
MAX_WAV_BYTES = 12 * 1024 * 1024
MAX_OGG_BYTES = 2 * 1024 * 1024
T = TypeVar("T")


class SpeechError(Exception):
    """Safe user-facing error; does not include text, paths or subprocess output."""


def prepare_speech_text(text: str) -> str:
    """Turn a short assistant reply into speakable plain text, without URLs."""
    if not isinstance(text, str) or not text.strip():
        raise SpeechError("Нет текста для голосового ответа.")
    if len(text) > MAX_SPEECH_CHARS:
        raise SpeechError("Для голосового ответа нужен короткий текст до 800 символов.")
    value = unicodedata.normalize("NFKC", html.unescape(text))
    value = re.sub(r"```[\s\S]*?```", " Код оставил в тексте. ", value)
    value = re.sub(r"!\[([^\]\n]*)\]\([^\n)]*\)", r" \1 ", value)
    value = re.sub(r"\[([^\]\n]+)\]\([^\n)]*\)", r"\1", value)
    value = re.sub(r"<[^>\n]+>", " ", value)
    value = re.sub(r"(?:https?://|tg://|www\.)[^\s<>]+", " ссылка в сообщении ", value, flags=re.I)
    value = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", " адрес в сообщении ", value)
    value = re.sub(r"(?m)^\s*(?:[-*+>]|\d+[.)])\s+", "", value)
    value = re.sub(r"(?m)^\s*#{1,6}\s*", "", value)
    value = re.sub(r"[*_~`]+", "", value)
    value = value.replace("₽", " рублей").replace("%", " процентов")
    # Suppress controls, emoji and format characters; keep ordinary punctuation.
    value = "".join(
        char if (char in "\n\t" or unicodedata.category(char)[0] not in "CS") else " "
        for char in value
    )
    value = re.sub(r"\s+", " ", value).strip()
    if not value or not any(char.isalnum() for char in value):
        raise SpeechError("В ответе нет текста для озвучивания.")
    # Normalization can expand entities/currency; keep the actual model input bounded.
    if len(value) > MAX_SPEECH_CHARS:
        value = value[:MAX_SPEECH_CHARS].rsplit(" ", 1)[0].rstrip(" ,;:") + "."
        value = value[:MAX_SPEECH_CHARS]
    return value


class _BoundedBuffer(io.BytesIO):
    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > MAX_WAV_BYTES:
            raise SpeechError("Голосовой ответ получился слишком длинным.")
        return super().write(data)


class SpeechSynthesizer:
    def __init__(self, model_path: str = DEFAULT_MODEL_PATH) -> None:
        self.model_path = Path(model_path)
        self._voice = None
        self._warmed = False
        self._lock = asyncio.Lock()
        self._inflight: asyncio.Task | None = None

    def _load_sync(self) -> None:
        if self._voice is not None:
            return
        if not self.model_path.is_absolute() or self.model_path.suffix != ".onnx":
            raise SpeechError("Не настроена локальная модель голоса.")
        config_path = Path(str(self.model_path) + ".json")
        if not self.model_path.is_file() or not config_path.is_file():
            raise SpeechError("Локальная модель голоса пока недоступна.")
        if not Path(FFMPEG_PATH).is_file() or not os.access(FFMPEG_PATH, os.X_OK):
            raise SpeechError("Кодировщик голосовых сообщений пока недоступен.")
        try:
            with config_path.open("r", encoding="utf-8") as source:
                config = json.load(source)
        except (OSError, ValueError, UnicodeError):
            raise SpeechError("Не удалось прочитать настройки локального голоса.") from None
        if (
            not isinstance(config, dict)
            or config.get("phoneme_type") != "espeak"
            or not isinstance(config.get("espeak"), dict)
            or config["espeak"].get("voice") != "ru"
        ):
            # Other phonemizers may obtain auxiliary models online. Only this local
            # Russian eSpeak voice is supported by this application.
            raise SpeechError("Нужна локальная русская модель голоса Piper.")
        try:
            from piper_tts import PiperVoice

            self._voice = PiperVoice.load(str(self.model_path), use_cuda=False)
        except Exception:
            raise SpeechError("Не удалось загрузить локальную модель голоса.") from None

    def _ready(self) -> dict:
        return {
            "status": "ready",
            "backend": "piper",
            "format": "ogg",
            "voice": self.model_path.stem,
        }

    def _warmup_sync(self) -> dict:
        self._load_sync()
        # Initialize phonemization and inference before accepting the first
        # conversation. Loading weights alone does not exercise either stage.
        self._synthesize_wav_sync("Я готова помочь.", time.monotonic() + SPEECH_TIMEOUT_SECONDS)
        self._warmed = True
        return self._ready()

    async def _worker(self, operation: Callable[[], T]) -> T:
        # The task is shielded by _run. A caller timeout does not release this lock
        # while the native inference thread is still running.
        async with self._lock:
            try:
                return await asyncio.to_thread(operation)
            except SpeechError:
                raise
            except Exception:
                raise SpeechError("Голосовой ответ сейчас недоступен.") from None

    def _finished(self, task: asyncio.Task) -> None:
        if self._inflight is task:
            self._inflight = None
        if not task.cancelled():
            # The caller may have already timed out. Consume late exceptions so
            # neither sensitive internals nor background-task warnings are logged.
            task.exception()

    async def _run(self, operation: Callable[[], T]) -> T:
        if self._inflight is not None and not self._inflight.done():
            raise SpeechError("Голосовой помощник ещё готовит предыдущий ответ.")
        task = asyncio.create_task(self._worker(operation))
        self._inflight = task
        task.add_done_callback(self._finished)
        try:
            return await asyncio.wait_for(asyncio.shield(task), SPEECH_TIMEOUT_SECONDS)
        except TimeoutError:
            raise SpeechError("Не успел подготовить голосовой ответ; ответ есть в тексте.") from None

    async def warmup(self) -> dict:
        if self._warmed:
            return self._ready()
        return await self._run(self._warmup_sync)

    def _synthesize_wav_sync(self, text: str, deadline: float) -> bytes:
        self._load_sync()
        if time.monotonic() >= deadline:
            raise SpeechError("Не успел подготовить голосовой ответ.")
        buffer = _BoundedBuffer()
        try:
            with wave.open(buffer, "wb") as output:
                self._voice.synthesize_wav(text, output)
            wav_bytes = buffer.getvalue()
            with wave.open(io.BytesIO(wav_bytes), "rb") as check:
                if (
                    check.getnchannels() != 1
                    or check.getsampwidth() != 2
                    or not 8000 <= check.getframerate() <= 48000
                    or not 0 < check.getnframes() / check.getframerate() <= MAX_AUDIO_SECONDS
                ):
                    raise SpeechError("Голосовая модель вернула некорректное аудио.")
        except SpeechError:
            raise
        except Exception:
            raise SpeechError("Не удалось озвучить ответ.") from None
        finally:
            buffer.close()
        if time.monotonic() >= deadline:
            raise SpeechError("Не успел подготовить голосовой ответ.")
        return wav_bytes

    def _synthesize_sync(self, text: str, deadline: float) -> bytes:
        wav_bytes = self._synthesize_wav_sync(text, deadline)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SpeechError("Не успел подготовить голосовой ответ.")
        # Every argument is fixed. User/model text exists only in PCM audio bytes.
        command = [
            FFMPEG_PATH,
            "-hide_banner", "-loglevel", "error", "-nostdin",
            "-protocol_whitelist", "pipe", "-f", "wav", "-i", "pipe:0",
            "-vn", "-ac", "1", "-ar", "48000", "-c:a", "libopus",
            "-b:a", "32k", "-vbr", "on", "-application", "voip",
            "-compression_level", "5", "-t", str(MAX_AUDIO_SECONDS),
            "-f", "ogg", "pipe:1",
        ]
        try:
            result = subprocess.run(
                command,
                input=wav_bytes,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=min(FFMPEG_TIMEOUT_SECONDS, remaining),
                check=False,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise SpeechError("Не удалось подготовить голосовое сообщение.") from None
        audio = result.stdout
        if (
            result.returncode != 0
            or not isinstance(audio, bytes)
            or not 32 < len(audio) <= MAX_OGG_BYTES
            or not audio.startswith(b"OggS")
            or b"OpusHead" not in audio[:256]
        ):
            raise SpeechError("Не удалось подготовить голосовое сообщение.")
        return audio

    async def synthesize(self, text: str) -> bytes:
        spoken = prepare_speech_text(text)
        deadline = time.monotonic() + SPEECH_TIMEOUT_SECONDS
        return await self._run(lambda: self._synthesize_sync(spoken, deadline))

    async def synthesize_wav(self, text: str) -> bytes:
        """Return validated mono PCM WAV for browser AudioContext playback.

        This shares the same inference slot and deadline as Telegram speech. No
        subprocess, temporary file, or browser-specific compressed codec is used.
        """
        spoken = prepare_speech_text(text)
        deadline = time.monotonic() + SPEECH_TIMEOUT_SECONDS
        return await self._run(lambda: self._synthesize_wav_sync(spoken, deadline))
