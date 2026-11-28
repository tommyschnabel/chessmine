"""Background worker: hourly ingest plus the analysis job queue.

Runs in its own thread under `serve` (next to the web UI) or alone under
`worker`. It polls the job table every few seconds, so a job queued from the
web starts promptly and a cancel is noticed within a couple of seconds.

Jobs live in the database, so they survive restarts: at startup a job left
running is put back in the queue and the queue carries on straight away
(finished games are saved as they go, so nothing is redone). The hourly
ingest runs on its own thread, so neither waits for the other: a slow sync
doesn't hold up resuming, and a long backfill doesn't hold up syncing.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing

import requests

from . import analysis, db, ingest, jobs, openings
from .config import Config
from .sources.common import new_session

FINISH_ATTEMPTS = 5
FINISH_RETRY_SECONDS = 5

log = logging.getLogger(__name__)


class Worker:
    def __init__(
        self,
        cfg: Config,
        *,
        interval: int = 3600,
        evaluator_factory: Callable[[], analysis.Evaluator] | None = None,
        session_factory: Callable[[], requests.Session] = new_session,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = cfg
        self.interval = interval
        self.evaluator_factory = evaluator_factory or (
            lambda: analysis.StockfishEvaluator(
                cfg.stockfish_path, cfg.analysis_depth, cfg.analysis_hash_mb
            )
        )
        self.session_factory = session_factory
        self.clock = clock
        self.next_pass: float | None = None  # None = due now
        self.conn = db.connect(cfg.db_path)
        requeued = jobs.recover(self.conn)
        if requeued:
            log.info("requeued %d analysis jobs interrupted by a restart", requeued)

    @property
    def years(self) -> int | None:
        return self.cfg.analysis_since_years or None

    def scheduled_pass(self) -> None:
        """Ingest every account, then queue analysis of whatever is new.

        Uses its own connection: under run_forever it runs on the schedule
        thread, alongside a job on the worker thread.
        """
        self.next_pass = self.clock() + self.interval
        with closing(db.connect(self.cfg.db_path)) as conn:
            report = ingest.sync_all(conn, self.session_factory(), self.cfg)
            log.info("ingest: %d new games, %d accounts failed",
                     sum(report.added.values()), len(report.errors))
            labeled = openings.label_games(conn)
            if labeled:
                log.info("named the opening of %d games", labeled)
            key = analysis.analysis_key(self.cfg.analysis_depth)
            since = jobs.since_for(self.years)
            if analysis.count_pending(conn, key, since=since, retry_failed=False):
                id, created = jobs.enqueue(conn, years=self.years, source="schedule")
                if created:
                    log.info("queued analysis job %d (%s)", id, jobs.scope_for(self.years))
            elif jobs.running(conn) is None and not jobs.queued(conn):
                # Nothing to search, but a classifier change still applies.
                analysis.reclassify(conn, key)

    def run_job(self) -> bool:
        """Run the oldest queued job to completion. False if the queue is empty."""
        job = jobs.claim_next(self.conn)
        if job is None:
            return False
        id = job["id"]
        log.info("analysis job %d started: %s, %s", id, job["scope"], jobs.who(job))
        last = [0.0]

        def progress(report: analysis.Report) -> None:
            jobs.record_progress(self.conn, id, report)
            if report.analyzed and (report.analyzed % 25 == 0 or time.monotonic() - last[0] > 60):
                last[0] = time.monotonic()
                log.info("job %d: %d/%d games", id, report.analyzed + report.failed, report.total)

        try:
            with analysis.analysis_lock(self.cfg.db_path):
                report = analysis.analyze(
                    self.conn,
                    self.cfg.db_path,
                    depth=self.cfg.analysis_depth,
                    evaluator_factory=self.evaluator_factory,
                    workers=self.cfg.analysis_workers,
                    since=job["since"],
                    account_id=job["account_id"],
                    # Scheduled jobs skip games that already failed; one
                    # queued by hand gives them another go.
                    retry_failed=job["source"] != "schedule",
                    progress=progress,
                    should_stop=lambda: jobs.cancel_requested(self.conn, id),
                )
        except analysis.AnalysisRunning:
            log.info("job %d: another analysis holds the lock; will retry", id)
            jobs.unclaim(self.conn, id)
            return False
        except Exception as exc:
            log.exception("job %d failed", id)
            self._finish(id, None, error=str(exc) or type(exc).__name__)
            return True
        self._finish(id, report)
        log.info(
            "job %d %s: %d analyzed, %d failed, %d positions searched, %.0fs",
            id, "canceled" if report.canceled else "done",
            report.analyzed, report.failed, report.positions_searched, report.seconds,
        )
        return True

    def _finish(self, id: int, report: analysis.Report | None, error: str | None = None) -> None:
        """jobs.finish, retried: if the job can't be marked finished it stays
        'running' and shows as the current job until the next restart."""
        for attempt in range(FINISH_ATTEMPTS):
            try:
                jobs.finish(self.conn, id, report, error=error)
                return
            except sqlite3.OperationalError:
                if attempt == FINISH_ATTEMPTS - 1:
                    raise
                log.warning("job %d: database busy, retrying finish", id)
                time.sleep(FINISH_RETRY_SECONDS)

    def pass_if_due(self) -> None:
        if self.next_pass is None or self.clock() >= self.next_pass:
            try:
                self.scheduled_pass()
            except Exception:
                log.exception("scheduled pass failed")

    def step(self) -> bool:
        """The scheduled pass if due, then one job: both loops on one thread
        (for tests). True if a job ran."""
        self.pass_if_due()
        return self.run_job()

    def run_forever(self, stop: threading.Event | None = None, poll: float = 3.0) -> None:
        """Jobs on this thread, scheduled passes on another."""
        stop = stop or threading.Event()
        threading.Thread(
            target=self._schedule_loop, args=(stop, poll), name="schedule", daemon=True
        ).start()
        if jobs.queued(self.conn):
            log.info("resuming %d queued analysis jobs", len(jobs.queued(self.conn)))
        while not stop.is_set():
            try:
                busy = self.run_job()
            except Exception:
                log.exception("worker step failed")
                busy = False
            if not busy:
                stop.wait(poll)

    def _schedule_loop(self, stop: threading.Event, poll: float) -> None:
        while not stop.is_set():
            self.pass_if_due()
            stop.wait(poll)
