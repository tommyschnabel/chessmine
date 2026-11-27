"""Background sync for the web app: one sync at a time, extra requests queue."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

import requests

from .. import db, ingest, jobs, openings
from ..config import Config

log = logging.getLogger(__name__)


class SyncRunner:
    def __init__(
        self,
        cfg: Config,
        session_factory: Callable[[], requests.Session],
        spawn: Callable[[Callable[[], None]], None] | None = None,
    ):
        self.cfg = cfg
        self.session_factory = session_factory
        self._spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True).start())
        self._lock = threading.Lock()
        # Each entry is a list of account ids, or None for every account.
        self._queue: list[list[int] | None] = []
        # Accounts to queue analysis for once their next sync is done.
        self._analyze_after: set[int] = set()
        self.running = False
        self.current: str | None = None
        self.last_report: ingest.Report | None = None
        self.finished_at: float | None = None

    def start(self, account_ids: list[int] | None = None, *, analyze: bool = False) -> None:
        """Sync these accounts (None = all) now, or after the running sync.

        analyze: once synced, queue analysis of these accounts' games (over
        ANALYSIS_SINCE_YEARS, like the schedule). Used for new accounts.
        """
        with self._lock:
            self._queue.append(account_ids)
            if analyze and account_ids:
                self._analyze_after.update(account_ids)
            if self.running:
                return
            self.running = True
        self._spawn(self._run)

    @property
    def queued(self) -> int:
        with self._lock:
            return len(self._queue)

    def _run(self) -> None:
        # One report covers everything run until the queue drains.
        report = ingest.Report()
        while True:
            with self._lock:
                if not self._queue:
                    self.last_report = report
                    self.running = False
                    self.current = None
                    self.finished_at = time.time()
                    return
                ids = self._queue.pop(0)
                if any(q is None for q in self._queue):
                    ids = None  # a full sync is queued anyway; fold into it
                    self._queue.clear()
            part = self._sync(ids)
            for label, n in part.added.items():
                report.added[label] = report.added.get(label, 0) + n
            report.errors.update(part.errors)

    def _sync(self, ids: list[int] | None) -> ingest.Report:
        try:
            conn = db.connect(self.cfg.db_path, migrate_schema=False)
            try:
                report = ingest.sync_all(
                    conn, self.session_factory(), self.cfg,
                    account_ids=ids, on_account=self._set_current,
                )
                openings.label_games(conn)
                self._queue_analysis(conn, ids)
                return report
            finally:
                conn.close()
        except Exception as exc:  # keep the runner alive whatever happens
            log.exception("sync failed")
            return ingest.Report(errors={"sync": str(exc)})

    def resume(self, conn) -> list[int]:
        """At startup: accounts added from the web that never finished a sync
        (e.g. the container restarted mid-way through the first one) are
        synced again, and their analysis queued after, as if just added."""
        ids = [r["id"] for r in db.list_accounts(conn)
               if r["source"] == "web" and r["last_run"] is None]
        if ids:
            log.info("resuming first sync of accounts %s", ids)
            self.start(ids, analyze=True)
        return ids

    def _queue_analysis(self, conn, ids: list[int] | None) -> None:
        synced = {r["id"] for r in db.list_accounts(conn) if r["last_run"] is not None}
        with self._lock:
            due = self._analyze_after if ids is None else self._analyze_after & set(ids)
            # One whose sync failed stays pending until a sync of it works.
            due = due & synced
            self._analyze_after -= due
        years = self.cfg.analysis_since_years or None
        for account_id in sorted(due):
            job_id, _ = jobs.enqueue(conn, years=years, account_id=account_id, source="web")
            log.info("queued analysis job %d for new account %d", job_id, account_id)

    def _set_current(self, label: str) -> None:
        self.current = label
