"""Opening names from lichess-org/chess-openings (CC0), vendored in openings/.

A game gets the name of the deepest book position it reached, matched by
position rather than move order, so transpositions are named correctly.
chess.com's own opening names are inconsistent, so both sites use these.
"""

from __future__ import annotations

import csv
import io
import logging
import sqlite3
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import chess
import chess.pgn

from .analysis import fen_key

log = logging.getLogger(__name__)

DIR = Path(__file__).parent / "openings"
# Bump to relabel every game (new TSVs, matching change).
OPENINGS_VERSION = 1
# Openings are named within this many plies; later moves are never book.
MAX_PLY = 40


@dataclass(frozen=True)
class Opening:
    eco: str
    name: str
    ply: int  # book depth: plies played when the game left the named line

    @property
    def family(self) -> str:
        """'Sicilian Defense: Najdorf Variation' -> 'Sicilian Defense'."""
        return self.name.split(":")[0]


@cache
def book() -> dict[str, tuple[str, str]]:
    """fen_key -> (eco, name) for every named position."""
    table: dict[str, tuple[str, str]] = {}
    for path in sorted(DIR.glob("*.tsv")):
        with path.open(encoding="utf-8") as f:
            for row in csv.DictReader(f, delimiter="\t"):
                game = chess.pgn.read_game(io.StringIO(row["pgn"]))
                board = game.end().board()
                # Longer names in the TSVs are more specific; keep the first
                # one seen for a position, which is the canonical entry.
                table.setdefault(fen_key(board), (row["eco"], row["name"]))
    return table


def identify(moves: list[chess.Move]) -> Opening | None:
    table = book()
    board = chess.Board()
    found = None
    for ply, move in enumerate(moves[:MAX_PLY], start=1):
        board.push(move)
        hit = table.get(fen_key(board))
        if hit:
            found = Opening(hit[0], hit[1], ply)
    return found


def identify_pgn(pgn: str) -> Opening | None:
    game = chess.pgn.read_game(io.StringIO(pgn))
    if game is None:
        return None
    moves = []
    for move in game.mainline_moves():
        moves.append(move)
        if len(moves) >= MAX_PLY:
            break
    return identify(moves)


def label_games(conn: sqlite3.Connection, batch: int = 500) -> int:
    """Name the opening of every game not yet labelled under this version."""
    done = 0
    while True:
        rows = conn.execute(
            "SELECT id, pgn FROM games WHERE opening_version IS NOT ? LIMIT ?",
            (OPENINGS_VERSION, batch),
        ).fetchall()
        if not rows:
            break
        updates = []
        for r in rows:
            try:
                o = identify_pgn(r["pgn"])
            except Exception:  # a broken PGN shouldn't stop the rest
                log.exception("game %s: couldn't read opening", r["id"])
                o = None
            updates.append((
                o.eco if o else None, o.name if o else None,
                o.family if o else None, o.ply if o else None,
                OPENINGS_VERSION, r["id"],
            ))
        with conn:
            conn.executemany(
                "UPDATE games SET book_eco = ?, book_name = ?, book_family = ?, book_ply = ?, "
                "opening_version = ? WHERE id = ?",
                updates,
            )
        done += len(rows)
    return done
