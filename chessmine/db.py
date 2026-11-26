"""SQLite storage.

Accounts are seeded from CHESS_ACCOUNTS on every run (and later from the web
UI). A game is stored once per tracked account that played it, so a game
between two tracked accounts appears twice, once from each side.
"""

from __future__ import annotations

import os
import sqlite3

from .config import Account
from .sources.common import Game

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id         INTEGER PRIMARY KEY,
    site       TEXT NOT NULL CHECK (site IN ('lichess', 'chesscom')),
    username   TEXT NOT NULL COLLATE NOCASE,
    player     TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    UNIQUE (site, username)
);

-- Per-account incremental fetch position. lichess: createdAt in ms of the
-- newest game seen. chess.com: newest monthly archive ingested, YYYY/MM.
CREATE TABLE IF NOT EXISTS sync_state (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    cursor     TEXT,
    last_run   INTEGER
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
    UNIQUE (account_id, site_game_id)
);

CREATE INDEX IF NOT EXISTS games_account_played ON games (account_id, played_at);
"""


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return conn


def upsert_account(conn: sqlite3.Connection, account: Account) -> int:
    conn.execute(
        """
        INSERT INTO accounts (site, username, player) VALUES (?, ?, ?)
        ON CONFLICT (site, username) DO UPDATE SET player = excluded.player
        """,
        (account.site, account.username, account.player),
    )
    row = conn.execute(
        "SELECT id FROM accounts WHERE site = ? AND username = ?",
        (account.site, account.username),
    ).fetchone()
    return row["id"]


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
                "UPDATE games SET pgn = ?, has_evals = 1 WHERE id = ?",
                (game.pgn, existing["id"]),
            )
        return False
    conn.execute(
        """
        INSERT INTO games (
            account_id, site_game_id, url, played_at, color, result, time_class,
            time_control, rated, player_rating, opponent, opponent_rating, eco,
            opening, pgn, has_evals
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        ),
    )
    return True


def get_cursor(conn: sqlite3.Connection, account_id: int) -> str | None:
    row = conn.execute(
        "SELECT cursor FROM sync_state WHERE account_id = ?", (account_id,)
    ).fetchone()
    return row["cursor"] if row else None


def set_cursor(conn: sqlite3.Connection, account_id: int, cursor: str) -> None:
    conn.execute(
        """
        INSERT INTO sync_state (account_id, cursor, last_run)
        VALUES (?, ?, CAST(strftime('%s', 'now') AS INTEGER))
        ON CONFLICT (account_id) DO UPDATE SET
            cursor = excluded.cursor, last_run = excluded.last_run
        """,
        (account_id, cursor),
    )
