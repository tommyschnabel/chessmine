"""Configuration from environment variables.

CHESS_ACCOUNTS   Comma (or newline) separated accounts to track, each
                 ``site:username``. ``site`` is ``lichess`` or ``chesscom``
                 (aliases: ``li``, ``chess.com``, ``cc``). Accounts can also be
                 added from the web UI.
                 e.g. ``lichess:carol,chesscom:carol_cc``

LICHESS_TOKENS   Optional per-account lichess personal API tokens,
                 ``username:token`` pairs separated by commas. A token raises
                 the export rate limit and is needed for study export.

LICHESS_TOKEN    Optional fallback token for lichess accounts that have no
                 entry in LICHESS_TOKENS.

CHESS_DB_PATH    SQLite database path (default ``data/chess.db``).

STOCKFISH_PATH   Stockfish binary (default ``stockfish`` on PATH).
ANALYSIS_DEPTH   Search depth per position (default 16). Changing it
                 re-analyzes every game, since results would differ.
ANALYSIS_WORKERS Engine processes run in parallel (default: half the CPUs).
ANALYSIS_HASH_MB Hash table per engine process in MB (default 64).
ANALYSIS_SINCE_YEARS  The worker's scheduled runs only analyze games from
                 the last N years (default 0 = all games). Runs started from
                 the web UI pick their own window.

AUTH_HEADER      Optional request header carrying the signed-in user, set by
                 an authenticating reverse proxy (e.g. ``Remote-User``).
                 Unset: there is no login and every visitor can do
                 everything. Set: a request without it is anonymous and can
                 browse, sync, queue analysis and add accounts (rate
                 limited), but not delete accounts or cancel analysis. The proxy must strip or overwrite the header
                 on requests it hasn't authenticated.
LOGIN_URL        Optional sign-in page the Sign in link sends visitors to.
                 ``{return_to}`` in it becomes the URL-encoded address of the
                 page they came from, e.g.
                 ``https://auth.example.com/?rd={return_to}``. Unset: the
                 link goes to /login, which only redirects back, for a proxy
                 that requires sign-in on that path.
ANON_ADDS_PER_HOUR  With AUTH_HEADER set: account additions allowed per hour
                 from all anonymous visitors together (default 2, 0 = none).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

SITE_ALIASES = {
    "lichess": "lichess",
    "li": "lichess",
    "lichess.org": "lichess",
    "chesscom": "chesscom",
    "chess.com": "chesscom",
    "cc": "chesscom",
}


@dataclass(frozen=True)
class Account:
    site: str
    username: str


def parse_accounts(raw: str) -> list[Account]:
    accounts: list[Account] = []
    seen: set[tuple[str, str]] = set()
    for entry in raw.replace("\n", ",").split(","):
        entry = entry.strip()
        if not entry:
            continue
        site_raw, sep, username = entry.partition(":")
        username = username.strip()
        if not sep or not username or "@" in username:
            raise ValueError(f"bad CHESS_ACCOUNTS entry {entry!r}: expected site:username")
        site = SITE_ALIASES.get(site_raw.strip().lower())
        if site is None:
            raise ValueError(
                f"bad CHESS_ACCOUNTS entry {entry!r}: unknown site {site_raw.strip()!r}"
            )
        key = (site, username.lower())
        if key in seen:
            continue
        seen.add(key)
        accounts.append(Account(site, username))
    return accounts


def parse_tokens(raw: str) -> dict[str, str]:
    tokens: dict[str, str] = {}
    for entry in raw.replace("\n", ",").split(","):
        entry = entry.strip()
        if not entry:
            continue
        username, sep, token = entry.partition(":")
        if not sep or not username.strip() or not token.strip():
            # Don't echo the entry: it holds a secret.
            raise ValueError("bad LICHESS_TOKENS entry: expected username:token")
        tokens[username.strip().lower()] = token.strip()
    return tokens


def _int(env: Mapping[str, str], name: str, default: int, minimum: int = 1) -> int:
    raw = env.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


@dataclass
class Config:
    db_path: str = "data/chess.db"
    accounts: list[Account] = field(default_factory=list)
    lichess_tokens: dict[str, str] = field(default_factory=dict)
    default_lichess_token: str | None = None
    stockfish_path: str = "stockfish"
    analysis_depth: int = 16
    analysis_workers: int = max(1, (os.cpu_count() or 2) // 2)
    analysis_hash_mb: int = 64
    analysis_since_years: int = 0  # 0 = all games
    auth_header: str | None = None  # None = no login; everyone is trusted
    anon_adds_per_hour: int = 2
    login_url: str | None = None

    def lichess_token_for(self, username: str) -> str | None:
        return self.lichess_tokens.get(username.lower(), self.default_lichess_token)


def load(env: Mapping[str, str] = os.environ) -> Config:
    return Config(
        db_path=env.get("CHESS_DB_PATH") or "data/chess.db",
        accounts=parse_accounts(env.get("CHESS_ACCOUNTS", "")),
        lichess_tokens=parse_tokens(env.get("LICHESS_TOKENS", "")),
        default_lichess_token=env.get("LICHESS_TOKEN") or None,
        stockfish_path=env.get("STOCKFISH_PATH") or "stockfish",
        analysis_depth=_int(env, "ANALYSIS_DEPTH", 16),
        analysis_workers=_int(env, "ANALYSIS_WORKERS", max(1, (os.cpu_count() or 2) // 2)),
        analysis_hash_mb=_int(env, "ANALYSIS_HASH_MB", 64),
        analysis_since_years=_int(env, "ANALYSIS_SINCE_YEARS", 0, minimum=0),
        auth_header=(env.get("AUTH_HEADER") or "").strip() or None,
        anon_adds_per_hour=_int(env, "ANON_ADDS_PER_HOUR", 2, minimum=0),
        login_url=(env.get("LOGIN_URL") or "").strip() or None,
    )
