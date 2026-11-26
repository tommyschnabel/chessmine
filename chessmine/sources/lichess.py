"""lichess game export: https://lichess.org/api#tag/Games/operation/apiGamesUser"""

from __future__ import annotations

import json
from collections.abc import Iterable
from collections.abc import Iterator

import requests

from .common import Game, get, post

EXPORT_URL = "https://lichess.org/api/games/user/{username}"
USER_URL = "https://lichess.org/api/user/{username}"
EXPORT_IDS_URL = "https://lichess.org/api/games/export/_ids"
EXPORT_IDS_MAX = 300

# Listing every standard perf type excludes variants (chess960, atomic, ...)
# server-side; parse_game also drops them in case one slips through.
PERF_TYPES = "ultraBullet,bullet,blitz,rapid,classical,correspondence"

# Finished statuses only. aborted/noStart games have no meaningful moves.
UNFINISHED = {"created", "started", "aborted", "noStart", "unknownFinish"}

TIME_CLASS = {
    "ultraBullet": "bullet",
    "bullet": "bullet",
    "blitz": "blitz",
    "rapid": "rapid",
    "classical": "classical",
    "correspondence": "daily",
}


def fetch_games(
    session: requests.Session,
    username: str,
    *,
    since_ms: int | None = None,
    token: str | None = None,
    **get_kwargs,
) -> Iterator[dict]:
    """Stream raw games oldest first, created at or after since_ms."""
    params = {
        "pgnInJson": "true",
        "opening": "true",
        "clocks": "true",
        "evals": "true",
        "sort": "dateAsc",
        "perfType": PERF_TYPES,
    }
    if since_ms is not None:
        params["since"] = str(since_ms)
    headers = {"Accept": "application/x-ndjson"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = get(
        session,
        EXPORT_URL.format(username=username),
        params=params,
        headers=headers,
        stream=True,
        **get_kwargs,
    )
    with resp:
        for line in resp.iter_lines():
            if line:
                yield json.loads(line)


def fetch_games_by_ids(
    session: requests.Session, ids: Iterable[str], *, token: str | None = None, **get_kwargs
) -> Iterator[dict]:
    """Raw games (with analysis) by id, in batches of EXPORT_IDS_MAX."""
    ids = list(ids)
    headers = {"Accept": "application/x-ndjson"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for i in range(0, len(ids), EXPORT_IDS_MAX):
        resp = post(
            session, EXPORT_IDS_URL,
            params={"evals": "true", "moves": "false", "pgnInJson": "false"},
            data=",".join(ids[i : i + EXPORT_IDS_MAX]),
            headers=headers, stream=True, **get_kwargs,
        )
        with resp:
            for line in resp.iter_lines():
                if line:
                    yield json.loads(line)


def site_judgements(raw: dict) -> str | None:
    """lichess's judgement per ply from the export's analysis array, as JSON.

    analysis[i] describes the move at ply i (half-moves played before it).
    """
    analysis = raw.get("analysis")
    if not analysis:
        return None
    judged = {
        str(ply): entry["judgment"]["name"].lower()
        for ply, entry in enumerate(analysis)
        if entry.get("judgment", {}).get("name", "").lower() in ("inaccuracy", "mistake", "blunder")
    }
    return json.dumps(judged, sort_keys=True)


def lookup_user(session: requests.Session, username: str, **get_kwargs) -> str | None:
    """Canonical username, or None if the account doesn't exist or is closed."""
    try:
        resp = get(session, USER_URL.format(username=username.lower()), **get_kwargs)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return None
        raise
    data = resp.json()
    if data.get("disabled"):
        return None
    return data.get("username") or username


def _player_name(side: dict) -> str | None:
    user = side.get("user") or {}
    if user.get("name"):
        return user["name"]
    if "aiLevel" in side:
        return f"Stockfish level {side['aiLevel']}"
    return None


def parse_game(raw: dict, username: str) -> Game | None:
    """Normalize one exported game, or None if it shouldn't be tracked."""
    if raw.get("variant", "standard") != "standard":
        return None
    if raw.get("status") in UNFINISHED or not raw.get("pgn"):
        return None

    players = raw.get("players", {})
    color = None
    for side in ("white", "black"):
        user = players.get(side, {}).get("user") or {}
        if username.lower() in (user.get("id", "").lower(), user.get("name", "").lower()):
            color = side
            break
    if color is None:
        return None
    opp_color = "black" if color == "white" else "white"

    winner = raw.get("winner")
    result = "draw" if winner is None else ("win" if winner == color else "loss")

    if clock := raw.get("clock"):
        time_control = f"{clock['initial']}+{clock['increment']}"
    elif days := raw.get("daysPerTurn"):
        time_control = f"1/{days * 86400}"
    else:
        time_control = None

    opening = raw.get("opening") or {}
    url = f"https://lichess.org/{raw['id']}"
    if color == "black":
        url += "/black"

    return Game(
        site_game_id=raw["id"],
        url=url,
        played_at=(raw.get("lastMoveAt") or raw["createdAt"]) // 1000,
        color=color,
        result=result,
        time_class=TIME_CLASS.get(raw.get("speed", ""), raw.get("speed", "unknown")),
        time_control=time_control,
        rated=bool(raw.get("rated")),
        player_rating=players[color].get("rating"),
        opponent=_player_name(players.get(opp_color, {})),
        opponent_rating=players.get(opp_color, {}).get("rating"),
        eco=opening.get("eco"),
        opening=opening.get("name"),
        pgn=raw["pgn"],
        has_evals="analysis" in raw,
        site_judgements=site_judgements(raw),
    )
