"""SQLite storage.

Accounts come from two places. CHESS_ACCOUNTS entries are seeded on every run
with source 'env': the env var owns them, so the web UI can't delete or
regroup them. Accounts added in the web UI have source 'web'. An env account
that disappears from CHESS_ACCOUNTS is handed over to the UI ('web').

A game is stored once per tracked account that played it, so a game between
two tracked accounts appears twice, once from each side.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterable

from .config import Account
from .sources.common import Game

SCHEMA_VERSION = 11

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id         INTEGER PRIMARY KEY,
    site       TEXT NOT NULL CHECK (site IN ('lichess', 'chesscom')),
    username   TEXT NOT NULL COLLATE NOCASE,
    source     TEXT NOT NULL DEFAULT 'env' CHECK (source IN ('env', 'web')),
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    UNIQUE (site, username)
);

-- Per-account incremental fetch position. lichess: createdAt in ms of the
-- newest game seen. chess.com: newest monthly archive ingested, YYYY/MM.
-- last_run is the last successful sync; last_error the last failure, cleared
-- by the next success.
CREATE TABLE IF NOT EXISTS sync_state (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    cursor     TEXT,
    last_run   INTEGER,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS games (
    id              INTEGER PRIMARY KEY,
    account_id      INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    site_game_id    TEXT NOT NULL,
    url             TEXT NOT NULL,
    played_at       INTEGER NOT NULL,           -- unix seconds, game end
    color           TEXT NOT NULL CHECK (color IN ('white', 'black')),
    result          TEXT NOT NULL CHECK (result IN ('win', 'loss', 'draw')),
    time_class      TEXT NOT NULL,              -- bullet/blitz/rapid/classical/daily
    time_control    TEXT,                       -- "300+3", or "1/86400" for daily
    rated           INTEGER NOT NULL,
    player_rating   INTEGER,
    opponent        TEXT,
    opponent_rating INTEGER,
    eco             TEXT,
    opening         TEXT,
    pgn             TEXT NOT NULL,
    has_evals       INTEGER NOT NULL DEFAULT 0, -- PGN carries site engine evals
    site_judgments TEXT,                       -- lichess's judgments, JSON {ply: class}
    failed_key      TEXT,                       -- eval_key its analysis last failed under
    -- opening from lichess's chess-openings book; see openings.py
    book_eco        TEXT,
    book_name       TEXT,
    book_family     TEXT,                       -- name before the ':'
    book_ply        INTEGER,                    -- plies until the game left the book
    opening_version INTEGER,
    UNIQUE (account_id, site_game_id)
);

CREATE INDEX IF NOT EXISTS games_account_played ON games (account_id, played_at);

-- Engine eval cache, shared by every game that reaches a position.
-- fen_key is the FEN without move counters. eval_key identifies the analysis
-- settings (see analysis.analysis_key). cp/mate are from White's side; a
-- terminal checkmate is stored as mate 0 with cp +-1000 for the winner.
CREATE TABLE IF NOT EXISTS positions (
    fen_key  TEXT NOT NULL,
    eval_key TEXT NOT NULL,
    cp       INTEGER,
    mate     INTEGER,
    best_uci TEXT,
    pv       TEXT,
    PRIMARY KEY (fen_key, eval_key)
) WITHOUT ROWID;

-- One row per analyzed game. A game is re-analyzed only when eval_key no
-- longer matches the current settings, and reclassified (no engine run) when
-- classify_version is stale.
CREATE TABLE IF NOT EXISTS game_analysis (
    game_id          INTEGER PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
    eval_key         TEXT NOT NULL,
    classify_version INTEGER NOT NULL,
    engine           TEXT,
    analyzed_at      INTEGER NOT NULL,
    own_moves        INTEGER NOT NULL,
    accuracy         REAL,              -- mean per-move accuracy, lichess formula
    inaccuracies     INTEGER NOT NULL,
    mistakes         INTEGER NOT NULL,
    blunders         INTEGER NOT NULL,
    pgn_error        TEXT               -- set if the PGN couldn't be read to the end
);

-- The tracked side's moves. All evals are from the mover's side: cp clamped
-- to +-1000, mate_* is +1 (mover has a forced mate), -1 (mover is getting
-- mated) or 0.
CREATE TABLE IF NOT EXISTS moves (
    game_id     INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    ply         INTEGER NOT NULL,       -- half-moves played before this move
    fen_key     TEXT NOT NULL,          -- position the move was played in
    move_uci    TEXT NOT NULL,
    move_san    TEXT NOT NULL,
    best_uci    TEXT,
    best_san    TEXT,
    cp_before   INTEGER NOT NULL,
    mate_before INTEGER NOT NULL,
    cp_after    INTEGER NOT NULL,
    mate_after  INTEGER NOT NULL,
    win_before  REAL NOT NULL,
    win_after   REAL NOT NULL,
    accuracy    REAL NOT NULL,
    class       TEXT CHECK (class IN ('inaccuracy', 'mistake', 'blunder')),
    clock       REAL,                   -- seconds left after the move
    -- context for the insight queries; see features.py
    phase        TEXT,                  -- opening | middlegame | endgame
    piece        TEXT,                  -- P N B R Q K
    time_trouble INTEGER,               -- 1 if clock < 10% of base; NULL if untimed
    decisive     INTEGER,               -- mistake/blunder while the game was in the balance
    PRIMARY KEY (game_id, ply)
);

CREATE INDEX IF NOT EXISTS moves_fen ON moves (fen_key, move_uci);
CREATE INDEX IF NOT EXISTS moves_class ON moves (class) WHERE class IS NOT NULL;
CREATE INDEX IF NOT EXISTS games_book_family ON games (book_family);
CREATE INDEX IF NOT EXISTS games_played_at ON games (played_at);

-- Analysis runs, queued from the web UI, the CLI or the worker's schedule and
-- executed one at a time by the worker. Setting cancel_requested asks a
-- running job to stop; the worker finishes the games it has in hand.
CREATE TABLE IF NOT EXISTS analysis_jobs (
    id               INTEGER PRIMARY KEY,
    status           TEXT NOT NULL DEFAULT 'queued'
                     CHECK (status IN ('queued', 'running', 'done', 'canceled', 'failed')),
    scope            TEXT NOT NULL,     -- "last 2 years", "all games"
    since            INTEGER,           -- only games played at/after (unix s); NULL = all
    account_id       INTEGER,           -- NULL = every account
    source           TEXT NOT NULL,     -- web | schedule | cli
    created_at       INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    started_at       INTEGER,
    updated_at       INTEGER,
    finished_at      INTEGER,
    total            INTEGER,
    done             INTEGER NOT NULL DEFAULT 0,
    failed           INTEGER NOT NULL DEFAULT 0,
    positions        INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    error            TEXT
);

CREATE INDEX IF NOT EXISTS analysis_jobs_status ON analysis_jobs (status, id);

-- Accounts added by anonymous web visitors, for their shared hourly limit.
-- Kept apart from accounts so deleting an account doesn't hand back a slot.
CREATE TABLE IF NOT EXISTS anon_additions (
    id       INTEGER PRIMARY KEY,
    added_at INTEGER NOT NULL
);
"""

# MIGRATIONS[n] upgrades a version n-1 database to version n. A fresh
# database skips them and gets SCHEMA directly.
def _american_spelling(conn: sqlite3.Connection) -> None:
    """v10: site_judgements -> site_judgments, job status cancelled -> canceled."""
    def columns(table: str) -> set[str]:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}

    if "site_judgements" in columns("games"):
        conn.execute("ALTER TABLE games RENAME COLUMN site_judgements TO site_judgments")
    old = columns("analysis_jobs")
    if not old:
        return  # older than v5; SCHEMA creates the table whole
    # The status CHECK can only change by rebuilding the table.
    create = re.search(r"CREATE TABLE IF NOT EXISTS analysis_jobs \(.*?\n\);", SCHEMA, re.S)
    conn.execute("ALTER TABLE analysis_jobs RENAME TO analysis_jobs_v9")
    conn.execute(create.group(0))
    keep = [c for c in columns("analysis_jobs") if c in old]
    cols = ", ".join(keep)
    picked = ", ".join(
        "CASE status WHEN 'cancelled' THEN 'canceled' ELSE status END" if c == "status" else c
        for c in keep
    )
    conn.execute(f"INSERT INTO analysis_jobs ({cols}) SELECT {picked} FROM analysis_jobs_v9")
    conn.execute("DROP TABLE analysis_jobs_v9")  # takes the old index; SCHEMA recreates it


MIGRATIONS: dict[int, list[str | Callable[[sqlite3.Connection], None]]] = {
    2: [
        "ALTER TABLE accounts ADD COLUMN source TEXT NOT NULL DEFAULT 'env' "
        "CHECK (source IN ('env', 'web'))",
        "ALTER TABLE sync_state ADD COLUMN last_error TEXT",
    ],
    3: [],  # new tables only; SCHEMA creates them
    4: ["ALTER TABLE games ADD COLUMN site_judgments TEXT"],
    5: [],  # analysis_jobs; SCHEMA creates it
    6: [
        "ALTER TABLE moves ADD COLUMN phase TEXT",
        "ALTER TABLE moves ADD COLUMN piece TEXT",
        "ALTER TABLE moves ADD COLUMN time_trouble INTEGER",
        "ALTER TABLE moves ADD COLUMN decisive INTEGER",
        "ALTER TABLE games ADD COLUMN book_eco TEXT",
        "ALTER TABLE games ADD COLUMN book_name TEXT",
        "ALTER TABLE games ADD COLUMN book_family TEXT",
        "ALTER TABLE games ADD COLUMN book_ply INTEGER",
        "ALTER TABLE games ADD COLUMN opening_version INTEGER",
    ],
    7: ["ALTER TABLE analysis_jobs ADD COLUMN account_id INTEGER"],
    8: [
        "ALTER TABLE games ADD COLUMN failed_key TEXT",
        # Games from a set-up position (chess.com odds and custom games) are
        # no longer ingested; drop the ones already in. Cascades to analysis.
        """DELETE FROM games WHERE pgn LIKE '%[SetUp "1"]%'
             AND pgn NOT LIKE '%[FEN "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"]%'""",
    ],
    # Accounts are no longer grouped into players; filter by account instead.
    9: [
        "ALTER TABLE accounts DROP COLUMN player",
        "ALTER TABLE analysis_jobs DROP COLUMN player",
    ],
    10: [_american_spelling],
    11: [],  # anon_additions; SCHEMA creates it
}


class AccountError(Exception):
    """An account change the caller asked for isn't allowed."""


def connect(path: str, *, migrate_schema: bool = True) -> sqlite3.Connection:
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    # check_same_thread=False: the web app hands connections between
    # threadpool workers, never using one from two threads at once.
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    if migrate_schema:
        migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"database is schema v{version}, newer than this code (v{SCHEMA_VERSION})"
        )
    if version > 0:
        with conn:
            for target in range(version + 1, SCHEMA_VERSION + 1):
                for stmt in MIGRATIONS[target]:
                    if callable(stmt):
                        stmt(conn)
                        continue
                    table = stmt.split()[2] if stmt.startswith("ALTER TABLE") else None
                    if table and not conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (table,),
                    ).fetchone():
                        continue  # added after this database's version; SCHEMA creates it whole
                    if table and stmt.split()[3:5] == ["DROP", "COLUMN"] and stmt.split()[5] not in {
                        r[1] for r in conn.execute(f"PRAGMA table_info({table})")
                    }:
                        continue  # the table came from a SCHEMA that never had it
                    conn.execute(stmt)
    # Idempotent; on a migrated database it only adds new tables/indexes.
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def seed_env_accounts(conn: sqlite3.Connection, accounts: Iterable[Account]) -> None:
    """Make the env accounts exactly the 'env'-sourced set."""
    keep: list[int] = []
    for account in accounts:
        conn.execute(
            """
            INSERT INTO accounts (site, username, source) VALUES (?, ?, 'env')
            ON CONFLICT (site, username) DO UPDATE SET source = 'env'
            """,
            (account.site, account.username),
        )
        keep.append(account_id(conn, account.site, account.username))
    marks = ",".join("?" * len(keep))
    conn.execute(
        f"UPDATE accounts SET source = 'web' WHERE source = 'env' AND id NOT IN ({marks})",
        keep,
    )
    conn.commit()


def account_id(conn: sqlite3.Connection, site: str, username: str) -> int | None:
    row = conn.execute(
        "SELECT id FROM accounts WHERE site = ? AND username = ?", (site, username)
    ).fetchone()
    return row["id"] if row else None


def add_web_account(conn: sqlite3.Connection, account: Account) -> int:
    if account_id(conn, account.site, account.username) is not None:
        raise AccountError(f"{account.site}:{account.username} is already tracked")
    cur = conn.execute(
        "INSERT INTO accounts (site, username, source) VALUES (?, ?, 'web')",
        (account.site, account.username),
    )
    conn.commit()
    return cur.lastrowid


def reserve_anon_addition(
    conn: sqlite3.Connection, limit: int, now: int | None = None, window: int = 3600
) -> tuple[int | None, int]:
    """Take one of the anonymous visitors' `limit` additions per `window`
    seconds. Returns (slot id, 0), or (None, seconds until one frees up).
    Count and insert share one write transaction, so two concurrent
    requests can't both take the last slot."""
    now = int(time.time()) if now is None else now
    conn.execute("BEGIN IMMEDIATE")
    try:
        times = [r[0] for r in conn.execute(
            "SELECT added_at FROM anon_additions WHERE added_at > ? ORDER BY added_at",
            (now - window,),
        )]
        if len(times) >= limit:
            conn.rollback()
            wait = (times[len(times) - limit] + window - now) if limit else window
            return None, max(wait, 1)
        cur = conn.execute("INSERT INTO anon_additions (added_at) VALUES (?)", (now,))
        conn.execute("DELETE FROM anon_additions WHERE added_at <= ?", (now - window,))
        conn.commit()
        return cur.lastrowid, 0
    except BaseException:
        conn.rollback()
        raise


def release_anon_addition(conn: sqlite3.Connection, slot: int) -> None:
    """Give a slot back when the addition didn't happen."""
    with conn:
        conn.execute("DELETE FROM anon_additions WHERE id = ?", (slot,))


def _web_account(conn: sqlite3.Connection, id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (id,)).fetchone()
    if row is None:
        raise AccountError("no such account")
    if row["source"] == "env":
        raise AccountError(
            f"{row['site']}:{row['username']} is set in CHESS_ACCOUNTS; change it there"
        )
    return row


def delete_web_account(conn: sqlite3.Connection, id: int) -> None:
    """Delete a UI-managed account and all its games."""
    _web_account(conn, id)
    conn.execute("DELETE FROM accounts WHERE id = ?", (id,))
    conn.commit()


def list_accounts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT a.*, COUNT(g.id) AS games, s.cursor, s.last_run, s.last_error
        FROM accounts a
        LEFT JOIN games g ON g.account_id = a.id
        LEFT JOIN sync_state s ON s.account_id = a.id
        GROUP BY a.id
        ORDER BY a.site, a.username COLLATE NOCASE
        """
    ).fetchall()


def insert_game(conn: sqlite3.Connection, account_id: int, game: Game) -> bool:
    """Insert a game; returns True if it was new.

    A game already stored is only rewritten when the new copy has engine evals
    and the stored one doesn't (lichess analysis requested after the fact).
    """
    existing = conn.execute(
        "SELECT id, has_evals FROM games WHERE account_id = ? AND site_game_id = ?",
        (account_id, game.site_game_id),
    ).fetchone()
    if existing is not None:
        if game.has_evals and not existing["has_evals"]:
            conn.execute(
                "UPDATE games SET pgn = ?, has_evals = 1, site_judgments = ? WHERE id = ?",
                (game.pgn, game.site_judgments, existing["id"]),
            )
        return False
    # ON CONFLICT: a web-triggered sync and the worker's ingest can race.
    cur = conn.execute(
        """
        INSERT INTO games (
            account_id, site_game_id, url, played_at, color, result, time_class,
            time_control, rated, player_rating, opponent, opponent_rating, eco,
            opening, pgn, has_evals, site_judgments
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (account_id, site_game_id) DO NOTHING
        """,
        (
            account_id,
            game.site_game_id,
            game.url,
            game.played_at,
            game.color,
            game.result,
            game.time_class,
            game.time_control,
            int(game.rated),
            game.player_rating,
            game.opponent,
            game.opponent_rating,
            game.eco,
            game.opening,
            game.pgn,
            int(game.has_evals),
            game.site_judgments,
        ),
    )
    return cur.rowcount == 1


def get_cursor(conn: sqlite3.Connection, account_id: int) -> str | None:
    row = conn.execute(
        "SELECT cursor FROM sync_state WHERE account_id = ?", (account_id,)
    ).fetchone()
    return row["cursor"] if row else None


def set_cursor(conn: sqlite3.Connection, account_id: int, cursor: str) -> None:
    conn.execute(
        """
        INSERT INTO sync_state (account_id, cursor) VALUES (?, ?)
        ON CONFLICT (account_id) DO UPDATE SET cursor = excluded.cursor
        """,
        (account_id, cursor),
    )


def mark_synced(conn: sqlite3.Connection, account_id: int) -> None:
    conn.execute(
        """
        INSERT INTO sync_state (account_id, last_run)
        VALUES (?, CAST(strftime('%s', 'now') AS INTEGER))
        ON CONFLICT (account_id) DO UPDATE SET
            last_run = excluded.last_run, last_error = NULL
        """,
        (account_id,),
    )


def record_error(conn: sqlite3.Connection, account_id: int, error: str) -> None:
    conn.execute(
        """
        INSERT INTO sync_state (account_id, last_error) VALUES (?, ?)
        ON CONFLICT (account_id) DO UPDATE SET last_error = excluded.last_error
        """,
        (account_id, error),
    )
