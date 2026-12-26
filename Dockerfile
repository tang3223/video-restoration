# Service image: API + worker only. GPU work happens in the host wrapper behind the broker socket, so no GPU runtime,
# privileged mode, Docker socket or CUDA is needed here. Build with a pinned digest/tag and deploy the immutable reference.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md ./
COPY videosvc ./videosvc
RUN pip install --no-cache-dir . && useradd -u 10001 -M -s /usr/sbin/nologin video-service
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "videosvc"]
