"""Per-move context derived from stored data, no engine needed.

Filled in by analysis (and by reclassify for already-analysed games), so the
insight queries can slice mistakes by phase, piece and clock.
"""

from __future__ import annotations

import re

import chess

# Mistakes only "matter" if the game was still in the balance: you weren't
# already lost before the move, and you're not still clearly winning after.
DECISIVE_FLOOR = 10.0  # win% before the move
DECISIVE_CEILING = 90.0  # win% after the move
TIME_TROUBLE_SHARE = 0.10  # clock under 10% of the base time

PHASES = ("opening", "middlegame", "endgame")
PIECE_NAMES = {"P": "pawn", "N": "knight", "B": "bishop", "R": "rook", "Q": "queen", "K": "king"}

_TC_RE = re.compile(r"^(\d+)(?:\+\d+)?$")


def base_seconds(time_control: str | None) -> int | None:
    """'180+2' -> 180, '300' -> 300. Daily ('1/86400') and unknown -> None."""
    m = _TC_RE.match(time_control or "")
    return int(m.group(1)) if m else None


def phase(board: chess.Board, ply: int) -> str:
    """A simplified version of lichess's Divider.

    Endgame once at most 6 minor and major pieces are left. Before that it's
    the opening until ply 20, unless pieces have been traded down to 10 or a
    side has cleared its back rank (both mean the middlegame has started).
    """
    pieces = chess.popcount(
        board.occupied & ~board.pawns & ~board.kings
    )
    if pieces <= 6:
        return "endgame"
    if ply >= 20 or pieces <= 10:
        return "middlegame"
    white_back = chess.popcount(board.occupied_co[chess.WHITE] & chess.BB_RANK_1)
    black_back = chess.popcount(board.occupied_co[chess.BLACK] & chess.BB_RANK_8)
    if white_back < 4 or black_back < 4:
        return "middlegame"
    return "opening"


def board_from_key(key: str) -> chess.Board:
    return chess.Board(f"{key} 0 1")


def move_features(
    *,
    fen_key: str,
    move_uci: str,
    ply: int,
    clock: float | None,
    base: int | None,
    win_before: float,
    win_after: float,
    cls: str | None,
) -> dict:
    board = board_from_key(fen_key)
    piece = board.piece_at(chess.Move.from_uci(move_uci).from_square)
    return {
        "phase": phase(board, ply),
        "piece": piece.symbol().upper() if piece else None,
        "time_trouble": (
            None if clock is None or not base else int(clock < base * TIME_TROUBLE_SHARE)
        ),
        "decisive": int(
            cls in ("mistake", "blunder")
            and win_before >= DECISIVE_FLOOR
            and win_after <= DECISIVE_CEILING
        ),
    }
