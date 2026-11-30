import re

import pytest
from fastapi.testclient import TestClient

from chessmine import db, ingest, jobs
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
    cfg = load({"CHESS_DB_PATH": str(tmp_path / "t.db"), "CHESS_ACCOUNTS": "lichess:envuser"})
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
    assert 'data-open="add-account"' in page.text and '<dialog id="add-account"' in page.text
    assert 'href="https://github.com/tommyschnabel/chessmine"' in page.text  # source link
    css = re.search(r'href="(/static/style\.css\?v=[0-9a-f]{10})"', page.text)
    assert css and client.get(css[1]).status_code == 200  # versioned, so caches refetch
    assert "envuser" in page.text and ">env<" in page.text
    assert "No analyzed games match" in client.get("/").text


def test_add_lichess_account_uses_canonical_name_and_syncs(env):
    client, conn, session, runner, run_spawned = env
    r = client.post("/accounts", data={"site": "lichess", "username": " @alicechess "}, headers=HX)
    assert r.status_code == 200
    assert "Added lichess account AliceChess" in r.text
    assert r.headers["HX-Trigger"] == "accountsChanged"  # the accounts table refreshes...
    assert 'hx-trigger="every 2s"' in client.get("/accounts/table").text  # ...and polls the sync
    assert 'id="add-account-body"' in r.text  # the add dialog's body, ready for another
    row = accounts(conn)[("lichess", "AliceChess")]
    assert row["source"] == "web"

    run_spawned()
    assert not runner.running
    assert runner.last_report.added == {"lichess:AliceChess": 1}
    assert accounts(conn)[("lichess", "AliceChess")]["games"] == 1
    status = client.get("/sync/status")
    assert status.headers["HX-Trigger"] == "accountsChanged"
    assert "1 new games" in status.text


def test_add_chesscom_account_uses_canonical_name(env):
    client, conn, *_ = env
    client.post("/accounts", data={"site": "chesscom", "username": "BOBPLAYS1"}, headers=HX)
    assert ("chesscom", "BobPlays1") in accounts(conn)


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


def test_delete_web_account(env):
    client, conn, _, _, run_spawned = env
    client.post("/accounts", data={"site": "lichess", "username": "AliceChess"}, headers=HX)
    run_spawned()
    id = accounts(conn)[("lichess", "AliceChess")]["id"]

    r = client.post(f"/accounts/{id}/delete", headers=HX)
    assert "deleted" in r.text
    assert ("lichess", "AliceChess") not in accounts(conn)
    assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0


def test_env_account_cannot_be_deleted(env):
    client, conn, *_ = env
    id = accounts(conn)[("lichess", "envuser")]["id"]
    assert "CHESS_ACCOUNTS" in client.post(f"/accounts/{id}/delete", headers=HX).text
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

    r = client.post("/analysis/jobs", data={"window": "2y", "account": ""}, headers=HX)
    assert "Queued analysis of last 2 years." in r.text
    assert 'hx-trigger="every 2s"' in r.text  # polls while work is queued
    r = client.post("/analysis/jobs", data={"window": "2y"}, headers=HX)
    assert "already queued" in r.text
    acct = accounts(conn)[("lichess", "envuser")]["id"]
    r = client.post("/analysis/jobs", data={"window": "1y", "account": str(acct)}, headers=HX)
    assert "for envuser (lichess)" in r.text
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
    r = client.post("/analysis/jobs", data={"window": "all", "account": "999"}, headers=HX)
    assert "No such account" in r.text
    r = client.post("/analysis/jobs", data={"window": "all"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/analysis"
    assert client.post("/analysis/jobs/999/cancel", headers=HX).text.count("No such job") == 1


def test_duration_filter():
    from chessmine.web.app import duration
    assert [duration(x) for x in (None, 5, 125, 3720)] == ["–", "5s", "2m", "1h 2m"]


def test_new_account_queues_its_analysis_after_first_sync(env):
    client, conn, _, runner, run_spawned = env
    client.post("/accounts", data={"site": "lichess", "username": "AliceChess"}, headers=HX)
    assert jobs.queued(conn) == []  # not before its games are in
    run_spawned()
    queued = jobs.queued(conn)
    assert len(queued) == 1
    job = queued[0]
    assert job["account_id"] == accounts(conn)[("lichess", "AliceChess")]["id"]
    assert job["scope"] == "all games"
    assert "AliceChess (lichess)" in client.get("/analysis/jobs").text

    runner.start()  # later syncs of the same account don't queue again
    run_spawned()
    assert len(jobs.queued(conn)) == 1


def test_analysis_queue_by_account(env):
    client, conn, *_ = env
    acct = accounts(conn)[("lichess", "envuser")]["id"]
    page = client.get("/analysis")
    assert f'<option value="{acct}">envuser (lichess)</option>' in page.text
    r = client.post("/analysis/jobs", data={"window": "1y", "account": str(acct)}, headers=HX)
    assert "last year for envuser (lichess)" in r.text
    r = client.post("/analysis/jobs", data={"window": "1y"}, headers=HX)
    assert "Queued analysis of last year." in r.text  # distinct from the account job
    assert [j["account_id"] for j in jobs.queued(conn)] == [acct, None]
    r = client.post("/analysis/jobs", data={"window": "1y", "account": "x"}, headers=HX)
    assert "No such account" in r.text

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


# --- header auth ------------------------------------------------------------

CAROL_USER = lichess.USER_URL.format(username="carolchess")
DAVE_USER = lichess.USER_URL.format(username="davechess")
AUTH = {"X-Auth-User": "admin"}


@pytest.fixture
def authed_env(tmp_path):
    routes = {
        ALICE_USER: FakeResponse(body={"id": "alicechess", "username": "AliceChess"}),
        CAROL_USER: FakeResponse(body={"id": "carolchess", "username": "CarolChess"}),
        DAVE_USER: FakeResponse(body={"id": "davechess", "username": "DaveChess"}),
        lichess.USER_URL.format(username="nobody"): FakeResponse(status_code=404),
        **{lichess.EXPORT_URL.format(username=u): FakeResponse(lines=[])
           for u in ("AliceChess", "CarolChess", "DaveChess")},
    }
    session = FakeSession(routes)
    cfg = load({"CHESS_DB_PATH": str(tmp_path / "t.db"), "AUTH_HEADER": "X-Auth-User"})
    runner = SyncRunner(cfg, lambda: session, spawn=lambda fn: fn())
    client = TestClient(create_app(cfg, session_factory=lambda: session, runner=runner))
    return client, db.connect(cfg.db_path)


def add(client, username, headers=None):
    return client.post("/accounts", data={"site": "lichess", "username": username},
                       headers={**HX, **(headers or {})})


def test_anonymous_additions_share_an_hourly_limit(authed_env):
    client, conn = authed_env
    assert "No open lichess account" in add(client, "nobody").text  # failures don't count
    assert "Added" in add(client, "AliceChess").text
    assert "Added" in add(client, "CarolChess").text
    limited = add(client, "DaveChess")
    assert "2 accounts an hour" in limited.text and "Try again in 60 min" in limited.text
    assert ("lichess", "DaveChess") not in accounts(conn)
    # Without HTMX the refusal is a real 429.
    assert client.post("/accounts", data={"site": "lichess", "username": "DaveChess"}).status_code == 429
    # Signed-in users aren't limited.
    assert "Added" in add(client, "DaveChess", AUTH).text


def test_anonymous_slots_free_up_after_an_hour(authed_env):
    _, conn = authed_env
    assert db.reserve_anon_addition(conn, 2, now=1000)[0]
    assert db.reserve_anon_addition(conn, 2, now=2000)[0]
    assert db.reserve_anon_addition(conn, 2, now=3000) == (None, 1600)
    assert db.reserve_anon_addition(conn, 2, now=4601)[0]  # first slot expired
    assert db.reserve_anon_addition(conn, 0, now=5000) == (None, 3600)


def test_only_signed_in_users_delete(authed_env):
    client, conn = authed_env
    add(client, "AliceChess", AUTH)
    id = accounts(conn)[("lichess", "AliceChess")]["id"]
    page = client.get("/accounts").text
    assert "Delete" not in page and "Sign in" in page
    assert client.post(f"/accounts/{id}/delete").status_code == 403
    assert "Sign in to delete" in client.post(f"/accounts/{id}/delete", headers=HX).text
    assert ("lichess", "AliceChess") in accounts(conn)
    page = client.get("/accounts", headers=AUTH).text
    assert "Delete" in page and ">admin<" in page and "Sign in" not in page
    assert "deleted" in client.post(f"/accounts/{id}/delete", headers={**HX, **AUTH}).text
    assert ("lichess", "AliceChess") not in accounts(conn)


def test_no_auth_header_configured_means_everyone_is_trusted(env):
    client, conn, _, _, run_spawned = env
    assert "Sign in" not in client.get("/accounts").text
    add(client, "AliceChess")
    run_spawned()
    id = accounts(conn)[("lichess", "AliceChess")]["id"]
    assert "deleted" in client.post(f"/accounts/{id}/delete", headers=HX).text


def test_login_redirects_back_to_local_paths_only(authed_env):
    client, _ = authed_env
    def target(next):
        return client.get("/login", params={"next": next}, follow_redirects=False).headers["location"]
    assert target("/accounts") == "/accounts"
    for evil in ("https://evil.example", "//evil.example", "/\\evil.example"):
        assert target(evil) == "/"


def test_login_url_sends_visitors_to_the_sign_in_page(tmp_path):
    cfg = load({"CHESS_DB_PATH": str(tmp_path / "t.db"), "AUTH_HEADER": "X-Auth-User",
                "LOGIN_URL": "https://auth.example.com/?rd={return_to}"})
    client = TestClient(create_app(cfg, runner=SyncRunner(cfg, FakeSession, spawn=lambda fn: None)),
                        base_url="https://chess.example.com")
    def target(next):
        return client.get("/login", params={"next": next}, follow_redirects=False).headers["location"]
    assert target("/accounts?x=1") == (
        "https://auth.example.com/?rd=https%3A%2F%2Fchess.example.com%2Faccounts%3Fx%3D1"
    )
    assert target("//evil.example") == "https://auth.example.com/?rd=https%3A%2F%2Fchess.example.com%2F"
    page = client.get("/patterns", params={"tc": "blitz"}).text
    assert 'href="/login?next=/patterns%3Ftc%3Dblitz"' in page


def test_analysis_page_is_for_signed_in_users(authed_env):
    client, conn = authed_env
    running, _ = jobs.enqueue(conn, years=None, source="web")
    jobs.claim_next(conn)
    queued, _ = jobs.enqueue(conn, years=1, source="web")

    r = client.get("/analysis", params={"x": "1"}, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/login?next=/analysis%3Fx%3D1")
    assert client.get("/analysis/jobs", headers=HX).status_code == 403
    assert client.post("/analysis/jobs", data={"window": "1y"}).status_code == 403
    assert client.post(f"/analysis/jobs/{queued}/cancel", headers=HX).status_code == 403
    assert client.post(f"/analysis/jobs/{running}/cancel").status_code == 403
    assert [j["status"] for j in jobs.queued(conn)] == ["queued"]
    assert not jobs.cancel_requested(conn, running)
    assert 'href="/analysis"' not in client.get("/").text

    page = client.get("/analysis", headers=AUTH).text
    assert "Cancel</button>" in page and "Remove</button>" in page
    assert 'href="/analysis"' in client.get("/", headers=AUTH).text
    assert "Removed" in client.post(f"/analysis/jobs/{queued}/cancel", headers={**HX, **AUTH}).text
    assert "Stopping" in client.post(f"/analysis/jobs/{running}/cancel", headers={**HX, **AUTH}).text


def test_favicon(env):
    client, *_ = env
    page = client.get("/accounts").text
    assert 'rel="icon" href="' in page and "favicon.svg" in page
    for path in ("/static/favicon.svg", "/static/favicon-32.png",
                 "/static/apple-touch-icon.png", "/favicon.ico"):
        assert client.get(path).status_code == 200, path
    assert client.get("/favicon.ico").headers["content-type"] == "image/png"


def test_sync_indicator_shows_progress(env, monkeypatch):
    client, conn, session, runner, run_spawned = env
    idle = client.get("/sync/indicator").text
    assert "sync-icon" not in idle and 'every 30s' in idle

    r = client.post("/sync", headers=HX)
    assert r.headers["HX-Trigger"] == "syncStarted"
    busy = client.get("/sync/indicator").text
    assert 'id="sync-icon"' in busy and "every 2s" in busy and "Syncing…" in busy

    # Mid-sync, as sync_all reports it.
    monkeypatch.setattr(ingest, "PROGRESS", ingest.Progress(
        active=1, account="lichess:AliceChess", index=2, total=3,
        detail="1,200 games read", new_games=15))
    busy = client.get("/sync/indicator").text
    assert ("Syncing AliceChess on lichess (account 2 of 3)\n1,200 games read, 15 new games"
            in busy)
    assert "Syncing AliceChess on lichess (account 2 of 3) · 1,200 games read" in client.get("/accounts").text
    assert 'id="sync-icon"' in client.get("/").text  # every page's top bar

    monkeypatch.setattr(ingest, "PROGRESS", ingest.Progress())
    run_spawned()
    assert "sync-icon" not in client.get("/sync/indicator").text
