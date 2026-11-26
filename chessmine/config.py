"""Configuration from environment variables.

CHESS_ACCOUNTS   Comma (or newline) separated accounts to track, each
                 ``site:username[@player]``. ``site`` is ``lichess`` or
                 ``chesscom`` (aliases: ``li``, ``chess.com``, ``cc``).
                 ``player`` groups accounts belonging to one person so their
                 mistakes are mined together across sites; it defaults to the
                 username.
                 e.g. ``lichess:carol@carol,chesscom:carol_cc@carol,lichess:friend``

LICHESS_TOKENS   Optional per-account lichess personal API tokens,
                 ``username:token`` pairs separated by commas. A token raises
                 the export rate limit and is needed for study export.

LICHESS_TOKEN    Optional fallback token for lichess accounts that have no
                 entry in LICHESS_TOKENS.

CHESS_DB_PATH    SQLite database path (default ``data/chess.db``).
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
    player: str


def parse_accounts(raw: str) -> list[Account]:
    accounts: list[Account] = []
    seen: set[tuple[str, str]] = set()
    for entry in raw.replace("\n", ",").split(","):
        entry = entry.strip()
        if not entry:
            continue
        spec, _, player = entry.partition("@")
        site_raw, sep, username = spec.partition(":")
        username = username.strip()
        if not sep or not username:
            raise ValueError(
                f"bad CHESS_ACCOUNTS entry {entry!r}: expected site:username[@player]"
            )
        site = SITE_ALIASES.get(site_raw.strip().lower())
        if site is None:
            raise ValueError(
                f"bad CHESS_ACCOUNTS entry {entry!r}: unknown site {site_raw.strip()!r}"
            )
        key = (site, username.lower())
        if key in seen:
            continue
        seen.add(key)
        accounts.append(Account(site, username, player.strip() or username))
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


@dataclass
class Config:
    db_path: str = "data/chess.db"
    accounts: list[Account] = field(default_factory=list)
    lichess_tokens: dict[str, str] = field(default_factory=dict)
    default_lichess_token: str | None = None

    def lichess_token_for(self, username: str) -> str | None:
        return self.lichess_tokens.get(username.lower(), self.default_lichess_token)


def load(env: Mapping[str, str] = os.environ) -> Config:
    return Config(
        db_path=env.get("CHESS_DB_PATH") or "data/chess.db",
        accounts=parse_accounts(env.get("CHESS_ACCOUNTS", "")),
        lichess_tokens=parse_tokens(env.get("LICHESS_TOKENS", "")),
        default_lichess_token=env.get("LICHESS_TOKEN") or None,
    )
