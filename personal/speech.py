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
import logging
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
LOG = logging.getLogger("personal.speech")


def _cpu_thread_count(cgroup_root: Path = Path("/sys/fs/cgroup"),
                      proc_cgroup: Path = Path("/proc/self/cgroup")) -> int:
    """Use at most two CPU workers, respecting affinity and Linux CPU quotas.

    ONNX Runtime's default creates workers for host cores; a container's CPU
    quota can be much smaller. Competing/spinning workers can then consume the
    quota before useful synthesis work gets scheduled.
    """
    limits = [2]
    try:
        limits.append(max(1, len(os.sched_getaffinity(0))))
    except (AttributeError, OSError):
        limits.append(max(1, os.cpu_count() or 1))
    v2_dirs = {cgroup_root}
    v1_dirs = {cgroup_root, cgroup_root / "cpu", cgroup_root / "cpu,cpuacct"}
    try:
        for line in proc_cgroup.read_text(encoding="utf-8").splitlines():
            _, controllers, relative = line.split(":", 2)
            parts = Path(relative.lstrip("/")).parts
            if ".." in parts:
                continue
            mounts = [cgroup_root] if not controllers else (
                [cgroup_root / "cpu", cgroup_root / "cpu,cpuacct"]
                if "cpu" in controllers.split(",") else []
            )
            for mount in mounts:
                current = mount.joinpath(*parts)
                destinations = v2_dirs if not controllers else v1_dirs
                while current != mount:
                    destinations.add(current)
                    current = current.parent
    except (OSError, ValueError, UnicodeError):
        pass
    for directory in v2_dirs:
        try:
            quota, period = (directory / "cpu.max").read_text().split()
            if quota != "max" and int(quota) > 0 and int(period) > 0:
                limits.append(max(1, int(quota) // int(period)))
        except (OSError, ValueError):
            pass
    for directory in v1_dirs:
        try:
            quota = int((directory / "cpu.cfs_quota_us").read_text())
            period = int((directory / "cpu.cfs_period_us").read_text())
            if quota > 0 and period > 0:
                limits.append(max(1, quota // period))
        except (OSError, ValueError):
            pass
    return min(limits)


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
        self._threads = _cpu_thread_count()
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
            import onnxruntime
            from piper_tts import PiperConfig, PiperVoice

            options = onnxruntime.SessionOptions()
            options.intra_op_num_threads = self._threads
            options.inter_op_num_threads = 1
            options.execution_mode = onnxruntime.ExecutionMode.ORT_SEQUENTIAL
            options.add_session_config_entry("session.intra_op.allow_spinning", "0")
            options.add_session_config_entry("session.inter_op.allow_spinning", "0")
            # PiperVoice.load does not expose session options. Construct the
            # same CPU session explicitly without changing model precision,
            # synthesis settings, phonemization or speaking speed.
            self._voice = PiperVoice(
                config=PiperConfig.from_dict(config),
                session=onnxruntime.InferenceSession(
                    str(self.model_path), sess_options=options,
                    providers=["CPUExecutionProvider"],
                ),
                download_dir=self.model_path.parent,
            )
            LOG.info("speech_model_ready backend=piper cpu_threads=%d", self._threads)
        except Exception:
            raise SpeechError("Не удалось загрузить локальную модель голоса.") from None

    def _ready(self) -> dict:
        return {
            "status": "ready",
            "backend": "piper",
            "format": "ogg",
            "voice": self.model_path.stem,
            "cpu_threads": self._threads,
        }

    def _warmup_sync(self) -> dict:
        self._load_sync()
        # Initialize phonemization and inference before accepting the first
        # conversation. Loading weights alone does not exercise either stage.
        self._synthesize_wav_sync("Я готова помочь.", time.monotonic() + SPEECH_TIMEOUT_SECONDS)
        # A fixed public phrase measures actual synthesis on the deployed CPU,
        # after phonemization has initialized. No owner text/audio is involved.
        probe = "Я готова помочь. Скажи, что нужно сделать, и я проверю результат."
        started = time.perf_counter()
        self._synthesize_wav_sync(probe, time.monotonic() + SPEECH_TIMEOUT_SECONDS)
        LOG.info("speech_probe backend=piper chars=%d elapsed_ms=%d cpu_threads=%d",
                 len(probe), round((time.perf_counter() - started) * 1000), self._threads)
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
