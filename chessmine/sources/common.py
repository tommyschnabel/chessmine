"""Shared game model and HTTP helper for the site clients."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

import requests

log = logging.getLogger(__name__)

USER_AGENT = "chessmine/0.1 (self-hosted personal game analysis)"


@dataclass(frozen=True)
class Game:
    """One game from the tracked account's point of view."""

    site_game_id: str
    url: str
    played_at: int  # unix seconds, game end
    color: str  # 'white' | 'black'
    result: str  # 'win' | 'loss' | 'draw'
    time_class: str  # bullet | blitz | rapid | classical | daily
    time_control: str | None
    rated: bool
    player_rating: int | None
    opponent: str | None
    opponent_rating: int | None
    eco: str | None
    opening: str | None
    pgn: str
    has_evals: bool = False
    # lichess's own move judgements, JSON {"<ply>": "blunder"|"mistake"|"inaccuracy"}
    site_judgements: str | None = None


def new_session() -> requests.Session:
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    return session


def get(session: requests.Session, url: str, **kwargs) -> requests.Response:
    """GET with backoff on 429 and 5xx; see request()."""
    return request(session, "GET", url, **kwargs)


def post(session: requests.Session, url: str, **kwargs) -> requests.Response:
    return request(session, "POST", url, **kwargs)


def request(
    session: requests.Session,
    method: str,
    url: str,
    *,
    params: dict | None = None,
    headers: dict | None = None,
    data: str | None = None,
    stream: bool = False,
    max_tries: int = 5,
    sleep: Callable[[float], None] = time.sleep,
) -> requests.Response:
    """Request with backoff on 429 and 5xx.

    lichess asks clients to wait a full minute after a 429.
    """
    for attempt in range(max_tries):
        kwargs = {"params": params, "headers": headers, "stream": stream, "timeout": 60}
        if method == "GET":
            resp = session.get(url, **kwargs)
        else:
            resp = session.post(url, data=data, **kwargs)
        retryable = resp.status_code == 429 or resp.status_code >= 500
        if retryable and attempt < max_tries - 1:
            if resp.status_code == 429:
                wait = float(resp.headers.get("Retry-After") or 60)
            else:
                wait = 5.0 * 2**attempt
            log.warning("%s returned %s, retrying in %.0fs", url, resp.status_code, wait)
            resp.close()
            sleep(wait)
            continue
        resp.raise_for_status()
        return resp
    raise AssertionError("unreachable")


_HEADER_RE = re.compile(r'^\[(\w+)\s+"(.*)"\]\s*$', re.MULTILINE)


def pgn_headers(pgn: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in _HEADER_RE.finditer(pgn)}


STARTING_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


def standard_start(headers: dict[str, str]) -> bool:
    """False for games set up from another position (odds games, custom
    positions): not the chess we're mining, and some aren't positions an
    engine will even load."""
    fen = headers.get("FEN")
    return fen is None or fen.split()[:4] == STARTING_FEN.split()[:4]
