# Built with the repository root as context (see docker-compose.yml), so the
# shared obs-websocket client can be copied in.
FROM python:3.12-slim
# ffmpeg: converts downloaded Twitch clips (HEVC) to H.264 for the BRB clip
# player - see clips.py.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY dashboard/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared/obsws.py dashboard/app.py dashboard/stack.py dashboard/accounts.py dashboard/clips.py \
     dashboard/overlays.py dashboard/livelog.py ./
COPY dashboard/static/ static/
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
