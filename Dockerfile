FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    BMR_HOST=0.0.0.0 \
    BMR_PORT=8000 \
    BMR_DB_PATH=/app/data/birding_marsh_rank.sqlite3 \
    BMR_EXPORT_DIR=/app/data/exports \
    BMR_CONFIG_DIR=/app/configs

RUN mkdir -p /app/data/exports

COPY pyproject.toml requirements.txt README.md ./
COPY configs/ ./configs/
COPY sample_data/ ./sample_data/
COPY src/ ./src/
COPY tests/ ./tests/

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).read()"]

CMD ["python3", "-m", "birding_marsh_rank.server"]
