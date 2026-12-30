# Hans als Container – amd64 und arm64 (Raspberry Pi mit 64-Bit-OS)
FROM python:3.14-slim

# libmagic: neonize (Medientypen), tzdata: Europe/Berlin, ca-certificates: TLS zu allen Diensten
RUN apt-get update \
 && apt-get install -y --no-install-recommends libmagic1 tzdata ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

# cloudflared für den Telefon-Tunnel (passend zur Architektur)
ARG TARGETARCH
RUN curl -fsSL -o /usr/local/bin/cloudflared \
      "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${TARGETARCH:-amd64}" \
 && chmod +x /usr/local/bin/cloudflared

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# eigener Benutzer; UID wie auf dem Host, damit data/ beschreibbar bleibt
ARG UID=1000
RUN useradd --create-home --uid ${UID} hans && install -d -o hans /app
USER hans
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv PATH=/app/.venv/bin:$PATH

# erst nur die Abhängigkeiten (Cache), dann der Code; uv-Cache bleibt außerhalb des Images
COPY --chown=hans pyproject.toml uv.lock .python-version README.md ./
RUN --mount=type=cache,target=/home/hans/.cache/uv,uid=${UID} uv sync --locked --no-install-project --no-dev
COPY --chown=hans src ./src
RUN --mount=type=cache,target=/home/hans/.cache/uv,uid=${UID} uv sync --locked --no-dev

ARG GIT_SHA=?
ENV HANS_CODE_VERSION=${GIT_SHA} \
    HANS_DATA_DIR=/data HANS_BACKUP_DIR=/backups \
    TZ=Europe/Berlin PYTHONUNBUFFERED=1
CMD ["agentic-hans"]
