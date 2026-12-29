# GPU-enabled backend image.
# Keep CUDA 12.4 + PyTorch 2.5.1 (cu124) for Pascal (sm_61, e.g. GTX 1080 Ti) compatibility.
FROM nvidia/cuda:12.4.1-cudnn-devel-ubuntu22.04

ARG APP_VERSION=""
ARG INSTALL_EMBEDDED_LLM=0

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV NARRATIBLE_APP_VERSION=${APP_VERSION}
ENV HF_HOME=/data/hf-cache
# Non-root runtime user (created below). The backend resolves its config file
# and voice library via Path.home(), so HOME must point at the writable
# config volume mount (/home/narratible in the Helm chart).
ENV HOME=/home/narratible
# Runtime state (rotating logs, task snapshots, MCP tokens, engine manifest)
# resolves under NARRATIBLE_APP_DATA_DIR (see backend/app/runtime_state.py).
# /app is root-owned and the hardened deployments run with a read-only root
# filesystem, so keep runtime state in the writable home/config volume.
ENV NARRATIBLE_APP_DATA_DIR=/home/narratible/.narratible

WORKDIR /app

# System audio/ML deps (ffmpeg for f5-tts, libsndfile for soundfile)
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3.11 \
        python3.11-venv \
        python3.11-dev \
        python3-pip \
        libsndfile1 \
        libgomp1 \
        ffmpeg \
        curl \
        git \
    && rm -rf /var/lib/apt/lists/*

RUN ln -s /usr/bin/python3.11 /usr/bin/python

# Install PyTorch 2.5.1 for CUDA 12.4
COPY constraints.txt .
RUN python -m pip install --no-cache-dir "pip==26.2.1" && \
    python -m pip install --no-cache-dir -c constraints.txt "torch==2.5.1" "torchvision==0.20.1" "torchaudio==2.5.1" --index-url https://download.pytorch.org/whl/cu124

# Core app dependencies
COPY requirements.txt requirements-gpu.txt requirements-chatterbox.txt requirements-qwen3-tts.txt requirements-embedded-llm.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt && \
    if [ "${INSTALL_EMBEDDED_LLM}" = "1" ]; then \
        python -m pip install --no-cache-dir -r requirements-embedded-llm.txt; \
    fi

# Local voice engines. Chatterbox may replace PyTorch while resolving its
# dependencies (and pulls gradio==6.8.0 / pillow<13 / orjson), so restore the
# patched security pins, remove orphaned orjson, and restore the CUDA 12.4
# wheels selected for this image.
RUN python -m pip install --no-cache-dir -r requirements-gpu.txt && \
    python -m pip install --no-cache-dir -r requirements-chatterbox.txt && \
    python -m pip install --no-cache-dir -r requirements-qwen3-tts.txt && \
    python -m pip install --no-cache-dir --no-deps -c constraints.txt "qwen-tts==0.1.1" && \
    python -m pip install --no-cache-dir --upgrade -c constraints.txt \
        "brotli==1.2.1" "certifi==2026.11.20" "pillow==13.0.0" && \
    python -m pip uninstall -y torchcodec orjson && \
    python -m pip install --no-cache-dir --force-reinstall --no-deps -c constraints.txt \
        "triton==3.1.0" && \
    python -m pip install --no-cache-dir --force-reinstall --no-deps -c constraints.txt \
        "torch==2.5.1" "torchvision==0.20.1" "torchaudio==2.5.1" \
        --index-url https://download.pytorch.org/whl/cu124

COPY . .
# Create the unprivileged runtime user (UID/GID 10001, matching the Helm
# podSecurityContext) and grant it ownership of the writable data paths.
# Pre-create the runtime-state directory so a fresh named volume
# (docker-compose `config_data` at /home/narratible) is initialized with a
# 10001-owned NARRATIBLE_APP_DATA_DIR instead of a root-owned one.
RUN groupadd --gid 10001 narratible && \
    useradd --uid 10001 --gid 10001 --create-home --home-dir /home/narratible \
        --shell /usr/sbin/nologin narratible && \
    mkdir -p projects /data/hf-cache /home/narratible/.narratible && \
    chown -R 10001:10001 /app/projects /data/hf-cache /home/narratible

EXPOSE 8000
USER 10001:10001
# Docker HEALTHCHECK for standalone `docker run` / docker-compose (Kubernetes
# ignores it; the chart's startup/readiness/liveness probes on /api/health
# remain authoritative there). 127.0.0.1 avoids an IPv6 loopback mismatch;
# --start-period=120s matches the Helm startupProbe budget (5s x 24).
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1
CMD ["/bin/sh", "-c", "if [ \"${UVICORN_ACCESS_LOG:-0}\" = \"1\" ]; then exec python -m uvicorn app.main:app --host 0.0.0.0 --port 8000; else exec python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-access-log; fi"]
