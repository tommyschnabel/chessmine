"""Read-only queries over analyzed games: what goes wrong, where, and how often.

Every query takes a Filter, so the CLI report and each web page slice the
data the same way. Win% loss is always from the player's side, in points
(0-100), as lichess shows it.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field, replace

from . import analysis
from .openings import name_positions

DAY = 86400
BAD = ("mistake", "blunder")
ALL_BAD = ("inaccuracy", "mistake", "blunder")
# A repeat cheaper than this, early in the game, is an opening choice the
# engine dislikes rather than a slip.
REPERTOIRE_MAX_LOSS = 15.0
REPERTOIRE_MAX_PLY = 16


@dataclass(frozen=True)
class Filter:
    accounts: tuple[int, ...] = ()  # accounts.id; empty means every account
    time_class: str | None = None
    color: str | None = None  # white | black
    days: int | None = None  # only games from the last N days
    opening: str | None = None  # book family, e.g. "Sicilian Defense"
    rated: bool = False  # rated games only
    decisive: bool = False  # only mistakes made while the game was in the balance
    classes: tuple[str, ...] = BAD  # what counts as a mistake
    eval_key: str = field(default_factory=lambda: analysis.analysis_key(16))

    def games_where(self, now: float | None = None) -> tuple[str, list]:
        """WHERE clause over games g JOIN accounts a."""
        clauses, args = ["1"], []
        if self.accounts:
            clauses.append(f"a.id IN ({','.join('?' * len(self.accounts))})")
            args.extend(self.accounts)
        for column, value in (
            ("g.time_class", self.time_class), ("g.color", self.color),
            ("g.book_family", self.opening),
        ):
            if value:
                clauses.append(f"{column} = ?")
                args.append(value)
        if self.days:
            clauses.append("g.played_at >= ?")
            args.append(int((now or time.time()) - self.days * DAY))
        if self.rated:
            clauses.append("g.rated = 1")
        return " AND ".join(clauses), args

    def analyzed_where(self) -> tuple[str, list]:
        """games_where plus: analyzed under the current settings (needs ga)."""
        where, args = self.games_where()
        return f"{where} AND ga.eval_key = ?", [*args, self.eval_key]

    def bad_where(self) -> tuple[str, list]:
        """Predicate on moves m: this move counts as a mistake."""
        clause = f"m.class IN ({','.join('?' * len(self.classes))})"
        if self.decisive:
            clause += " AND m.decisive = 1"
        return clause, list(self.classes)


ANALYZED = """
    FROM games g
    JOIN accounts a ON a.id = g.account_id
    JOIN game_analysis ga ON ga.game_id = g.id
"""


def _rows(conn, sql, args) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args)]


# --- overview ---------------------------------------------------------------


def summary(conn: sqlite3.Connection, f: Filter) -> dict:
    where, args = f.analyzed_where()
    bad, bad_args = f.bad_where()
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS games,
               AVG(ga.accuracy) AS accuracy,
               AVG(ga.blunders) AS blunders,
               AVG(ga.mistakes) AS mistakes,
               AVG(ga.inaccuracies) AS inaccuracies,
               AVG(CASE g.result WHEN 'win' THEN 1.0 WHEN 'draw' THEN 0.5 ELSE 0 END) AS score,
               SUM(g.result = 'win') AS won, SUM(g.result = 'draw') AS drawn, SUM(g.result = 'loss') AS lost,
               AVG((SELECT COUNT(*) FROM moves m WHERE m.game_id = g.id AND {bad})) AS bad_per_game
        {ANALYZED} WHERE {where}
        """,
        [*bad_args, *args],
    ).fetchone()
    return dict(row)


def trend(conn: sqlite3.Connection, f: Filter) -> list[dict]:
    """Per month: games, accuracy, mistakes per game, score, wins / draws / losses."""
    where, args = f.analyzed_where()
    bad, bad_args = f.bad_where()
    return _rows(
        conn,
        f"""
        SELECT strftime('%Y-%m', g.played_at, 'unixepoch') AS month,
               COUNT(*) AS games,
               AVG(ga.accuracy) AS accuracy,
               AVG(ga.blunders) AS blunders,
               AVG((SELECT COUNT(*) FROM moves m WHERE m.game_id = g.id AND {bad})) AS bad_per_game,
               AVG(CASE g.result WHEN 'win' THEN 1.0 WHEN 'draw' THEN 0.5 ELSE 0 END) AS score,
               SUM(g.result = 'win') AS won, SUM(g.result = 'draw') AS drawn, SUM(g.result = 'loss') AS lost
        {ANALYZED} WHERE {where}
        GROUP BY month ORDER BY month
        """,
        [*bad_args, *args],
    )


# --- repeats ----------------------------------------------------------------


def repeats(
    conn: sqlite3.Connection, f: Filter, *, min_games: int = 2, limit: int = 100
) -> list[dict]:
    """The same wrong move in the same position, in min_games+ games.

    Ranked by total win% thrown away. 'games' counts games where the move
    was judged a mistake; 'played' is every game where you played it here
    and 'won' how many of those you won. 'reached' is how many of your
    games got to the position at all. 'detected' is when analysis found the
    repeat: the analyzed_at of the min_games-th game (in analysis order) it
    was a mistake in.
    kind is 'repertoire' for cheap early
    repeats (an opening choice) and 'blunder' otherwise.
    """
    where, args = f.analyzed_where()
    bad, bad_args = f.bad_where()
    rows = _rows(
        conn,
        f"""
        WITH scope AS (SELECT g.id, g.result, ga.analyzed_at {ANALYZED} WHERE {where}),
        bad AS (
            SELECT m.fen_key, m.move_uci,
                   MAX(m.move_san) AS move_san,
                   COUNT(DISTINCT m.game_id) AS games,
                   AVG(m.win_before - m.win_after) AS avg_loss,
                   SUM(m.win_before - m.win_after) AS total_loss,
                   MIN(m.ply) AS ply,
                   MAX(m.class = 'blunder') AS any_blunder
            FROM moves m JOIN scope s ON s.id = m.game_id
            WHERE {bad}
            GROUP BY m.fen_key, m.move_uci
            HAVING games >= ?
        )
        SELECT b.*,
               (SELECT COUNT(DISTINCT m2.game_id) FROM moves m2 JOIN scope s2 ON s2.id = m2.game_id
                 WHERE m2.fen_key = b.fen_key) AS reached,
               (SELECT COUNT(DISTINCT m2.game_id) FROM moves m2 JOIN scope s2 ON s2.id = m2.game_id
                 WHERE m2.fen_key = b.fen_key AND m2.move_uci = b.move_uci) AS played,
               (SELECT COUNT(DISTINCT m2.game_id) FROM moves m2 JOIN scope s2 ON s2.id = m2.game_id
                 WHERE m2.fen_key = b.fen_key AND m2.move_uci = b.move_uci
                   AND s2.result = 'win') AS won,
               (SELECT s4.analyzed_at FROM scope s4 WHERE s4.id IN (
                   SELECT m4.game_id FROM moves m4 WHERE m4.fen_key = b.fen_key
                     AND m4.move_uci = b.move_uci AND {bad.replace('m.', 'm4.')})
                 ORDER BY s4.analyzed_at LIMIT 1 OFFSET ? - 1) AS detected,
               (SELECT m3.best_san FROM moves m3 WHERE m3.fen_key = b.fen_key
                 AND m3.move_uci = b.move_uci AND m3.best_san IS NOT NULL LIMIT 1) AS best_san,
               (SELECT m3.best_uci FROM moves m3 WHERE m3.fen_key = b.fen_key
                 AND m3.move_uci = b.move_uci AND m3.best_uci IS NOT NULL LIMIT 1) AS best_uci
        FROM bad b
        ORDER BY b.total_loss DESC
        LIMIT ?
        """,
        [*args, *bad_args, min_games, *bad_args, min_games, limit],
    )
    name_positions(conn, rows)
    for r in rows:
        r["kind"] = (
            "repertoire"
            if r["avg_loss"] < REPERTOIRE_MAX_LOSS and r["ply"] < REPERTOIRE_MAX_PLY
            else "blunder"
        )
    return rows


def trouble_spots(
    conn: sqlite3.Connection, f: Filter, *, min_games: int = 2, limit: int = 100
) -> list[dict]:
    """Positions you went wrong in, in min_games+ games, whatever the move.
    'reached' is every game that got here, 'won' how many of those you won.
    'opening' names the opening the position is in."""
    where, args = f.analyzed_where()
    bad, bad_args = f.bad_where()
    rows = _rows(
        conn,
        f"""
        WITH scope AS (SELECT g.id, g.result {ANALYZED} WHERE {where})
        SELECT m.fen_key,
               COUNT(DISTINCT m.game_id) AS games,
               COUNT(DISTINCT m.move_uci) AS distinct_moves,
               GROUP_CONCAT(DISTINCT m.move_san) AS moves_played,
               SUM(m.win_before - m.win_after) AS total_loss,
               AVG(m.win_before - m.win_after) AS avg_loss,
               MIN(m.ply) AS ply,
               (SELECT COUNT(DISTINCT m2.game_id) FROM moves m2 JOIN scope s2 ON s2.id = m2.game_id
                 WHERE m2.fen_key = m.fen_key) AS reached,
               (SELECT COUNT(DISTINCT m2.game_id) FROM moves m2 JOIN scope s2 ON s2.id = m2.game_id
                 WHERE m2.fen_key = m.fen_key AND s2.result = 'win') AS won,
               MAX(m.best_san) AS best_san
        FROM moves m JOIN scope s ON s.id = m.game_id
        WHERE {bad}
        GROUP BY m.fen_key
        HAVING games >= ? AND distinct_moves >= 2
        ORDER BY total_loss DESC
        LIMIT ?
        """,
        [*args, *bad_args, min_games, limit],
    )
    name_positions(conn, rows)
    return rows


def position(conn: sqlite3.Connection, f: Filter, fen_key: str) -> dict:
    """Everything about one position: what you played there and how it went."""
    where, args = f.analyzed_where()
    moves = _rows(
        conn,
        f"""
        SELECT m.move_uci, m.move_san, COUNT(*) AS games,
               AVG(m.win_before - m.win_after) AS avg_loss,
               AVG(m.win_after) AS win_after,
               -- The worst judgment it got (it can vary a little by game).
               CASE MAX(CASE m.class WHEN 'blunder' THEN 3 WHEN 'mistake' THEN 2
                                     WHEN 'inaccuracy' THEN 1 ELSE 0 END)
                 WHEN 3 THEN 'blunder' WHEN 2 THEN 'mistake' WHEN 1 THEN 'inaccuracy'
               END AS class,
               MAX(m.best_san) AS best_san, MAX(m.best_uci) AS best_uci,
               SUM(g.result = 'win') AS won, SUM(g.result = 'draw') AS drawn,
               SUM(g.result = 'loss') AS lost
        FROM moves m JOIN games g ON g.id = m.game_id
        JOIN accounts a ON a.id = g.account_id
        JOIN game_analysis ga ON ga.game_id = g.id
        WHERE m.fen_key = ? AND {where}
        GROUP BY m.move_uci ORDER BY games DESC
        """,
        [fen_key, *args],
    )
    games = _rows(
        conn,
        f"""
        SELECT g.id, g.url, g.played_at, g.result, g.time_class, g.opponent, g.color,
               g.book_name, a.site, m.ply, m.move_san, m.class, m.win_before, m.win_after
        FROM moves m JOIN games g ON g.id = m.game_id
        JOIN accounts a ON a.id = g.account_id
        JOIN game_analysis ga ON ga.game_id = g.id
        WHERE m.fen_key = ? AND {where}
        ORDER BY g.played_at DESC LIMIT 200
        """,
        [fen_key, *args],
    )
    return {"moves": moves, "games": games}


# --- openings ---------------------------------------------------------------


def openings(
    conn: sqlite3.Connection, f: Filter, *, by: str = "family", min_games: int = 3
) -> list[dict]:
    """Per opening (family or full name) and color: results and mistake rate.

    Score covers every game in the opening; accuracy and mistakes only the
    analyzed ones. exit_win is your average win% after your last move of the
    opening phase: below 50, you tend to come out of the opening worse.
    """
    column = {"family": "g.book_family", "name": "g.book_name"}[by]
    where, args = f.games_where()
    bad, bad_args = f.bad_where()
    return _rows(
        conn,
        f"""
        SELECT {column} AS line, g.color,
               MIN(g.book_eco) AS eco,
               COUNT(*) AS games,
               AVG(CASE g.result WHEN 'win' THEN 1.0 WHEN 'draw' THEN 0.5 ELSE 0 END) AS score,
               SUM(g.result = 'win') AS won, SUM(g.result = 'draw') AS drawn, SUM(g.result = 'loss') AS lost,
               COUNT(ga.game_id) AS analyzed,
               AVG(ga.accuracy) AS accuracy,
               AVG(CASE WHEN ga.game_id IS NULL THEN NULL ELSE
                   (SELECT COUNT(*) FROM moves m WHERE m.game_id = g.id AND {bad}) END)
                 AS bad_per_game,
               AVG(CASE WHEN ga.game_id IS NULL THEN NULL ELSE
                   (SELECT COUNT(*) FROM moves m WHERE m.game_id = g.id AND {bad}
                     AND m.phase = 'opening') END) AS opening_bad_per_game,
               AVG(CASE WHEN ga.game_id IS NULL THEN NULL ELSE
                   (SELECT m.win_after FROM moves m WHERE m.game_id = g.id
                     AND m.phase = 'opening' ORDER BY m.ply DESC LIMIT 1) END) AS exit_win
        FROM games g
        JOIN accounts a ON a.id = g.account_id
        LEFT JOIN game_analysis ga ON ga.game_id = g.id AND ga.eval_key = ?
        WHERE {where} AND {column} IS NOT NULL
        GROUP BY line, g.color
        HAVING games >= ?
        ORDER BY games DESC
        """,
        [*bad_args, *bad_args, f.eval_key, *args, min_games],
    )


def opening_variations(conn: sqlite3.Connection, f: Filter, family: str, color: str) -> list[dict]:
    """The named lines within one family, for drill-down."""
    sub = replace(f, color=color)
    rows = openings(conn, sub, by="name", min_games=1)
    return [r for r in rows if r["line"] == family or r["line"].startswith(family + ":")]


# --- where mistakes happen --------------------------------------------------


def breakdown(conn: sqlite3.Connection, f: Filter, dimension: str) -> list[dict]:
    """Mistake rate per 100 of your moves, split by one dimension."""
    column = {
        "phase": "m.phase",
        "piece": "m.piece",
        "time_trouble": "m.time_trouble",
        "time_class": "g.time_class",
        "color": "g.color",
    }[dimension]
    where, args = f.analyzed_where()
    bad, bad_args = f.bad_where()
    return _rows(
        conn,
        f"""
        SELECT {column} AS bucket,
               COUNT(*) AS moves,
               SUM(CASE WHEN {bad} THEN 1 ELSE 0 END) AS bad,
               100.0 * SUM(CASE WHEN {bad} THEN 1 ELSE 0 END) / COUNT(*) AS bad_per_100,
               SUM(CASE WHEN m.class = 'blunder' THEN 1 ELSE 0 END) AS blunders,
               AVG(m.accuracy) AS accuracy,
               SUM(CASE WHEN {bad} THEN m.win_before - m.win_after ELSE 0 END) AS loss
        FROM moves m JOIN games g ON g.id = m.game_id
        JOIN accounts a ON a.id = g.account_id
        JOIN game_analysis ga ON ga.game_id = g.id
        WHERE {where} AND {column} IS NOT NULL
        GROUP BY bucket ORDER BY bucket
        """,
        [*bad_args, *bad_args, *bad_args, *args],
    )


# --- one game ---------------------------------------------------------------


def game(conn: sqlite3.Connection, game_id: int) -> dict | None:
    row = conn.execute(
        """
        SELECT g.*, a.site, a.username, ga.accuracy, ga.blunders, ga.mistakes,
               ga.inaccuracies, ga.eval_key
        FROM games g JOIN accounts a ON a.id = g.account_id
        LEFT JOIN game_analysis ga ON ga.game_id = g.id
        WHERE g.id = ?
        """,
        (game_id,),
    ).fetchone()
    if row is None:
        return None
    moves = _rows(conn, "SELECT * FROM moves WHERE game_id = ? ORDER BY ply", (game_id,))
    return {"game": dict(row), "moves": {m["ply"]: m for m in moves}}
