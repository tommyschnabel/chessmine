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
def entries() -> list[dict[str, str]]:
    """Every book row (eco, name, pgn), in file order."""
    rows: list[dict[str, str]] = []
    for path in sorted(DIR.glob("*.tsv")):
        with path.open(encoding="utf-8") as f:
            rows.extend(csv.DictReader(f, delimiter="\t"))
    return rows


def _moves(pgn: str) -> list[chess.Move]:
    return list(chess.pgn.read_game(io.StringIO(pgn)).mainline_moves())


@cache
def book() -> dict[str, tuple[str, str]]:
    """fen_key -> (eco, name) for every named position."""
    table: dict[str, tuple[str, str]] = {}
    for row in entries():
        board = chess.Board()
        for move in _moves(row["pgn"]):
            board.push(move)
        # Longer names in the TSVs are more specific; keep the first
        # one seen for a position, which is the canonical entry.
        table.setdefault(fen_key(board), (row["eco"], row["name"]))
    return table


@cache
def example(line: str) -> dict | None:
    """A book line to show for an opening name or family: its eco, name, pgn
    and moves. The shortest entry named exactly that, else the shortest
    variation of it ('Sicilian Defense' -> 1. e4 c5)."""
    exact = [r for r in entries() if r["name"] == line]
    rows = exact or [r for r in entries() if r["name"].startswith(line + ":")]
    if not rows:
        return None
    row = min(rows, key=lambda r: len(_moves(r["pgn"])))
    return {**row, "moves": _moves(row["pgn"])}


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


def identify_pgn(pgn: str, max_ply: int = MAX_PLY) -> Opening | None:
    """The opening of a game, or of its position after max_ply plies."""
    game = chess.pgn.read_game(io.StringIO(pgn))
    if game is None:
        return None
    moves = []
    for move in game.mainline_moves():
        if len(moves) >= min(max_ply, MAX_PLY):
            break
        moves.append(move)
    return identify(moves)


def name_positions(conn: sqlite3.Connection, rows: list[dict]) -> None:
    """Set rows' 'opening' to the opening their position (fen_key) is in.

    That's the last named book position on the way there, in one game
    that reached it (transpositions can differ; any one is fine).
    """
    for r in rows:
        g = conn.execute(
            "SELECT m.ply, g.pgn, g.book_name, g.book_ply FROM moves m"
            " JOIN games g ON g.id = m.game_id WHERE m.fen_key = ? LIMIT 1",
            (r["fen_key"],),
        ).fetchone()
        if g is None:
            r["opening"] = None
        elif g["book_ply"] is not None and g["book_ply"] <= g["ply"]:
            r["opening"] = g["book_name"]  # the game left the book before here
        else:
            try:
                o = identify_pgn(g["pgn"], max_ply=g["ply"])
            except Exception:  # a broken PGN shouldn't break the page
                log.exception("couldn't name the opening of position %s", r["fen_key"])
                o = None
            r["opening"] = o.name if o else None


def label_games(conn: sqlite3.Connection, batch: int = 500) -> int:
    """Name the opening of every game not yet labeled under this version."""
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
