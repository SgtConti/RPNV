# Pinned to an exact (multi-arch) image; Dependabot proposes updates (.github/dependabot.yml).
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    RNV_DATA_DIR=/data \
    RNV_PORT=8000 \
    TZ=Europe/Copenhagen

WORKDIR /app

# requirements.txt is a lock file: every package pinned with its hashes (see requirements.in)
COPY requirements.txt .
RUN pip install --no-deps --require-hashes -r requirements.txt

COPY rnv ./rnv
# shown on the website (/license)
COPY LICENSE .

RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin rnv \
    && mkdir -p /data \
    && chown rnv:rnv /data

USER rnv
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-m", "rnv", "healthcheck"]

CMD ["python", "-m", "rnv", "serve"]
