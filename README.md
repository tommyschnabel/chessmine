# chessmine

Pulls your games from lichess and chess.com, runs Stockfish over your moves,
and finds the mistakes you make **repeatedly**: the same bad move in the same
position, weak opening lines, and recurring tactical blind spots. Tracks any
number of accounts on both sites; results cover them all together or one at a time.

![A repeated blunder: after 1.e4 e5 2.Nf3 Nc6 3.d4, f5 was played in 78 games, losing 15.7% win chance on average, while the engine's exd4 was played in 77](docs/repeated-mistake.png)

*The same position reached in 200+ games: f5 (red) was a blunder in 78 of them,
next to the engine's exd4 (green) and every other move tried there.*

## Configuration

All configuration is environment variables; see [.env.example](.env.example).

| Variable | Purpose |
|---|---|
| `CHESS_ACCOUNTS` | `site:username`, comma separated. `site` is `lichess` or `chesscom`. Optional: accounts can be added from the web UI instead. |
| `LICHESS_TOKENS` | Optional `username:token` pairs, one lichess personal API token per account. |
| `LICHESS_TOKEN` | Optional fallback token for lichess accounts without their own. |
| `CHESS_DB_PATH` | SQLite path, default `data/chess.db`. |
| `STOCKFISH_PATH` | Stockfish binary, default `stockfish` on PATH (the image bundles Stockfish 19). |
| `ANALYSIS_DEPTH` | Search depth, default 16. Changing it re-analyzes every game. |
| `ANALYSIS_WORKERS` | Parallel engine processes, default half the CPUs. |
| `ANALYSIS_HASH_MB` | Hash per engine process, default 64. |
| `ANALYSIS_SINCE_YEARS` | Hourly scheduled analysis only covers the last N years. Default 0 = all games. |
| `AUTH_HEADER` | Optional header naming the signed-in user, e.g. `Remote-User`. See [Signing in](#signing-in). |
| `LOGIN_URL` | Optional sign-in page for the Sign in link; `{return_to}` becomes the page to come back to. |
| `ANON_ADDS_PER_HOUR` | With `AUTH_HEADER` set, accounts anonymous visitors can add per hour, all together. Default 2. |

Tokens need no scopes for game export. Create one at
<https://lichess.org/account/oauth/token>.

## Usage

```sh
uv venv && uv pip install -r requirements-dev.txt
cp .env.example .env   # edit
set -a; . ./.env; set +a

python -m chessmine ingest              # all accounts, incremental
python -m chessmine ingest --account lichess:AliceChess  # one account
python -m chessmine analyze             # Stockfish over games not yet analyzed
python -m chessmine analyze --limit 50  # newest 50 pending games only
python -m chessmine analyze --years 2   # only games from the last 2 years
python -m chessmine report              # repeats, openings, where mistakes happen
python -m chessmine report --time-class blitz --days 365 --decisive
python -m chessmine validate            # our judgments vs lichess's
python -m chessmine serve               # web UI on :8000 plus the worker
python -m chessmine worker              # the worker alone, no web UI
python -m chessmine accounts            # list accounts + game counts
python -m chessmine web                 # web UI alone on http://127.0.0.1:8000
python -m pytest
```

The first sync of a big account takes a while (lichess streams faster with
a token). Progress is
committed as it goes, so an interrupted sync resumes where it stopped.

## Analysis

Each game is analyzed once. `analyze` skips every game already analyzed
under the current settings, so it is cheap to run after every sync. A game is
only re-analyzed when the analysis logic changes:

- `EVAL_LOGIC_VERSION` in `chessmine/analysis.py`, or `ANALYSIS_DEPTH`,
  changes engine output. Bumping either re-runs the engine on every game.
- `CLASSIFY_VERSION` changes only how stored evals are judged. Bumping it
  re-judges the stored moves without running the engine.

Engine evals are cached per position, so opening positions you reach in
hundreds of games are searched once. Runs are newest-first and resumable,
and a lock file prevents two concurrent runs.

The worker (`serve` or `worker`) ingests every account hourly, then queues an
analysis job for any new games in the `ANALYSIS_SINCE_YEARS` window. An
account added from the web gets its own job (same window) as soon as its
first sync finishes, and the Analysis page can queue any window for
every account or just one. Jobs
live in the `analysis_jobs` table and run one at a time, oldest first, each
working backwards from today. Canceling a running job stops it within a
couple of seconds: games not yet started are dropped, games on the engines
are finished and saved. A job interrupted by a restart is requeued and
carries on as soon as the container is back (the hourly sync runs on its
own thread, so it never holds up the queue), and finished games are never
redone. An account added just before a restart has its first sync and
analysis picked up again at startup.

Judgments follow lichess. Win% is `50 + 50 * (2 / (1 + exp(-0.00368208 *
cp)) - 1)`, with cp clamped to ±1000, and a move is judged on the win% it
gives away: 5 points or more is an inaccuracy, 10 a mistake, 15 a blunder,
plus lichess's rules for walking into or letting slip a forced mate.
`python -m chessmine validate` compares the results with lichess's own
judgments on games it analyzed: on a sample of 200 games the rules agreed
99.3% on lichess's evals, and depth-16 Stockfish 19 agreed 88.1%.

## Results

Each analyzed move also records its phase, the piece moved, whether you
were under 10% of your clock, and whether it was *decisive*: a mistake or
blunder made while the game was still in the balance (not already lost
before it, not still clearly won after). Games are named from lichess's
[chess-openings](https://github.com/lichess-org/chess-openings) book (CC0,
vendored in `chessmine/openings/`), by position, so transpositions get the
right name.

The pages, all filterable by account, time control, color, time period,
rated, "only mistakes that mattered" and whether inaccuracies count:

- **Overview** (`/`): accuracy, mistakes per game and score, monthly trends,
  your top repeated blunders, the openings you come out of worst, and
  mistake rate by phase.
- **Repeats**: *repeated blunders* (same wrong move in the same position in
  2+ games, ranked by total win% lost, with how often you reach that
  position), *trouble spots* (same position, different wrong moves), and
  *opening choices* (cheap early repeats: lines you pick that the engine
  dislikes).
- **Position**: the board with your move (red) and the engine's (green),
  everything you've played there and how it scored, and every game.
- **Openings**: per opening family and color: games, score, accuracy,
  mistakes per game and *out of book* (your average winning chances after
  your last opening move). Each opens to its variations and the repeats and
  trouble spots inside it.
- **Patterns**: mistakes per 100 moves by phase, piece, clock, time control
  and color, plus monthly trends.
- **Game**: the game move by move, with the eval graph and your mistakes
  marked; each links to the position across your other games.

Boards and charts are SVG rendered on the server (`python-chess`'s
`chess.svg`); there is no JS build.

## Web UI

`/accounts` lists tracked accounts. From it you can:

- **Add** a lichess or chess.com username. The username is checked against
  the site (and given its proper capitalization), then its games are
  fetched straight away.
- **Delete** an account along with its games.
- **Sync** one account or all of them. One sync runs at a time; extra
  requests queue behind it.

`/analysis` shows the running job (progress, rate, time left), the queue,
and recent jobs. From it you can **queue** an analysis of the last year, the
last two years or all games, for every account or one, and **cancel** the
running job or remove queued ones. Jobs only run where the worker runs
(`serve` or `worker`), not under `web` alone.

Accounts from `CHESS_ACCOUNTS` are marked `env` and can only be changed in
the env var. If you remove one from the env var, it stays in the database
and becomes editable in the UI.

### Signing in

Signing in is optional. Without `AUTH_HEADER` there is no login and every
visitor can do everything. With it set, a request carrying that header (with
a non-empty value) is signed in as that user; any other request is
anonymous. Anonymous visitors can browse, sync and add accounts, but
additions are limited to `ANON_ADDS_PER_HOUR` across all of them. Only
signed-in users can delete accounts or use the Analysis page (queueing
and canceling jobs); anonymous visits to it are sent to sign in.

chessmine trusts the header as given, so whatever sits in front of it must
set it for authenticated requests and strip it from all others. The
**Sign in** link goes to `/login?next=<page>`. With `LOGIN_URL` set, that
sends the visitor to your sign-in page, with `{return_to}` in the URL
replaced by the page to come back to, e.g.
`https://auth.example.com/?rd={return_to}`. Without it, `/login` just
redirects back, so require authentication on that path instead.

## Docker

Every push to `main` publishes `ghcr.io/tommyschnabel/chessmine:latest`
(amd64 and arm64, Stockfish bundled). Each build is also tagged with its
short commit SHA, e.g. `sha-9aaeb86`, if you'd rather pin one. The image
runs `serve` by default: the web UI on port 8000, plus the worker that syncs
hourly and works through the analysis queue. The database lives in `/data`.

The image already sets `CHESS_DB_PATH` and `STOCKFISH_PATH`. Leave them
out of any env file you pass in, or the database ends up outside the volume.

### docker run

```sh
docker run -d --name chessmine --restart unless-stopped \
  -p 8000:8000 -v chessmine-data:/data \
  -e CHESS_ACCOUNTS=lichess:your_lichess_name,chesscom:your_chesscom_name \
  ghcr.io/tommyschnabel/chessmine:latest
```

Then open <http://localhost:8000>. Accounts can also be added from the
web UI, so `CHESS_ACCOUNTS` is optional. Any CLI command from
[Usage](#usage) runs against the same database:

```sh
docker exec chessmine python -m chessmine accounts
docker exec chessmine python -m chessmine report --days 365
```

### Docker Compose

```yaml
services:
  chessmine:
    image: ghcr.io/tommyschnabel/chessmine:latest
    container_name: chessmine
    restart: unless-stopped
    ports:
      - "8000:8000"
    volumes:
      - ./data:/data
    environment:
      CHESS_ACCOUNTS: lichess:your_lichess_name,chesscom:your_chesscom_name
      ANALYSIS_DEPTH: 16
      ANALYSIS_SINCE_YEARS: 2   # scheduled analysis skips older games
      # LICHESS_TOKENS: your_lichess_name:lip_xxxxxxxxxxxxxxxx
      # Optional sign-in, see "Signing in":
      # AUTH_HEADER: Remote-User
      # LOGIN_URL: https://auth.example.com/?rd={return_to}
```

```sh
docker compose up -d
docker compose logs -f chessmine
docker compose pull && docker compose up -d   # update to the latest image
```

To keep tokens out of the compose file, put them in a `.env` next to it
(`LICHESS_TOKENS=...`) and write `LICHESS_TOKENS: ${LICHESS_TOKENS}` under
`environment`.

### Building the image

```sh
docker build -t chessmine .
docker run -d -p 8000:8000 -v chessmine-data:/data chessmine
```

## AI disclosure

chessmine was written with Claude Code, Anthropic's AI coding assistant.
Every commit was made with it and is marked `Co-Authored-By: Claude`.
A human directed the work, chose what to build, and reviewed and tested
the results, but most of the code, tests and documentation were written by
the AI.

The app itself uses no AI. Every judgment about a move comes from
Stockfish, using the same thresholds lichess uses, and the insights
are plain SQL over those judgments.

## License

Copyright (C) 2026 Tommy Schnabel-Jones. Licensed under the
[GNU Affero General Public License v3.0 or later](LICENSE).

AGPL was chosen to stay compatible with the lichess code this project builds
on: the win-percentage and judgment formulas are ported from
[lila](https://github.com/lichess-org/lila) (AGPL-3.0), and theme tagging is
planned around
[lichess-puzzler](https://github.com/lichess-org/lichess-puzzler)'s tagger
(AGPL-3.0). It is also compatible with
[python-chess](https://github.com/niklasf/python-chess) (GPL-3.0+) and
Stockfish (GPL-3.0), which the Docker image bundles.

Bundled third-party files keep their own licenses: the opening book in
`chessmine/openings/` is from
[lichess-org/chess-openings](https://github.com/lichess-org/chess-openings)
(CC0), and `htmx` is BSD-2-Clause.
