FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HUB_DISABLE_TELEMETRY=1 STT_MODEL_PATH=/opt/voice-model TTS_MODEL_PATH=/opt/tts/ru_RU-dmitri-medium.onnx OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1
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
base = 'https://huggingface.co/rhasspy/piper-voices/resolve/0ca208afc2a2ee102b1e961e72e0a7e4907be3d0/ru/ru_RU/dmitri/medium/'
for name in ['ru_RU-dmitri-medium.onnx', 'ru_RU-dmitri-medium.onnx.json', 'MODEL_CARD']:
    with urlopen(base + name, timeout=90) as response:
        (root / name).write_bytes(response.read())
actual = hashlib.sha256((root / 'ru_RU-dmitri-medium.onnx').read_bytes()).hexdigest()
assert actual == '9ed9941bac7373f2ec1be36627e0e71a349a59ca5522d4363fd50701db05193a', 'TTS model checksum mismatch'
PY
COPY personal ./personal
COPY bot.py ./bot.py
COPY web ./web
RUN python -m compileall -q /app && mkdir -p /data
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
    print('audio_roundtrip_ready: Russian speech -> OGG -> transcription')
asyncio.run(check())
PY
EXPOSE 8080
CMD ["python3", "bot.py"]
