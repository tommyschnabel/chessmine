import pytest
from fastapi.testclient import TestClient

from chessmine import db
from chessmine.config import load
from chessmine.sources import chesscom, lichess
from chessmine.web.app import ago, create_app
from chessmine.web.sync import SyncRunner

from .fakes import FakeResponse, FakeSession
from .samples import lichess_game

HX = {"HX-Request": "true"}
ALICE_USER = lichess.USER_URL.format(username="alicechess")
ALICE_GAMES = lichess.EXPORT_URL.format(username="AliceChess")
CD_USER = chesscom.PLAYER_URL.format(username="bobplays1")
CD_ARCHIVES = chesscom.ARCHIVES_URL.format(username="bobplays1")


@pytest.fixture
def env(tmp_path):
    routes = {
        ALICE_USER: FakeResponse(body={"id": "alicechess", "username": "AliceChess"}),
        ALICE_GAMES: FakeResponse(lines=[lichess_game(white="AliceChess")]),
        CD_USER: FakeResponse(body={"username": "bobplays1",
                                    "url": "https://www.chess.com/member/BobPlays1"}),
        CD_ARCHIVES: FakeResponse(body={"archives": []}),
    }
    session = FakeSession(routes)
    cfg = load({"CHESS_DB_PATH": str(tmp_path / "t.db"), "CHESS_ACCOUNTS": "lichess:envuser@me"})
    spawned = []
    runner = SyncRunner(cfg, lambda: session, spawn=spawned.append)
    client = TestClient(create_app(cfg, session_factory=lambda: session, runner=runner))
    conn = db.connect(cfg.db_path)

    def run_spawned():
        while spawned:
            spawned.pop(0)()

    return client, conn, session, runner, run_spawned


def accounts(conn):
    return {(r["site"], r["username"]): r for r in db.list_accounts(conn)}


def test_accounts_page_lists_env_account(env):
    client, *_ = env
    page = client.get("/accounts")
    assert page.status_code == 200
    assert "envuser" in page.text and ">env<" in page.text
    assert "No analysed games match" in client.get("/").text


def test_add_lichess_account_uses_canonical_name_and_syncs(env):
    client, conn, session, runner, run_spawned = env
    r = client.post("/accounts", data={"site": "lichess", "username": " @alicechess ", "player": "carol"},
                    headers=HX)
    assert r.status_code == 200
    assert "Added lichess account AliceChess" in r.text
    assert 'hx-trigger="every 2s"' in r.text  # sync status starts polling
    row = accounts(conn)[("lichess", "AliceChess")]
    assert (row["player"], row["source"]) == ("carol", "web")

    run_spawned()
    assert not runner.running
    assert runner.last_report.added == {"lichess:AliceChess": 1}
    assert accounts(conn)[("lichess", "AliceChess")]["games"] == 1
    status = client.get("/sync/status")
    assert status.headers["HX-Trigger"] == "accountsChanged"
    assert "1 new games" in status.text


def test_add_chesscom_account_player_defaults_to_username(env):
    client, conn, *_ = env
    client.post("/accounts", data={"site": "chesscom", "username": "BOBPLAYS1"}, headers=HX)
    assert accounts(conn)[("chesscom", "BobPlays1")]["player"] == "BobPlays1"


@pytest.mark.parametrize(
    "data,message",
    [
        ({"site": "fics", "username": "x1"}, "Pick lichess or chess.com"),
        ({"site": "lichess", "username": "bad/name"}, "Usernames are"),
        ({"site": "lichess", "username": "nobody"}, "No open lichess account named nobody"),
        ({"site": "lichess", "username": "ENVUSER"}, "already tracked"),
    ],
)
def test_add_account_errors_keep_form_values(env, data, message):
    client, conn, *_ = env
    r = client.post("/accounts", data=data, headers=HX)
    assert r.status_code == 200
    assert message in r.text
    assert f'value="{data["username"]}"' in r.text
    assert len(accounts(conn)) == 1


def test_add_account_site_unreachable(env):
    client, conn, session, *_ = env
    session.routes[ALICE_USER] = FakeResponse(503)
    r = client.post("/accounts", data={"site": "lichess", "username": "AliceChess"}, headers=HX)
    assert "reach lichess to check" in r.text


def test_non_htmx_post_redirects_or_shows_full_page_error(env):
    client, *_ = env
    ok = client.post("/accounts", data={"site": "lichess", "username": "AliceChess"},
                     follow_redirects=False)
    assert ok.status_code == 303
    bad = client.post("/accounts", data={"site": "lichess", "username": "nobody"})
    assert bad.status_code == 400 and "<html" in bad.text and "No open lichess" in bad.text


def test_regroup_and_delete_web_account(env):
    client, conn, _, _, run_spawned = env
    client.post("/accounts", data={"site": "lichess", "username": "AliceChess"}, headers=HX)
    run_spawned()
    id = accounts(conn)[("lichess", "AliceChess")]["id"]

    client.post(f"/accounts/{id}/player", data={"player": "me"}, headers=HX)
    assert accounts(conn)[("lichess", "AliceChess")]["player"] == "me"

    r = client.post(f"/accounts/{id}/delete", headers=HX)
    assert "deleted" in r.text
    assert ("lichess", "AliceChess") not in accounts(conn)
    assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0


def test_env_account_cannot_be_deleted_or_regrouped(env):
    client, conn, *_ = env
    id = accounts(conn)[("lichess", "envuser")]["id"]
    assert "CHESS_ACCOUNTS" in client.post(f"/accounts/{id}/delete", headers=HX).text
    assert "CHESS_ACCOUNTS" in client.post(f"/accounts/{id}/player", data={"player": "x"},
                                           headers=HX).text
    assert ("lichess", "envuser") in accounts(conn)


def test_delete_refused_while_syncing(env):
    client, conn, _, runner, run_spawned = env
    client.post("/accounts", data={"site": "lichess", "username": "AliceChess"}, headers=HX)
    assert runner.running
    id = accounts(conn)[("lichess", "AliceChess")]["id"]
    assert "sync is running" in client.post(f"/accounts/{id}/delete", headers=HX).text
    run_spawned()


def test_sync_button_queues_while_running(env):
    client, _, session, runner, run_spawned = env
    session.routes[lichess.EXPORT_URL.format(username="envuser")] = FakeResponse(lines=[])
    client.post("/sync", headers=HX)
    r = client.post("/sync", headers=HX)
    assert runner.queued == 2 and "Syncing" in r.text
    run_spawned()
    assert not runner.running and runner.queued == 0


def test_last_report_covers_whole_queue(env):
    client, _, session, runner, run_spawned = env
    session.routes[lichess.EXPORT_URL.format(username="envuser")] = FakeResponse(lines=[])
    client.post("/accounts", data={"site": "lichess", "username": "AliceChess"}, headers=HX)
    client.post("/accounts", data={"site": "chesscom", "username": "BobPlays1"}, headers=HX)
    run_spawned()
    assert runner.last_report.added == {"lichess:AliceChess": 1, "chesscom:BobPlays1": 0}


def test_runner_survives_unexpected_errors(env):
    _, _, _, runner, run_spawned = env
    runner.session_factory = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    runner.start()
    run_spawned()
    assert runner.last_report.errors == {"sync": "boom"}
    assert not runner.running


def test_ago():
    import time
    assert ago(None) == "never"
    assert ago(time.time() - 5) == "just now"
    assert ago(time.time() - 7200) == "2h ago"


# --- analysis jobs ----------------------------------------------------------

from chessmine import jobs  # noqa: E402


def test_analysis_page_queue_and_cancel(env):
    client, conn, *_ = env
    page = client.get("/analysis")
    assert page.status_code == 200
    assert "Nothing running" in page.text and "last 2 years" in page.text
    assert 'href="/analysis"' in page.text

    r = client.post("/analysis/jobs", data={"window": "2y", "player": ""}, headers=HX)
    assert "Queued analysis of last 2 years." in r.text
    assert 'hx-trigger="every 2s"' in r.text  # polls while work is queued
    r = client.post("/analysis/jobs", data={"window": "2y"}, headers=HX)
    assert "already queued" in r.text
    r = client.post("/analysis/jobs", data={"window": "1y", "player": "me"}, headers=HX)
    assert "for me" in r.text
    assert len(jobs.queued(conn)) == 2

    running = jobs.claim_next(conn)
    jobs.record_progress(conn, running["id"], jobs.Report(analyzed=40, total=100,
                                                          positions_searched=900))
    r = client.get("/analysis/jobs")
    assert "40 / 100 games" in r.text and "900 positions" in r.text

    r = client.post(f"/analysis/jobs/{running['id']}/cancel", headers=HX)
    assert "Stopping" in r.text
    assert jobs.cancel_requested(conn, running["id"])
    queued_id = jobs.queued(conn)[0]["id"]
    r = client.post(f"/analysis/jobs/{queued_id}/cancel", headers=HX)
    assert "Removed from the queue" in r.text
    assert jobs.queued(conn) == []


def test_analysis_rejects_bad_input_and_works_without_js(env):
    client, conn, *_ = env
    r = client.post("/analysis/jobs", data={"window": "5y"})
    assert r.status_code == 400 and "Pick a time window" in r.text
    r = client.post("/analysis/jobs", data={"window": "all", "player": "nobody"}, headers=HX)
    assert "No player named nobody" in r.text
    r = client.post("/analysis/jobs", data={"window": "all"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/analysis"
    assert client.post("/analysis/jobs/999/cancel", headers=HX).text.count("No such job") == 1


def test_duration_filter():
    from chessmine.web.app import duration
    assert [duration(x) for x in (None, 5, 125, 3720)] == ["–", "5s", "2m", "1h 2m"]


def test_new_account_queues_its_analysis_after_first_sync(env):
    client, conn, _, runner, run_spawned = env
    client.post("/accounts", data={"site": "lichess", "username": "AliceChess", "player": "carol"},
                headers=HX)
    assert jobs.queued(conn) == []  # not before its games are in
    run_spawned()
    queued = jobs.queued(conn)
    assert len(queued) == 1
    job = queued[0]
    assert job["account_id"] == accounts(conn)[("lichess", "AliceChess")]["id"]
    assert (job["scope"], job["player"]) == ("all games", None)
    assert "AliceChess (lichess)" in client.get("/analysis/jobs").text

    runner.start()  # later syncs of the same account don't queue again
    run_spawned()
    assert len(jobs.queued(conn)) == 1


def test_analysis_queue_by_account_or_player(env):
    client, conn, *_ = env
    acct = accounts(conn)[("lichess", "envuser")]["id"]
    page = client.get("/analysis")
    assert f'value="account:{acct}"' in page.text
    r = client.post("/analysis/jobs", data={"window": "1y", "games_of": f"account:{acct}"},
                    headers=HX)
    assert "last year for envuser (lichess)" in r.text
    r = client.post("/analysis/jobs", data={"window": "1y", "games_of": "player:me"}, headers=HX)
    assert "Queued analysis of last year for me." in r.text  # distinct from the account job
    assert [(j["account_id"], j["player"]) for j in jobs.queued(conn)] == [(acct, None), (None, "me")]
    r = client.post("/analysis/jobs", data={"window": "1y", "games_of": "account:999"}, headers=HX)
    assert "No such account" in r.text
    r = client.post("/analysis/jobs", data={"window": "1y", "games_of": "bogus"}, headers=HX)
    assert "Pick whose games" in r.text


def test_new_account_waits_for_a_successful_sync_before_analysis(env):
    client, conn, session, runner, run_spawned = env
    session.routes[ALICE_GAMES] = FakeResponse(status_code=403)
    client.post("/accounts", data={"site": "lichess", "username": "AliceChess"}, headers=HX)
    run_spawned()
    assert jobs.queued(conn) == []
    session.routes[ALICE_GAMES] = FakeResponse(lines=[lichess_game(white="AliceChess")])
    runner.start()  # e.g. Sync all, once the site is back
    run_spawned()
    assert len(jobs.queued(conn)) == 1


def test_restart_resumes_first_sync_of_new_accounts(env, tmp_path):
    client, conn, session, runner, run_spawned = env
    client.post("/accounts", data={"site": "lichess", "username": "AliceChess"}, headers=HX)
    # The container restarts before the sync runs: a fresh runner, same DB.
    spawned = []
    fresh = SyncRunner(runner.cfg, lambda: session, spawn=spawned.append)
    assert fresh.resume(conn) == [accounts(conn)[("lichess", "AliceChess")]["id"]]
    while spawned:
        spawned.pop(0)()
    assert accounts(conn)[("lichess", "AliceChess")]["games"] == 1
    assert len(jobs.queued(conn)) == 1
    assert fresh.resume(conn) == []  # env accounts and synced ones are left alone
