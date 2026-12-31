FROM alexxit/go2rtc:latest AS go2rtc

FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "aiohttp>=3.9.0"

COPY --from=go2rtc /usr/local/bin/go2rtc /usr/local/bin/go2rtc

WORKDIR /app

COPY qubo_pkg /app/qubo_pkg
COPY qubo_bridge.py /app/qubo_bridge.py

ENV PYTHONUNBUFFERED=1 \
    QUBO_DATA_DIR=/data

VOLUME ["/data"]

EXPOSE 1984 8554 8555/tcp 8555/udp

CMD ["python3", "/app/qubo_bridge.py", "serve"]
