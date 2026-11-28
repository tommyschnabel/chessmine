import sqlite3

import pytest

from chessmine import db
from chessmine.config import Account

# The v1 schema as first released, for the migration test.
V1_SCHEMA = """
CREATE TABLE accounts (
    id INTEGER PRIMARY KEY,
    site TEXT NOT NULL CHECK (site IN ('lichess', 'chesscom')),
    username TEXT NOT NULL COLLATE NOCASE,
    player TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    UNIQUE (site, username)
);
CREATE TABLE sync_state (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    cursor TEXT,
    last_run INTEGER
);
CREATE TABLE games (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    site_game_id TEXT NOT NULL, url TEXT NOT NULL, played_at INTEGER NOT NULL,
    color TEXT NOT NULL, result TEXT NOT NULL, time_class TEXT NOT NULL,
    time_control TEXT, rated INTEGER NOT NULL, player_rating INTEGER, opponent TEXT,
    opponent_rating INTEGER, eco TEXT, opening TEXT, pgn TEXT NOT NULL,
    has_evals INTEGER NOT NULL DEFAULT 0,
    UNIQUE (account_id, site_game_id)
);
PRAGMA user_version = 1;
"""


@pytest.fixture
def conn():
    return db.connect(":memory:")


def test_migrates_v1_database(tmp_path):
    path = str(tmp_path / "v1.db")
    old = sqlite3.connect(path)
    old.executescript(V1_SCHEMA)
    old.execute("INSERT INTO accounts (site, username, player) VALUES ('lichess', 'a', 'a')")
    old.execute("INSERT INTO sync_state (account_id, cursor) VALUES (1, '5')")
    old.commit()
    old.close()

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    row = db.list_accounts(conn)[0]
    assert (row["username"], row["source"], row["cursor"], row["last_error"]) == (
        "a", "env", "5", None,
    )
    for table in ("positions", "game_analysis", "moves"):
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(games)")}
    assert "site_judgments" in cols
    assert "player" not in {r[1] for r in conn.execute("PRAGMA table_info(accounts)")}


def test_v10_moves_to_american_spelling(tmp_path):
    path = str(tmp_path / "v9.db")
    v9 = (db.SCHEMA.replace("site_judgments", "site_judgements")
          .replace("'canceled'", "'cancelled'"))
    old = sqlite3.connect(path)
    old.executescript(v9)
    old.execute("INSERT INTO accounts (site, username) VALUES ('lichess', 'a')")
    old.execute(
        "INSERT INTO games (account_id, site_game_id, url, played_at, color, result,"
        " time_class, rated, pgn, site_judgements)"
        " VALUES (1, 'g1', 'u', 0, 'white', 'win', 'blitz', 1, '', '{\"3\": \"blunder\"}')"
    )
    old.execute("INSERT INTO analysis_jobs (status, scope, source) VALUES ('cancelled', 'all games', 'web')")
    old.execute("INSERT INTO analysis_jobs (status, scope, source) VALUES ('done', 'all games', 'cli')")
    old.execute("PRAGMA user_version = 9")
    old.commit()
    old.close()

    conn = db.connect(path)
    assert conn.execute("SELECT site_judgments FROM games").fetchone()[0] == '{"3": "blunder"}'
    assert [r[0] for r in conn.execute("SELECT status FROM analysis_jobs ORDER BY id")] == [
        "canceled", "done",
    ]
    conn.execute("INSERT INTO analysis_jobs (status, scope, source) VALUES ('canceled', 'x', 'web')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO analysis_jobs (status, scope, source) VALUES ('cancelled', 'x', 'web')")
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'analysis_jobs_status'"
    ).fetchone()


def test_refuses_newer_database(tmp_path):
    path = str(tmp_path / "new.db")
    sqlite3.connect(path).execute("PRAGMA user_version = 99")
    with pytest.raises(RuntimeError):
        db.connect(path)


def test_env_seeding_owns_env_accounts_and_hands_off_removed(conn):
    db.seed_env_accounts(conn, [Account("lichess", "a"), Account("chesscom", "b")])
    web_id = db.add_web_account(conn, Account("lichess", "w"))
    db.seed_env_accounts(conn, [Account("lichess", "A")])
    rows = {(r["site"], r["username"]): r["source"] for r in db.list_accounts(conn)}
    assert rows == {
        ("lichess", "a"): "env",
        ("chesscom", "b"): "web",  # dropped from env, now the UI's
        ("lichess", "w"): "web",
    }
    db.seed_env_accounts(conn, [])
    assert {r["source"] for r in db.list_accounts(conn)} == {"web"}
    assert db.account_id(conn, "lichess", "W") == web_id


def test_add_web_account_rejects_duplicates_case_insensitively(conn):
    db.add_web_account(conn, Account("lichess", "AliceChess"))
    with pytest.raises(db.AccountError):
        db.add_web_account(conn, Account("lichess", "alicechess"))
    db.add_web_account(conn, Account("chesscom", "AliceChess"))  # other site is fine


def test_env_accounts_are_read_only(conn):
    db.seed_env_accounts(conn, [Account("lichess", "a")])
    id = db.account_id(conn, "lichess", "a")
    with pytest.raises(db.AccountError, match="CHESS_ACCOUNTS"):
        db.delete_web_account(conn, id)


def test_web_account_delete_cascades(conn):
    id = db.add_web_account(conn, Account("lichess", "w"))
    db.set_cursor(conn, id, "1")
    db.delete_web_account(conn, id)
    assert db.list_accounts(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM sync_state").fetchone()[0] == 0
    with pytest.raises(db.AccountError):
        db.delete_web_account(conn, id)


def test_v8_drops_games_from_set_up_positions(tmp_path):
    path = str(tmp_path / "v7.db")
    conn = db.connect(path)
    acct = db.add_web_account(conn, Account("chesscom", "a"))
    odds = '[SetUp "1"]\n[FEN "rnbqkbnr/pppppppp/8/8/8/8/PPPPP1PP/RNBQKBNR w KQkq - 0 1"]\n\n1. e4 *'
    std = '[SetUp "1"]\n[FEN "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"]\n\n1. e4 *'
    for n, pgn in enumerate((odds, std, "1. e4 *")):
        conn.execute(
            "INSERT INTO games (account_id, site_game_id, url, played_at, color, result, "
            "time_class, rated, pgn) VALUES (?, ?, '', 0, 'white', 'win', 'blitz', 1, ?)",
            (acct, str(n), pgn))
    conn.execute("ALTER TABLE games DROP COLUMN failed_key")
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()
    conn = db.connect(path)
    assert [r[0] for r in conn.execute("SELECT site_game_id FROM games ORDER BY 1")] == ["1", "2"]
    assert "failed_key" in {r[1] for r in conn.execute("PRAGMA table_info(games)")}
