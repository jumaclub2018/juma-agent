FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HUB_DISABLE_TELEMETRY=1 STT_MODEL_PATH=/opt/voice-model TTS_MODEL_PATH=/opt/tts/ru_RU-irina-medium.onnx OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 ca-certificates ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
RUN python -c "from faster_whisper.utils import download_model; download_model('small', output_dir='/opt/voice-model', revision='536b0662742c02347bc0e980a01041f333bce120')"
RUN python - <<'PY'
from pathlib import Path
from urllib.request import urlopen
import hashlib
root = Path('/opt/tts')
root.mkdir(parents=True, exist_ok=True)
base = 'https://huggingface.co/rhasspy/piper-voices/resolve/7e394cbe8861b97c4b4bccbae60f2ce57dcd916f/ru/ru_RU/irina/medium/'
assets = {
    'ru_RU-irina-medium.onnx': '4b728cb782e535c3042df35a7f29c08a720e72ceb3ad681d5bc786db4011fadd',
    'ru_RU-irina-medium.onnx.json': 'f525573fbc96f2f8c07cb4a1299496bd1aee3b807c81a27f408a6a282310491f',
    'MODEL_CARD': '7c600e11a097c8a4ef23d37cdc3b728133b78bbe97cd832b218e832e9b438cdd',
}
for name, expected in assets.items():
    with urlopen(base + name, timeout=90) as response:
        data = response.read()
    assert hashlib.sha256(data).hexdigest() == expected, 'TTS asset checksum mismatch'
    (root / name).write_bytes(data)
PY
COPY personal ./personal
COPY bot.py ./bot.py
COPY web ./web
COPY tests/test_live_voice.py ./tests/test_live_voice.py
RUN python -m unittest discover -s tests -p test_live_voice.py && python -m compileall -q /app && mkdir -p /data
RUN python - <<'PY'
import asyncio
import httpx
from personal.voice import decoder_selftest, VoiceTranscriber
from personal.speech import SpeechSynthesizer
decoder_selftest()
async def check():
    speech = SpeechSynthesizer()
    await speech.warmup()
    audio = await speech.synthesize('Голосовой помощник готов.')
    assert audio.startswith(b'OggS') and len(audio) > 100, 'TTS smoke check failed'
    wav = await speech.synthesize_wav('Помощник слушает.')
    assert wav[:4] == b'RIFF' and wav[8:12] == b'WAVE', 'Browser WAV synthesis failed'
    async with httpx.AsyncClient() as client:
        voice = VoiceTranscriber(client)
        await voice.warmup()
        text = await voice.transcribe(audio)
        assert 'помощник' in text.lower(), 'Audio roundtrip check failed'
    print('audio_roundtrip_ready: Russian Irina voice -> OGG -> transcription')
asyncio.run(check())
PY
EXPOSE 8080
CMD ["python3", "bot.py"]
