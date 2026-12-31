# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2 \
    TZ=Asia/Shanghai

RUN apt-get update && \
    apt-get install -y --no-install-recommends nginx curl tzdata && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first for layer caching
RUN pip install --no-cache-dir \
    setuptools wheel flask fastapi uvicorn starlette httpx pydantic \
    pyjwt cryptography openpyxl pandas requests python-dotenv pillow mcp

COPY config ./config
COPY packages ./packages
COPY services ./services
COPY apps ./apps
COPY maps ./maps
COPY scripts ./scripts
COPY deploy/cloudflare/nginx.conf /etc/nginx/nginx.conf
COPY deploy/cloudflare/entrypoint.sh /app/entrypoint.sh

RUN chmod +x /app/entrypoint.sh && \
    pip install --no-cache-dir --no-build-isolation --no-deps \
      -e packages/lanxin-brand \
      -e packages/lanxin-auth \
      -e services/mcp && \
    python scripts/seed_oem_demo.py --seed 2026 && \
    rm -rf /tmp/* /root/.cache

EXPOSE 8080

CMD ["/app/entrypoint.sh"]
