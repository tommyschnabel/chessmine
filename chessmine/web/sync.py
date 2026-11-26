"""Background sync for the web app: one sync at a time, extra requests queue."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

import requests

from .. import db, ingest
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
        self.running = False
        self.current: str | None = None
        self.last_report: ingest.Report | None = None
        self.finished_at: float | None = None

    def start(self, account_ids: list[int] | None = None) -> None:
        """Sync these accounts (None = all) now, or after the running sync."""
        with self._lock:
            self._queue.append(account_ids)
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
                return ingest.sync_all(
                    conn, self.session_factory(), self.cfg,
                    account_ids=ids, on_account=self._set_current,
                )
            finally:
                conn.close()
        except Exception as exc:  # keep the runner alive whatever happens
            log.exception("sync failed")
            return ingest.Report(errors={"sync": str(exc)})

    def _set_current(self, label: str) -> None:
        self.current = label
