"""chess.com published-data API: https://www.chess.com/news/view/published-data-api

Games come in monthly archives. Only finished games are listed, and the
current month's archive keeps growing, so it is re-fetched on every sync.
"""

from __future__ import annotations

from datetime import datetime, timezone

import requests

from .common import Game, get, pgn_headers, standard_start

ARCHIVES_URL = "https://api.chess.com/pub/player/{username}/games/archives"
# Lowercase only: mixed-case usernames 404 on the published-data API.
PLAYER_URL = "https://api.chess.com/pub/player/{username}"

# Per-side "result" codes. "win" is a win; these are draws; everything else
# (checkmated, resigned, timeout, abandoned, lose, ...) is a loss.
DRAW_RESULTS = {
    "agreed",
    "repetition",
    "stalemate",
    "insufficient",
    "50move",
    "timevsinsufficient",
}


def lookup_user(session: requests.Session, username: str, **get_kwargs) -> str | None:
    """Display-case username (from the profile URL), or None if it doesn't exist."""
    try:
        resp = get(session, PLAYER_URL.format(username=username.lower()), **get_kwargs)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code in (404, 410):
            return None
        raise
    data = resp.json()
    if data.get("status", "").startswith("closed"):
        return None
    profile = data.get("url") or ""
    if "/member/" in profile:
        return profile.rstrip("/").rsplit("/", 1)[-1]
    return data.get("username") or username


def fetch_archive_urls(session: requests.Session, username: str, **get_kwargs) -> list[str]:
    resp = get(session, ARCHIVES_URL.format(username=username.lower()), **get_kwargs)
    return resp.json().get("archives", [])


def fetch_month(session: requests.Session, archive_url: str, **get_kwargs) -> list[dict]:
    resp = get(session, archive_url, **get_kwargs)
    return resp.json().get("games", [])


def archive_month(archive_url: str) -> str:
    """'https://api.chess.com/pub/player/x/games/2024/03' -> '2024/03'."""
    year, month = archive_url.rstrip("/").split("/")[-2:]
    return f"{year}/{month}"


def _opening_from_url(eco_url: str | None) -> str | None:
    if not eco_url or "/openings/" not in eco_url:
        return None
    return eco_url.rstrip("/").rsplit("/", 1)[-1].replace("-", " ")


def parse_game(raw: dict, username: str) -> Game | None:
    if raw.get("rules", "chess") != "chess" or not raw.get("pgn"):
        return None
    if raw.get("white", {}).get("username", "").lower() == username.lower():
        color, opp_color = "white", "black"
    elif raw.get("black", {}).get("username", "").lower() == username.lower():
        color, opp_color = "black", "white"
    else:
        return None
    me, opp = raw[color], raw[opp_color]

    code = me.get("result")
    result = "win" if code == "win" else "draw" if code in DRAW_RESULTS else "loss"

    headers = pgn_headers(raw["pgn"])
    if not standard_start(headers):
        return None
    url = raw["url"]
    return Game(
        site_game_id=raw.get("uuid") or url,
        url=url,
        played_at=int(raw.get("end_time") or _header_time(headers)),
        color=color,
        result=result,
        time_class=raw.get("time_class", "unknown"),
        time_control=raw.get("time_control"),
        rated=bool(raw.get("rated")),
        player_rating=me.get("rating"),
        opponent=opp.get("username"),
        opponent_rating=opp.get("rating"),
        eco=headers.get("ECO"),
        opening=_opening_from_url(raw.get("eco") or headers.get("ECOUrl")),
        pgn=raw["pgn"],
        has_evals=False,
    )


def _header_time(headers: dict[str, str]) -> int:
    stamp = f"{headers.get('EndDate', headers.get('UTCDate', '1970.01.01'))} " \
            f"{headers.get('EndTime', headers.get('UTCTime', '00:00:00'))}"
    return int(
        datetime.strptime(stamp, "%Y.%m.%d %H:%M:%S")
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )
