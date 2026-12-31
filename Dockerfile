FROM python:3.12-slim

LABEL org.opencontainers.image.title="agy-bili" \
      org.opencontainers.image.description="100% read-only, ultra-low-token Bilibili knowledge MCP server & Google Antigravity plugin" \
      org.opencontainers.image.url="https://github.com/HFZL4444/agy-bili" \
      org.opencontainers.image.source="https://github.com/HFZL4444/agy-bili" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGY_BILI_HOME=/data/agy-bili

COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin agybili \
    && mkdir -p /data/agy-bili \
    && chown -R agybili:agybili /data/agy-bili /app

USER agybili

ENTRYPOINT ["agy-bili-mcp"]
