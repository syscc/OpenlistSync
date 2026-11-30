FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY app.py sync_stats.py .
RUN mkdir -p /data && chown 65532:65532 /data
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENV STATS_DB_PATH=/data/sync-stats.sqlite3
USER 65532:65532
EXPOSE 8030
CMD ["python", "app.py"]
