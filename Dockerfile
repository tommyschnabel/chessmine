FROM python:3.14.8-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY chessmine ./chessmine

ENV CHESS_DB_PATH=/data/chess.db
VOLUME /data

ENTRYPOINT ["python", "-m", "chessmine"]
CMD ["ingest"]
