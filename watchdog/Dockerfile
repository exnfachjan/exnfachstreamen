# Built with the repository root as context (see docker-compose.yml), so the
# shared obs-websocket client can be copied in.
FROM python:3.12-slim
WORKDIR /app
COPY watchdog/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared/obsws.py watchdog/watchdog.py ./
EXPOSE 8081
CMD ["python", "-u", "watchdog.py"]
