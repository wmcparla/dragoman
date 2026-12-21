# The agent image (docs/deploy.md). Build context: this folder, e.g. docker build -t dragoman agent/
# Base pinned by digest (the multi-arch index of python:3.13.17-slim-trixie); packages pinned with hashes.
FROM python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STATE_DIR=/state

# Wheels only (no compiler in the image); pip itself is removed once the packages are in.
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --no-compile --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
    && pip uninstall -y -q pip \
    && rm /tmp/requirements.txt \
    && useradd -u 1000 -M -d /nonexistent -s /usr/sbin/nologin dragoman \
    && install -d -o 1000 -g 1000 -m 0700 /state

WORKDIR /app
# Every module of the agent; a module left out only shows as an ImportError at start. Compiled here, as root, so a
# read-only root filesystem costs nothing at start.
COPY --chmod=0644 *.py ./
RUN python -m compileall -q /app /usr/local/lib/python3.13/site-packages

# All state is in STATE_DIR (a volume); the root filesystem can be mounted read-only.
USER 1000:1000
# Healthy while the inform loop runs (healthcheck.py); a controller that does not answer is not a failure here.
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 CMD ["python", "healthcheck.py"]
CMD ["python", "dragoman.py"]

ARG VERSION=dev
ARG REVISION=unknown
ARG SOURCE=""
LABEL org.opencontainers.image.title="dragoman" \
      org.opencontainers.image.description="Runs a non-Ubiquiti switch from a UniFi Network controller" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.source="${SOURCE}" \
      org.opencontainers.image.base.name="docker.io/library/python:3.13.17-slim-trixie"
