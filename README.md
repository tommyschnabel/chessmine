# chessmine

Pulls your games from lichess and chess.com, runs Stockfish over your moves,
and finds the mistakes you make **repeatedly**: the same bad move in the same
position, weak opening lines, and recurring tactical blind spots. Tracks any
number of accounts on both sites, grouped into players.

See [PLAN.md](PLAN.md) for the design and milestones. Status: ingest, the
accounts web page and engine analysis are done.

## Configuration

All configuration is environment variables; see [.env.example](.env.example).

| Variable | Purpose |
|---|---|
| `CHESS_ACCOUNTS` | `site:username[@player]`, comma separated. `site` is `lichess` or `chesscom`. Accounts with the same `@player` are analysed together. |
| `LICHESS_TOKENS` | Optional `username:token` pairs, one lichess personal API token per account. |
| `LICHESS_TOKEN` | Optional fallback token for lichess accounts without their own. |
| `CHESS_DB_PATH` | SQLite path, default `data/chess.db`. |
| `STOCKFISH_PATH` | Stockfish binary, default `stockfish` on PATH (the image bundles Stockfish 19). |
| `ANALYSIS_DEPTH` | Search depth, default 16. Changing it re-analyses every game. |
| `ANALYSIS_WORKERS` | Parallel engine processes, default half the CPUs. |
| `ANALYSIS_HASH_MB` | Hash per engine process, default 64. |

Tokens need no scopes for game export. Create one at
<https://lichess.org/account/oauth/token>.

## Usage

```sh
uv venv && uv pip install -r requirements-dev.txt
cp .env.example .env   # edit
set -a; . ./.env; set +a

python -m chessmine ingest              # all accounts, incremental
python -m chessmine ingest --player me  # one player's accounts
python -m chessmine analyze             # Stockfish over games not yet analysed
python -m chessmine analyze --limit 50  # newest 50 pending games only
python -m chessmine validate            # our judgements vs lichess's
python -m chessmine worker              # loop: ingest, analyze, sleep an hour
python -m chessmine accounts            # list accounts + game counts
python -m chessmine web                 # web UI on http://127.0.0.1:8000
python -m pytest
```

The first sync of a big account takes a while (lichess streams faster with
a token). Progress is
committed as it goes, so an interrupted sync resumes where it stopped.

## Analysis

Each game is analysed once. `analyze` skips every game already analysed
under the current settings, so it is cheap to run after every sync. A game is
only re-analysed when the analysis logic changes:

- `EVAL_LOGIC_VERSION` in `chessmine/analysis.py`, or `ANALYSIS_DEPTH`,
  changes engine output. Bumping either re-runs the engine on every game.
- `CLASSIFY_VERSION` changes only how stored evals are judged. Bumping it
  re-judges the stored moves without running the engine.

Engine evals are cached per position, so opening positions you reach in
hundreds of games are searched once. Runs are newest-first and resumable,
and a lock file prevents two concurrent runs. Judgements use lichess's
formulas and thresholds; see [PLAN.md](PLAN.md#analysis-milestone-2).

## Web UI

`/accounts` lists tracked accounts grouped by player. From it you can:

- **Add** a lichess or chess.com username. The username is checked against
  the site (and given its proper capitalization), then its games are
  fetched straight away.
- **Regroup** an account under a different player, or **delete** it along
  with its games.
- **Sync** one account or all of them. One sync runs at a time; extra
  requests queue behind it.

Accounts from `CHESS_ACCOUNTS` are marked `env` and can only be changed in
the env var. If you remove one from the env var, it stays in the database
and becomes editable in the UI.

## Docker

```sh
docker build -t chessmine .
docker run --rm --env-file .env -v "$PWD/data:/data" chessmine ingest
docker run --rm --env-file .env -v "$PWD/data:/data" -p 8000:8000 chessmine web --host 0.0.0.0
```
