FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HUB_DISABLE_TELEMETRY=1 STT_MODEL_PATH=/opt/voice-model
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
RUN python -c "from faster_whisper.utils import download_model; download_model('small', output_dir='/opt/voice-model', revision='536b0662742c02347bc0e980a01041f333bce120')"
COPY personal ./personal
COPY bot.py ./bot.py
RUN python -m compileall -q /app && mkdir -p /data
EXPOSE 8080
CMD ["python3", "bot.py"]
