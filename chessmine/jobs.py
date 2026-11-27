"""The analysis job queue (table analysis_jobs).

Jobs are queued by the web UI, the CLI and the worker's hourly schedule, and
run one at a time, oldest first, by the worker. Every job works through its
games newest first, so a fresh job always starts from today and goes back.
"""

from __future__ import annotations

import sqlite3
import time

from .analysis import Report

YEAR = 365.25 * 86400

# Scopes offered in the UI: label -> years back (None = all games).
WINDOWS = {"1y": 1, "2y": 2, "all": None}
ACTIVE = ("queued", "running")


def scope_for(years: int | None) -> str:
    if years is None:
        return "all games"
    return "last year" if years == 1 else f"last {years} years"


def since_for(years: int | None, now: float | None = None) -> int | None:
    if years is None:
        return None
    return int((now if now is not None else time.time()) - years * YEAR)


def enqueue(
    conn: sqlite3.Connection,
    *,
    years: int | None,
    player: str | None = None,
    account_id: int | None = None,
    source: str = "web",
    now: float | None = None,
) -> tuple[int, bool]:
    """Queue a job, unless an identical one is already waiting.

    Returns (job id, created). A scheduled job is also skipped while the same
    scope is running, so a long backfill doesn't pile up hourly duplicates.
    """
    scope = scope_for(years)
    statuses = ACTIVE if source == "schedule" else ("queued",)
    with conn:
        existing = conn.execute(
            f"""
            SELECT id FROM analysis_jobs
            WHERE status IN ({",".join("?" * len(statuses))})
              AND scope = ? AND player IS ? AND account_id IS ?
            ORDER BY id LIMIT 1
            """,
            (*statuses, scope, player, account_id),
        ).fetchone()
        if existing:
            return existing[0], False
        cur = conn.execute(
            "INSERT INTO analysis_jobs (scope, since, player, account_id, source) "
            "VALUES (?, ?, ?, ?, ?)",
            (scope, since_for(years, now), player, account_id, source),
        )
    return cur.lastrowid, True


def cancel(conn: sqlite3.Connection, job_id: int) -> str | None:
    """Drop a queued job, or ask a running one to stop. Returns its new state."""
    with conn:
        row = conn.execute("SELECT status FROM analysis_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        if row[0] == "queued":
            conn.execute(
                "UPDATE analysis_jobs SET status = 'cancelled', finished_at = ? WHERE id = ?",
                (int(time.time()), job_id),
            )
            return "cancelled"
        if row[0] == "running":
            conn.execute("UPDATE analysis_jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
            return "cancelling"
        return row[0]


def cancel_requested(conn: sqlite3.Connection, job_id: int) -> bool:
    row = conn.execute(
        "SELECT cancel_requested FROM analysis_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    return bool(row and row[0])


def claim_next(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """Mark the oldest queued job running and return it."""
    now = int(time.time())
    with conn:
        row = conn.execute(
            "SELECT * FROM analysis_jobs WHERE status = 'queued' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            """
            UPDATE analysis_jobs SET status = 'running', started_at = ?, updated_at = ?,
                done = 0, failed = 0, positions = 0, total = NULL
            WHERE id = ?
            """,
            (now, now, row["id"]),
        )
    return conn.execute("SELECT * FROM analysis_jobs WHERE id = ?", (row["id"],)).fetchone()


def unclaim(conn: sqlite3.Connection, job_id: int) -> None:
    """Put a job back at the front of the queue (e.g. the CLI holds the lock)."""
    with conn:
        conn.execute(
            "UPDATE analysis_jobs SET status = 'queued', started_at = NULL WHERE id = ?",
            (job_id,),
        )


def record_progress(conn: sqlite3.Connection, job_id: int, report: Report) -> None:
    with conn:
        conn.execute(
            """
            UPDATE analysis_jobs SET total = ?, done = ?, failed = ?, positions = ?, updated_at = ?
            WHERE id = ?
            """,
            (report.total, report.analyzed, report.failed, report.positions_searched,
             int(time.time()), job_id),
        )


def finish(
    conn: sqlite3.Connection, job_id: int, report: Report | None, error: str | None = None
) -> None:
    if report is not None:
        record_progress(conn, job_id, report)
    if error:
        status = "failed"
    elif report is not None and report.cancelled:
        status = "cancelled"
    else:
        status = "done"
    with conn:
        conn.execute(
            "UPDATE analysis_jobs SET status = ?, error = ?, finished_at = ? WHERE id = ?",
            (status, error, int(time.time()), job_id),
        )


def recover(conn: sqlite3.Connection) -> int:
    """At startup: jobs left 'running' by a dead process go back in the queue
    (they pick up where they left off, as finished games are already saved),
    unless someone had asked them to stop."""
    now = int(time.time())
    with conn:
        conn.execute(
            """
            UPDATE analysis_jobs SET status = 'cancelled', finished_at = ?
            WHERE status = 'running' AND cancel_requested = 1
            """,
            (now,),
        )
        cur = conn.execute(
            "UPDATE analysis_jobs SET status = 'queued', started_at = NULL WHERE status = 'running'"
        )
    return cur.rowcount


# Job listings carry the account's name, for display; NULL if deleted since.
_LIST = """
    SELECT j.*, a.site AS account_site, a.username AS account_username
    FROM analysis_jobs j LEFT JOIN accounts a ON a.id = j.account_id
"""


def running(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        f"{_LIST} WHERE j.status = 'running' ORDER BY j.id LIMIT 1"
    ).fetchone()


def queued(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(f"{_LIST} WHERE j.status = 'queued' ORDER BY j.id").fetchall()


def recent(conn: sqlite3.Connection, limit: int = 10) -> list[sqlite3.Row]:
    return conn.execute(
        f"""
        {_LIST} WHERE j.status NOT IN ('queued', 'running')
        ORDER BY j.finished_at DESC, j.id DESC LIMIT ?
        """,
        (limit,),
    ).fetchall()


def who(job) -> str:
    """'AliceChess (lichess)', 'carol' or 'everyone'."""
    if job["account_id"] is not None:
        if job["account_username"]:
            site = "chess.com" if job["account_site"] == "chesscom" else job["account_site"]
            return f"{job['account_username']} ({site})"
        return "deleted account"
    return job["player"] or "everyone"


def rate_and_eta(job: sqlite3.Row, now: float | None = None) -> tuple[float | None, float | None]:
    """Games per minute and seconds left, from the job's own progress."""
    if not job["started_at"] or not job["done"]:
        return None, None
    elapsed = max((job["updated_at"] or now or time.time()) - job["started_at"], 1)
    per_sec = job["done"] / elapsed
    left = max((job["total"] or 0) - job["done"] - job["failed"], 0)
    return per_sec * 60, left / per_sec
