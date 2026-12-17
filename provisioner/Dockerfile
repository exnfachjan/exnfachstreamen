# Docker CLI + compose plugin and Python's standard library - nothing else.
FROM python:3.12-alpine
RUN apk add --no-cache docker-cli docker-cli-compose
WORKDIR /app
COPY provisioner.py .
CMD ["python", "-u", "provisioner.py"]
