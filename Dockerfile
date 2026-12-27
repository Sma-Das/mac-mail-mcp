# Remote backend for apple-mail-mcp: MCP over HTTP + agent API, Postgres.
# Build context is the repo root; see deploy/docker-compose.yml.
FROM python:3.14.11-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install ".[backend]" \
 && useradd --system --uid 10001 --home /nonexistent appmail

USER appmail
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=4).status == 200 else 1)"

ENTRYPOINT ["apple-mail-mcp", "backend"]
