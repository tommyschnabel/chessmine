FROM python:3.14.8-slim AS stockfish

# Official release build, checksum-verified. The "universal" builds pick the
# fastest code path for the CPU at runtime. Bumping the version means updating
# both sha256 values (from the release's asset digests).
ARG STOCKFISH_VERSION=19
ARG STOCKFISH_SHA256_AMD64=9defc0d4e55d49c65a6d042f3e571a39fcea499ade6dbe741b53b8c65e03611f
ARG STOCKFISH_SHA256_ARM64=fe26cfd1d9db4c8af3d21e24d9ff34cacb31c1f940085a7583da11796f2bac01
ARG TARGETARCH

RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) arch=x86-64; sha="$STOCKFISH_SHA256_AMD64" ;; \
      arm64) arch=arm64;  sha="$STOCKFISH_SHA256_ARM64" ;; \
      *) echo "unsupported arch $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/sf.tgz \
      "https://github.com/official-stockfish/Stockfish/releases/download/sf_${STOCKFISH_VERSION}/stockfish-linux-${arch}-universal.tar.gz"; \
    echo "$sha  /tmp/sf.tgz" | sha256sum -c -; \
    tar xzf /tmp/sf.tgz -C /tmp; \
    install -m 755 "/tmp/stockfish/stockfish-linux-${arch}-universal" /usr/local/bin/stockfish


FROM python:3.14.8-slim

WORKDIR /app

COPY --from=stockfish /usr/local/bin/stockfish /usr/local/bin/stockfish
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY chessmine ./chessmine

ENV CHESS_DB_PATH=/data/chess.db \
    STOCKFISH_PATH=/usr/local/bin/stockfish
VOLUME /data
EXPOSE 8000

# Unprivileged; /data must be writable by uid 1000.
USER 1000:1000

# Worker: `ingest` then `analyze`. Web UI: `web --host 0.0.0.0 --port 8000`.
ENTRYPOINT ["python", "-m", "chessmine"]
CMD ["serve"]
