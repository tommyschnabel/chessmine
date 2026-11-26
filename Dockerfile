FROM python:3.14.8-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY chessmine ./chessmine

ENV CHESS_DB_PATH=/data/chess.db
VOLUME /data
EXPOSE 8000

# Worker: `ingest` (the default). Web UI: `web --host 0.0.0.0 --port 8000`.
ENTRYPOINT ["python", "-m", "chessmine"]
CMD ["ingest"]
