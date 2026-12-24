FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt

# By default, force CPU-only PyTorch wheels to avoid huge CUDA dependency downloads.
# Override at build time if you need GPU wheels, e.g.:
#   docker build --build-arg PYTORCH_WHL_INDEX=https://download.pytorch.org/whl/cu124 .
ARG PYTORCH_WHL_INDEX=https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir \
    --index-url ${PYTORCH_WHL_INDEX} \
    --extra-index-url https://pypi.org/simple \
    -r requirements.txt

# The service runs as an unprivileged user (uid 10001), not root.
RUN useradd --uid 10001 --create-home --home-dir /home/app --shell /usr/sbin/nologin app
ENV HOME=/home/app \
    HF_HOME=/home/app/.cache/huggingface

COPY ./src /app/src
# Operational scripts (e.g. the artifact-versions migration), run with
# `kubectl exec` so they use the pod's own ES/MinIO environment.
COPY ./scripts /app/scripts

USER 10001

# Bake the embedding model into the image (on by default). Without it every
# pod start downloads it from Hugging Face, so a restart depends on an outside
# service being reachable and writes ~90 MB into the container filesystem.
# Build with --build-arg PRELOAD_EMBEDDING_MODEL=false to skip.
ARG PRELOAD_EMBEDDING_MODEL=true
RUN if [ "${PRELOAD_EMBEDDING_MODEL}" = "true" ]; then \
      python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')"; \
    fi

WORKDIR /app/src
EXPOSE ${PORT:-8000}

CMD /bin/sh -c 'uvicorn main:api --host 0.0.0.0 --port ${PORT:-8000}'
