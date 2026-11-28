import threading
import time

import pytest

from chessmine import analysis, config, db, ingest, jobs
from chessmine.config import Account
from chessmine.worker import Worker

from .test_analysis import HANG_QUEEN, SCHOLARS_MATE, SHARED_OPENING, MaterialEvaluator, make_game

NOW = int(time.time())
DAY = 86400


def game(id, pgn, days_ago):
    g = make_game(id, pgn)
    return g.__class__(**{**g.__dict__, "played_at": NOW - days_ago * DAY})


@pytest.fixture
def cfg(tmp_path):
    return config.load({"CHESS_DB_PATH": str(tmp_path / "c.db"), "ANALYSIS_WORKERS": "1"})


@pytest.fixture
def conn(cfg):
    conn = db.connect(cfg.db_path)
    acct = db.add_web_account(conn, Account("lichess", "me", "me"))
    for g in (game("new", HANG_QUEEN, 10), game("mid", SHARED_OPENING, 500),
              game("old", SCHOLARS_MATE, 1000)):
        db.insert_game(conn, acct, g)
    conn.commit()  # the worker writes through its own connection
    return conn


def analysed(conn):
    return {r[0] for r in conn.execute(
        "SELECT g.site_game_id FROM game_analysis ga JOIN games g ON g.id = ga.game_id")}


def make_worker(cfg, monkeypatch, **kw):
    monkeypatch.setattr(ingest, "sync_all", lambda *a, **k: ingest.Report())
    return Worker(cfg, evaluator_factory=lambda: MaterialEvaluator([]), **kw)


# --- analyze(): window and cancel -------------------------------------------


def test_since_limits_analysis_to_window(conn, cfg):
    since = jobs.since_for(1, now=NOW)
    key = analysis.analysis_key(16)
    assert analysis.count_pending(conn, key, since=since) == 1
    assert analysis.count_pending(conn, key) == 3
    report = analysis.analyze(conn, cfg.db_path, depth=16, since=since,
                              evaluator_factory=lambda: MaterialEvaluator([]))
    assert (report.total, report.analyzed) == (1, 1)
    assert analysed(conn) == {"new"}


def test_should_stop_drops_unstarted_games_and_keeps_finished_ones(conn, cfg):
    seen = []
    report = analysis.analyze(
        conn, cfg.db_path, depth=16,
        evaluator_factory=lambda: MaterialEvaluator([]),
        progress=lambda r: seen.append(r.analyzed),
        should_stop=lambda: seen[-1] >= 1,
    )
    assert report.cancelled
    # Window is workers*2 = 2 games; the second may already be running.
    assert 1 <= report.analyzed <= 2 < report.total == 3
    assert "new" in analysed(conn) and "old" not in analysed(conn)


# --- the queue --------------------------------------------------------------


def test_enqueue_dedupes_waiting_jobs(conn):
    a, created = jobs.enqueue(conn, years=2)
    assert created
    assert jobs.enqueue(conn, years=2) == (a, False)
    b, created = jobs.enqueue(conn, years=2, player="me")
    assert created and b != a
    c, _ = jobs.enqueue(conn, years=None)
    assert [j["scope"] for j in jobs.queued(conn)] == ["last 2 years", "last 2 years", "all games"]
    assert jobs.queued(conn)[2]["since"] is None and c


def test_schedule_skips_while_same_scope_runs(conn):
    id, _ = jobs.enqueue(conn, years=2, source="schedule")
    jobs.claim_next(conn)
    assert jobs.enqueue(conn, years=2, source="schedule") == (id, False)
    # A web request still queues behind it.
    assert jobs.enqueue(conn, years=2)[1]


def test_cancel_queued_and_running(conn):
    a, _ = jobs.enqueue(conn, years=1)
    b, _ = jobs.enqueue(conn, years=2)
    assert jobs.claim_next(conn)["id"] == a
    assert jobs.cancel(conn, b) == "cancelled"
    assert jobs.queued(conn) == []
    assert not jobs.cancel_requested(conn, a)
    assert jobs.cancel(conn, a) == "cancelling"
    assert jobs.cancel_requested(conn, a)
    assert jobs.cancel(conn, 999) is None


def test_recover_requeues_interrupted_jobs(conn):
    a, _ = jobs.enqueue(conn, years=1)
    jobs.claim_next(conn)
    assert jobs.recover(conn) == 1
    assert jobs.queued(conn)[0]["id"] == a
    jobs.claim_next(conn)
    jobs.cancel(conn, a)
    assert jobs.recover(conn) == 0
    assert jobs.recent(conn)[0]["status"] == "cancelled"


def test_rate_and_eta():
    job = {"started_at": 1000, "updated_at": 1100, "done": 50, "failed": 0, "total": 150}
    per_min, eta = jobs.rate_and_eta(job)
    assert per_min == pytest.approx(30)
    assert eta == pytest.approx(200)
    assert jobs.rate_and_eta({**job, "done": 0}) == (None, None)


# --- the worker -------------------------------------------------------------


def test_worker_runs_queue_oldest_first(conn, cfg, monkeypatch):
    w = make_worker(cfg, monkeypatch)
    w.next_pass = float("inf")  # no scheduled pass
    jobs.enqueue(conn, years=None, player="me")
    jobs.enqueue(conn, years=1)
    assert w.step()
    first = jobs.recent(conn)[0]
    assert (first["status"], first["total"], first["done"]) == ("done", 3, 3)
    assert w.step()  # nothing left in window: done with 0
    assert jobs.recent(conn)[0]["total"] == 0
    assert not w.step()


def test_worker_cancel_from_another_connection(conn, cfg, monkeypatch):
    w = make_worker(cfg, monkeypatch)
    w.next_pass = float("inf")
    id, _ = jobs.enqueue(conn, years=None)
    other = db.connect(cfg.db_path)
    real_progress = jobs.record_progress

    def cancel_after_first(c, job_id, report):
        real_progress(c, job_id, report)
        if report.analyzed == 1:
            jobs.cancel(other, job_id)

    monkeypatch.setattr(jobs, "record_progress", cancel_after_first)
    w.step()
    job = jobs.recent(conn)[0]
    assert job["status"] == "cancelled" and job["done"] < 3


def test_scheduled_pass_queues_only_when_games_pending(conn, cfg, monkeypatch):
    cfg = config.load({"CHESS_DB_PATH": cfg.db_path, "ANALYSIS_WORKERS": "1",
                       "ANALYSIS_SINCE_YEARS": "2"})
    w = make_worker(cfg, monkeypatch)
    w.step()  # pass is due at start; queues and runs the 2-year job
    assert [j["scope"] for j in jobs.recent(conn)] == ["last 2 years"]
    w.next_pass = 0
    w.step()  # nothing new in the window: no job
    assert len(jobs.recent(conn)) == 1
    assert analysed(conn) == {"new", "mid"}


def test_worker_leaves_job_queued_while_cli_holds_lock(conn, cfg, monkeypatch):
    w = make_worker(cfg, monkeypatch)
    w.next_pass = float("inf")
    jobs.enqueue(conn, years=1)
    with analysis.analysis_lock(cfg.db_path):
        assert not w.step()
    assert len(jobs.queued(conn)) == 1


def test_run_forever_stops(cfg, conn, monkeypatch):
    w = make_worker(cfg, monkeypatch)
    w.next_pass = float("inf")
    stop = threading.Event()
    t = threading.Thread(target=w.run_forever, args=(stop, 0.01))
    t.start()
    stop.set()
    t.join(2)
    assert not t.is_alive()


def test_insert_game_tolerates_duplicates(conn):
    g = game("new", HANG_QUEEN, 10)
    assert not db.insert_game(conn, 1, g)


def test_account_job_analyses_only_that_account(conn, cfg, monkeypatch):
    other = db.add_web_account(conn, Account("chesscom", "you", "me"))
    db.insert_game(conn, other, game("theirs", HANG_QUEEN, 5))
    conn.commit()
    key = analysis.analysis_key(cfg.analysis_depth)
    assert analysis.count_pending(conn, key, account_id=other) == 1
    id, created = jobs.enqueue(conn, years=None, account_id=other)
    assert created
    assert jobs.enqueue(conn, years=None, account_id=other) == (id, False)
    assert jobs.enqueue(conn, years=None)[1]  # an everyone job is a different scope
    assert jobs.who(jobs.queued(conn)[0]) == "you (chess.com)"
    worker = make_worker(cfg, monkeypatch)
    assert worker.run_job()
    assert analysed(conn) == {"theirs"}


def test_restart_resumes_running_and_queued_jobs(conn, cfg, monkeypatch):
    first, _ = jobs.enqueue(conn, years=1)
    second, _ = jobs.enqueue(conn, years=None)
    jobs.claim_next(conn)  # the first was mid-run when the process died
    w = make_worker(cfg, monkeypatch)  # a fresh worker = startup
    assert jobs.queued(conn)[0]["id"] == first
    # The schedule thread would block forever; jobs must still run.
    hang = threading.Event()
    monkeypatch.setattr(Worker, "scheduled_pass", lambda self: hang.wait())
    stop = threading.Event()
    t = threading.Thread(target=w.run_forever, args=(stop, 0.01))
    t.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and len(jobs.recent(conn)) < 2:
        time.sleep(0.02)
    stop.set()
    hang.set()
    t.join(5)
    assert [(j["id"], j["status"]) for j in jobs.recent(conn)] == [(second, "done"), (first, "done")]
    assert analysed(conn) == {"new", "mid", "old"}


class BrokenOn:
    """Engine that dies on one position, like Stockfish on an illegal setup."""

    name = "material 1.0"

    def __init__(self, bad_game_moves):
        self.inner = MaterialEvaluator([])
        self.bad = bad_game_moves

    def evaluate(self, board, game=None):
        if len(board.move_stack) == self.bad:
            import chess.engine
            raise chess.engine.EngineTerminatedError("died")
        return self.inner.evaluate(board, game)

    def close(self):
        pass


def test_schedule_stops_retrying_a_game_that_fails(conn, cfg, monkeypatch):
    w = make_worker(cfg, monkeypatch)
    w.evaluator_factory = lambda: BrokenOn(5)
    w.step()  # pass queues a job for every game; each dies at ply 5
    assert jobs.recent(conn)[0]["failed"] == 3
    w.next_pass = 0
    w.step()
    assert len(jobs.recent(conn)) == 1  # nothing queued again for it
    # Queued by hand, it's tried again (and works with a healthy engine).
    w.evaluator_factory = lambda: MaterialEvaluator([])
    jobs.enqueue(conn, years=None, source="web")
    w.next_pass = float("inf")
    w.step()
    assert analysed(conn) == {"new", "mid", "old"}
