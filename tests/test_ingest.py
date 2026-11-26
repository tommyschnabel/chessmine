from chessmine import db, ingest
from chessmine.config import load
from chessmine.sources import chesscom, lichess

from .fakes import FakeResponse, FakeSession
from .samples import chesscom_game, lichess_game

LI_URL = lichess.EXPORT_URL.format(username="Carol")
CC_ARCHIVES = chesscom.ARCHIVES_URL.format(username="carol_cc")
CC_FEB = "https://api.chess.com/pub/player/carol_cc/games/2024/02"
CC_MAR = "https://api.chess.com/pub/player/carol_cc/games/2024/03"


def setup(env):
    cfg = load(env)
    conn = db.connect(":memory:")
    return cfg, conn


def count(conn):
    return conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]


def test_lichess_sync_saves_cursor_and_resumes_with_lookback():
    cfg, conn = setup({"CHESS_ACCOUNTS": "lichess:Carol", "LICHESS_TOKEN": "lip_x"})
    session = FakeSession(
        {LI_URL: FakeResponse(lines=[lichess_game(id="a", created_at=1000),
                                      lichess_game(id="b", created_at=2_000_000_000)])}
    )
    assert ingest.sync_all(conn, session, cfg) == {"lichess:Carol": 2}
    assert session.calls[0]["headers"]["Authorization"] == "Bearer lip_x"
    assert db.get_cursor(conn, 1) == "2000000000"

    # Second run starts LOOKBACK before the cursor; overlap isn't re-added.
    assert ingest.sync_all(conn, session, cfg) == {"lichess:Carol": 0}
    assert session.calls[1]["params"]["since"] == str(2_000_000_000 - ingest.LICHESS_LOOKBACK_MS)
    assert count(conn) == 2


def test_lichess_later_analysis_updates_evals():
    cfg, conn = setup({"CHESS_ACCOUNTS": "lichess:Carol"})
    ingest.sync_all(conn, FakeSession({LI_URL: FakeResponse(lines=[lichess_game()])}), cfg)
    ingest.sync_all(
        conn, FakeSession({LI_URL: FakeResponse(lines=[lichess_game(analysis=True)])}), cfg
    )
    assert conn.execute("SELECT has_evals FROM games").fetchone()[0] == 1
    assert count(conn) == 1


def test_chesscom_sync_refetches_cursor_month_only():
    cfg, conn = setup({"CHESS_ACCOUNTS": "chesscom:carol_cc"})
    routes = {
        CC_ARCHIVES: FakeResponse(body={"archives": [CC_MAR, CC_FEB]}),
        CC_FEB: FakeResponse(body={"games": [chesscom_game(uuid="feb")]}),
        CC_MAR: FakeResponse(body={"games": [chesscom_game(uuid="mar")]}),
    }
    session = FakeSession(routes)
    assert ingest.sync_all(conn, session, cfg) == {"chesscom:carol_cc": 2}
    assert db.get_cursor(conn, 1) == "2024/03"

    session.calls.clear()
    routes[CC_MAR] = FakeResponse(
        body={"games": [chesscom_game(uuid="mar"), chesscom_game(uuid="mar2")]}
    )
    assert ingest.sync_all(conn, session, cfg) == {"chesscom:carol_cc": 1}
    assert [c["url"] for c in session.calls] == [CC_ARCHIVES, CC_MAR]


def test_multiple_accounts_players_and_filter():
    cfg, conn = setup(
        {"CHESS_ACCOUNTS": "lichess:Carol@carol,chesscom:carol_cc@carol,lichess:rival"}
    )
    rival_url = lichess.EXPORT_URL.format(username="rival")
    routes = {
        LI_URL: FakeResponse(lines=[lichess_game()]),
        rival_url: FakeResponse(lines=[lichess_game()]),  # same game, other side
        CC_ARCHIVES: FakeResponse(body={"archives": [CC_MAR]}),
        CC_MAR: FakeResponse(body={"games": [chesscom_game()]}),
    }
    assert ingest.sync_all(conn, FakeSession(routes), cfg, player="carol") == {
        "lichess:Carol": 1,
        "chesscom:carol_cc": 1,
    }
    assert ingest.sync_all(conn, FakeSession(routes), cfg, player="rival") == {"lichess:rival": 1}
    colors = conn.execute(
        "SELECT a.username, g.color FROM games g JOIN accounts a ON a.id = g.account_id "
        "WHERE g.site_game_id = 'abcd1234' ORDER BY a.username"
    ).fetchall()
    assert [tuple(r) for r in colors] == [("rival", "black"), ("Carol", "white")]


def test_one_failing_account_does_not_stop_others():
    cfg, conn = setup({"CHESS_ACCOUNTS": "lichess:gone,lichess:Carol"})
    session = FakeSession({LI_URL: FakeResponse(lines=[lichess_game()])})  # 'gone' -> 404
    assert ingest.sync_all(conn, session, cfg) == {"lichess:Carol": 1}


def test_player_regrouping_updates_existing_account():
    cfg, conn = setup({"CHESS_ACCOUNTS": "lichess:Carol"})
    ingest.seed_accounts(conn, cfg)
    cfg2 = load({"CHESS_ACCOUNTS": "lichess:carol@me"})
    ingest.seed_accounts(conn, cfg2)
    rows = conn.execute("SELECT username, player FROM accounts").fetchall()
    assert [tuple(r) for r in rows] == [("Carol", "me")]
