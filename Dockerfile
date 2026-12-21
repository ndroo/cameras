# Base image from our copy in GitHub's registry, not Docker Hub (Dec 16 2026: GitHub's runners couldn't pull from
# Docker Hub). To change versions, add the new one to listingai-v2/self-hosting/scripts/mirror-images.sh first.
FROM ghcr.io/mappedby/mirror/python:3.12-slim@sha256:83a3d520b9b3bb2e3e81f8fec33f263e4f51c64f08673e16aba0830a2d4a5a4b
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates && rm -rf /var/lib/apt/lists/*
ARG GO2RTC_VERSION=1.9.14
RUN curl -fsSL -o /usr/local/bin/go2rtc https://github.com/AlexxIT/go2rtc/releases/download/v${GO2RTC_VERSION}/go2rtc_linux_amd64 && chmod +x /usr/local/bin/go2rtc
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV DATA_DIR=/data DB_PATH=/data/cameras.db PORT=8000 PIPE_CMD="python3 -m app.pipe"
EXPOSE 8000
CMD ["sh", "bin/start.sh"]
