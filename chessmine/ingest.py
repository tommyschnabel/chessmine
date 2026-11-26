"""Incremental game sync for every tracked account."""

from __future__ import annotations

import logging
import sqlite3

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
    for account in cfg.accounts:
        db.upsert_account(conn, account)
    conn.commit()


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


def sync_all(
    conn: sqlite3.Connection,
    session: requests.Session,
    cfg: Config,
    *,
    player: str | None = None,
    **get_kwargs,
) -> dict[str, int]:
    """Sync every account (optionally one player's). Returns new games per account.

    One account failing (renamed, closed, site down) doesn't stop the rest.
    """
    seed_accounts(conn, cfg)
    query = "SELECT * FROM accounts"
    args: tuple = ()
    if player:
        query += " WHERE player = ?"
        args = (player,)
    results: dict[str, int] = {}
    for account in conn.execute(query + " ORDER BY id", args).fetchall():
        label = f"{account['site']}:{account['username']}"
        try:
            added = SYNCERS[account["site"]](conn, session, cfg, account, **get_kwargs)
        except requests.RequestException as exc:
            conn.rollback()
            log.error("%s: sync failed: %s", label, exc)
            continue
        log.info("%s: %d new games", label, added)
        results[label] = added
    return results
