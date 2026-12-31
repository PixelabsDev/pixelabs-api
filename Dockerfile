FROM rust:1-slim AS tinyasr-builder

ARG TINYASR_SHA=c2e03f26442ab2e4b9e14c3919a85eede2f86d84

RUN apt-get update && \
    apt-get install -y --no-install-recommends curl ca-certificates tar && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /src
# Zero crate dependencies in dkaraush/tinyasr; models/ and web/ are not needed here.
RUN curl -fsSL "https://codeload.github.com/dkaraush/tinyasr/tar.gz/${TINYASR_SHA}" -o tinyasr.tar.gz && \
    mkdir tinyasr && \
    tar -xzf tinyasr.tar.gz -C tinyasr --strip-components=1 && \
    rm tinyasr.tar.gz

WORKDIR /src/tinyasr
RUN cargo rustc --release --features c-api --lib --crate-type cdylib

FROM python:3.11-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends ghostscript ffmpeg && \
    rm -rf /var/lib/apt/lists/*

COPY --from=tinyasr-builder /src/tinyasr/target/release/libtinyasr.so /usr/local/lib/libtinyasr.so
RUN ldconfig

WORKDIR /app

COPY app.py asr.py asr_languages.json ./

RUN pip install --no-cache-dir fastapi uvicorn python-multipart pillow pypdf pillow-heif

ENV TINYASR_LIB_PATH=/usr/local/lib/libtinyasr.so \
    TINYASR_CACHE_DIR=/tmp/pixelabs-tinyasr \
    TINYASR_IDLE_TIMEOUT_SECS=600 \
    TINYASR_MAX_AUDIO_BYTES=26214400 \
    TINYASR_MAX_AUDIO_SECS=900 \
    TINYASR_THREADS=2

EXPOSE 10000
# Memory is guarded inside the app: app.py holds a single "heavy" slot, so
# only one Ghostscript/PIL/ffmpeg/TinyASR job runs at a time. --limit-concurrency
# is now just a backstop against a flood of connections — keep it well above the
# number of concurrent jobs you expect, so a light route like /health never
# gets a 503 while heavy work is running.
CMD python -m uvicorn app:app --host 0.0.0.0 --port ${PORT:-10000} --limit-concurrency 16
