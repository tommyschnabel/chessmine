"""Incremental game sync for every tracked account."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

import requests

from . import db
from .config import Config
from .sources import chesscom, lichess

log = logging.getLogger(__name__)

# lichess filters by creation time, so a long correspondence game created
# before the cursor but finished after it would be skipped. Re-fetching a few
# days back catches most of those; inserts dedupe the overlap.
LICHESS_LOOKBACK_MS = 3 * 24 * 3600 * 1000
COMMIT_EVERY = 200


def seed_accounts(conn: sqlite3.Connection, cfg: Config) -> None:
    db.seed_env_accounts(conn, cfg.accounts)


def sync_lichess(conn, session, cfg: Config, account: sqlite3.Row, **get_kwargs) -> int:
    cursor = db.get_cursor(conn, account["id"])
    since = max(int(cursor) - LICHESS_LOOKBACK_MS, 0) if cursor else None
    newest = int(cursor) if cursor else None
    added = 0
    for n, raw in enumerate(
        lichess.fetch_games(
            session,
            account["username"],
            since_ms=since,
            token=cfg.lichess_token_for(account["username"]),
            **get_kwargs,
        ),
        start=1,
    ):
        game = lichess.parse_game(raw, account["username"])
        if game and db.insert_game(conn, account["id"], game):
            added += 1
            # Commit before reading on: the stream can stall for longer than
            # other writers will wait for the lock (an unthrottled export is
            # about 20 games a second, and lichess may pause it).
            conn.commit()
        created = raw.get("createdAt")
        if created is not None and (newest is None or created > newest):
            newest = created
        # Games arrive oldest first, so a saved cursor is always safe to
        # resume from if the stream dies partway.
        if n % COMMIT_EVERY == 0 and newest is not None:
            db.set_cursor(conn, account["id"], str(newest))
            conn.commit()
    if newest is not None:
        db.set_cursor(conn, account["id"], str(newest))
    conn.commit()
    return added


def sync_chesscom(conn, session, cfg: Config, account: sqlite3.Row, **get_kwargs) -> int:
    cursor = db.get_cursor(conn, account["id"])
    archives = sorted(
        chesscom.fetch_archive_urls(session, account["username"], **get_kwargs),
        key=chesscom.archive_month,
    )
    added = 0
    for url in archives:
        month = chesscom.archive_month(url)
        # The cursor month is re-fetched: it may have been the current,
        # still-growing month last time.
        if cursor and month < cursor:
            continue
        for raw in chesscom.fetch_month(session, url, **get_kwargs):
            game = chesscom.parse_game(raw, account["username"])
            if game and db.insert_game(conn, account["id"], game):
                added += 1
        db.set_cursor(conn, account["id"], month)
        conn.commit()
    return added


SYNCERS = {"lichess": sync_lichess, "chesscom": sync_chesscom}


def backfill_lichess_judgments(conn: sqlite3.Connection, session, cfg: Config, **get_kwargs) -> int:
    """Fetch lichess's judgments for analyzed games ingested before they were stored."""
    rows = conn.execute(
        """
        SELECT g.id, g.site_game_id, a.username FROM games g
        JOIN accounts a ON a.id = g.account_id
        WHERE a.site = 'lichess' AND g.has_evals = 1 AND g.site_judgments IS NULL
        """
    ).fetchall()
    by_user: dict[str, dict[str, list[int]]] = {}
    for r in rows:
        by_user.setdefault(r["username"], {}).setdefault(r["site_game_id"], []).append(r["id"])
    updated = 0
    for username, games in by_user.items():
        for raw in lichess.fetch_games_by_ids(
            session, games, token=cfg.lichess_token_for(username), **get_kwargs
        ):
            judged = lichess.site_judgments(raw)
            if judged is None:
                continue
            for game_id in games.get(raw.get("id"), []):
                conn.execute("UPDATE games SET site_judgments = ? WHERE id = ?", (judged, game_id))
                updated += 1
            conn.commit()  # as in sync_lichess: don't hold the lock across the stream
    return updated


@dataclass
class Report:
    added: dict[str, int] = field(default_factory=dict)  # label -> new games
    errors: dict[str, str] = field(default_factory=dict)  # label -> message


def sync_all(
    conn: sqlite3.Connection,
    session: requests.Session,
    cfg: Config,
    *,
    account_ids: list[int] | None = None,
    on_account: Callable[[str], None] | None = None,
    **get_kwargs,
) -> Report:
    """Sync every account, or the given account ids.

    One account failing (renamed, closed, site down) doesn't stop the rest;
    its error is kept in sync_state for the web UI.
    """
    seed_accounts(conn, cfg)
    query, args = "SELECT * FROM accounts", []
    if account_ids is not None:
        query += f" WHERE id IN ({','.join('?' * len(account_ids))})"
        args.extend(account_ids)
    report = Report()
    for account in conn.execute(query + " ORDER BY id", args).fetchall():
        label = f"{account['site']}:{account['username']}"
        if on_account:
            on_account(label)
        try:
            added = SYNCERS[account["site"]](conn, session, cfg, account, **get_kwargs)
        except requests.RequestException as exc:
            conn.rollback()
            log.error("%s: sync failed: %s", label, exc)
            report.errors[label] = str(exc)
            db.record_error(conn, account["id"], str(exc))
            conn.commit()
            continue
        db.mark_synced(conn, account["id"])
        conn.commit()
        log.info("%s: %d new games", label, added)
        report.added[label] = added
    return report
