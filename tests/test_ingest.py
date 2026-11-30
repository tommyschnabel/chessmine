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
    assert ingest.sync_all(conn, session, cfg).added == {"lichess:Carol": 2}
    assert session.calls[0]["headers"]["Authorization"] == "Bearer lip_x"
    assert db.get_cursor(conn, 1) == "2000000000"

    # Second run starts LOOKBACK before the cursor; overlap isn't re-added.
    assert ingest.sync_all(conn, session, cfg).added == {"lichess:Carol": 0}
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
    assert ingest.sync_all(conn, session, cfg).added == {"chesscom:carol_cc": 2}
    assert db.get_cursor(conn, 1) == "2024/03"

    session.calls.clear()
    routes[CC_MAR] = FakeResponse(
        body={"games": [chesscom_game(uuid="mar"), chesscom_game(uuid="mar2")]}
    )
    assert ingest.sync_all(conn, session, cfg).added == {"chesscom:carol_cc": 1}
    assert [c["url"] for c in session.calls] == [CC_ARCHIVES, CC_MAR]


def test_multiple_accounts_and_filter():
    cfg, conn = setup({"CHESS_ACCOUNTS": "lichess:Carol,chesscom:carol_cc,lichess:rival"})
    ingest.seed_accounts(conn, cfg)
    mine = [db.account_id(conn, "lichess", "Carol"), db.account_id(conn, "chesscom", "carol_cc")]
    rival = [db.account_id(conn, "lichess", "rival")]
    rival_url = lichess.EXPORT_URL.format(username="rival")
    routes = {
        LI_URL: FakeResponse(lines=[lichess_game()]),
        rival_url: FakeResponse(lines=[lichess_game()]),  # same game, other side
        CC_ARCHIVES: FakeResponse(body={"archives": [CC_MAR]}),
        CC_MAR: FakeResponse(body={"games": [chesscom_game()]}),
    }
    assert ingest.sync_all(conn, FakeSession(routes), cfg, account_ids=mine).added == {
        "lichess:Carol": 1,
        "chesscom:carol_cc": 1,
    }
    assert ingest.sync_all(conn, FakeSession(routes), cfg, account_ids=rival).added == {"lichess:rival": 1}
    colors = conn.execute(
        "SELECT a.username, g.color FROM games g JOIN accounts a ON a.id = g.account_id "
        "WHERE g.site_game_id = 'abcd1234' ORDER BY a.username"
    ).fetchall()
    assert [tuple(r) for r in colors] == [("Carol", "white"), ("rival", "black")]


def test_one_failing_account_does_not_stop_others_and_error_is_kept():
    cfg, conn = setup({"CHESS_ACCOUNTS": "lichess:gone,lichess:Carol"})
    session = FakeSession({LI_URL: FakeResponse(lines=[lichess_game()])})  # 'gone' -> 404
    report = ingest.sync_all(conn, session, cfg)
    assert report.added == {"lichess:Carol": 1}
    assert list(report.errors) == ["lichess:gone"]
    status = {r["username"]: (r["last_run"], r["last_error"]) for r in db.list_accounts(conn)}
    assert status["gone"][0] is None and "404" in status["gone"][1]
    assert status["Carol"][0] is not None and status["Carol"][1] is None

    # A later success clears the stored error.
    session.routes[lichess.EXPORT_URL.format(username="gone")] = FakeResponse(lines=[])
    ingest.sync_all(conn, session, cfg)
    assert all(r["last_error"] is None for r in db.list_accounts(conn))


def test_sync_selected_account_ids():
    cfg, conn = setup({"CHESS_ACCOUNTS": "lichess:Carol,lichess:rival"})
    ingest.seed_accounts(conn, cfg)
    session = FakeSession({LI_URL: FakeResponse(lines=[lichess_game()])})
    carol = db.account_id(conn, "lichess", "Carol")
    labels = []
    report = ingest.sync_all(conn, session, cfg, account_ids=[carol], on_account=labels.append)
    assert report.added == {"lichess:Carol": 1}
    assert labels == ["lichess:Carol"]
    assert ingest.PROGRESS.active == 0 and ingest.PROGRESS.account is None  # reset after


def test_sync_reports_progress_while_running():
    cfg, conn = setup({"CHESS_ACCOUNTS": "lichess:Carol,lichess:rival"})
    seen = []

    class Watching(FakeSession):
        def get(self, url, **kw):
            p = ingest.PROGRESS
            seen.append((p.active, p.account, p.index, p.total))
            return super().get(url, **kw)

    session = Watching({LI_URL: FakeResponse(lines=[lichess_game()])})
    ingest.sync_all(conn, session, cfg)
    assert (1, "lichess:Carol", 1, 2) in seen and (1, "lichess:rival", 2, 2) in seen


def test_backfill_lichess_judgments_only_fills_missing():
    cfg, conn = setup({"CHESS_ACCOUNTS": "lichess:Carol"})
    ingest.sync_all(conn, FakeSession({LI_URL: FakeResponse(lines=[
        lichess_game(id="old", analysis=True), lichess_game(id="plain")])}), cfg)
    conn.execute("UPDATE games SET site_judgments = NULL")  # as if ingested before v4
    analyzed = {"id": "old", "analysis": [{"eval": 1}, {"eval": 2, "judgment": {"name": "Mistake"}}]}
    session = FakeSession({lichess.EXPORT_IDS_URL: FakeResponse(lines=[analyzed])})
    assert ingest.backfill_lichess_judgments(conn, session, cfg) == 1
    assert session.calls[0]["data"] == "old"  # games without lichess analysis aren't asked for
    assert ingest.backfill_lichess_judgments(conn, FakeSession({}), cfg) == 0


def test_lichess_sync_releases_lock_while_streaming(tmp_path, monkeypatch):
    path = str(tmp_path / "c.db")
    cfg = load({"CHESS_ACCOUNTS": "lichess:Carol", "CHESS_DB_PATH": path})
    conn = db.connect(path)
    other = db.connect(path)
    other.execute("PRAGMA busy_timeout = 0")
    blocked = []

    def stream(*a, **k):
        yield lichess_game(id="a", created_at=1000)
        # Mid-stream (lichess can stall here), another writer must get in.
        try:
            with other:
                other.execute("UPDATE accounts SET created_at = created_at")
        except Exception as exc:
            blocked.append(exc)
        yield lichess_game(id="b", created_at=2000)

    monkeypatch.setattr(lichess, "fetch_games", stream)
    assert ingest.sync_all(conn, FakeSession({}), cfg).added == {"lichess:Carol": 2}
    assert blocked == []
