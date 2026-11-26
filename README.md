# chessmine

Pulls your games from lichess and chess.com, runs Stockfish over your moves,
and finds the mistakes you make **repeatedly**: the same bad move in the same
position, weak opening lines, and recurring tactical blind spots. Tracks any
number of accounts on both sites, grouped into players.

See [PLAN.md](PLAN.md) for the design and milestones. Status: milestone 1
(ingest) done.

## Configuration

All configuration is environment variables; see [.env.example](.env.example).

| Variable | Purpose |
|---|---|
| `CHESS_ACCOUNTS` | `site:username[@player]`, comma separated. `site` is `lichess` or `chesscom`. Accounts with the same `@player` are analysed together. |
| `LICHESS_TOKENS` | Optional `username:token` pairs, one lichess personal API token per account. |
| `LICHESS_TOKEN` | Optional fallback token for lichess accounts without their own. |
| `CHESS_DB_PATH` | SQLite path, default `data/chess.db`. |

Tokens need no scopes for game export. Create one at
<https://lichess.org/account/oauth/token>.

## Usage

```sh
uv venv && uv pip install -r requirements-dev.txt
cp .env.example .env   # edit
set -a; . ./.env; set +a

python -m chessmine ingest              # all accounts, incremental
python -m chessmine ingest --player me  # one player's accounts
python -m chessmine accounts            # list accounts + game counts
python -m pytest
```

The first sync of a big account takes a while (lichess streams faster with
a token). Progress is
committed as it goes, so an interrupted sync resumes where it stopped.

## Docker

```sh
docker build -t chessmine .
docker run --rm --env-file .env -v "$PWD/data:/data" chessmine ingest
```
