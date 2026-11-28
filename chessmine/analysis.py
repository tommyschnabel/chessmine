"""Engine analysis of the tracked side's moves.

Each game is analysed once per *analysis key*. The key captures everything
that changes engine output: EVAL_LOGIC_VERSION and the search depth. A game
whose stored key matches the current one is never sent to the engine again.
To re-run the engine, bump EVAL_LOGIC_VERSION (when the evaluation code
changes) or change ANALYSIS_DEPTH.

Classification (inaccuracy/mistake/blunder) and accuracy are computed from the
stored evals. A change there only needs CLASSIFY_VERSION bumped: stored moves
are reclassified without the engine.

Engine evals are also cached per position (FEN without move counters, plus
the key), so a position reached in many games is searched once. Every
opening line is the obvious case.

The Stockfish build is recorded per game but isn't part of the key, so an
engine upgrade alone doesn't re-run thousands of games. Bump
EVAL_LOGIC_VERSION to force that.

Judgement rules follow lichess (lila's Advice and WinPercent/AccuracyPercent)
so numbers line up with what lichess shows.
"""

from __future__ import annotations

import fcntl
import io
import logging
import math
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Protocol

import chess
import chess.engine
import chess.pgn

from . import db, features

log = logging.getLogger(__name__)

# Bump when how positions are evaluated changes: every game is re-analysed.
EVAL_LOGIC_VERSION = 1
# Bump when classification/accuracy from stored evals changes: cheap, no engine.
CLASSIFY_VERSION = 2  # 2: phase/piece/time_trouble/decisive

CP_CEILING = 1000  # lila clamps centipawns here before computing win%

# Thresholds on the drop in winning chances (-1..1 scale), from lila's
# Advice. In win% points these are 5 / 10 / 15.
JUDGEMENTS = ((0.3, "blunder"), (0.2, "mistake"), (0.1, "inaccuracy"))


def analysis_key(depth: int) -> str:
    return f"e{EVAL_LOGIC_VERSION}-d{depth}"


def fen_key(board: chess.Board) -> str:
    """FEN minus move counters, so transpositions share a key.

    python-chess only includes an en passant square when a capture is legal,
    so it never splits otherwise-identical positions.
    """
    return " ".join(board.fen().split()[:4])


# --- evals and judgement maths ----------------------------------------------


@dataclass(frozen=True)
class Eval:
    cp: int | None  # White's side
    mate: int | None  # White's side; 0 = checkmate on the board (cp gives winner)
    best: str | None = None  # UCI
    pv: str | None = None  # space-separated UCI

    def pov_cp(self, color: chess.Color) -> int:
        if self.mate:  # forced mate, not yet on the board
            value = CP_CEILING if self.mate > 0 else -CP_CEILING
        else:
            value = max(-CP_CEILING, min(CP_CEILING, self.cp or 0))
        return value if color == chess.WHITE else -value

    def pov_mate(self, color: chess.Color) -> int:
        """+1 if color has (or has delivered) mate, -1 if being mated, else 0."""
        if self.mate is None:
            return 0
        sign = (1 if self.mate > 0 else -1) if self.mate else (1 if (self.cp or 0) > 0 else -1)
        return sign if color == chess.WHITE else -sign


def terminal_eval(board: chess.Board) -> Eval | None:
    if board.is_checkmate():
        return Eval(cp=-CP_CEILING if board.turn == chess.WHITE else CP_CEILING, mate=0)
    if board.is_stalemate() or board.is_insufficient_material():
        return Eval(cp=0, mate=None)
    return None


def winning_chances(cp: int) -> float:
    """-1..1, lila's sigmoid."""
    cp = max(-CP_CEILING, min(CP_CEILING, cp))
    return 2 / (1 + math.exp(-0.00368208 * cp)) - 1


def win_pct(cp: int) -> float:
    return 50 + 50 * winning_chances(cp)


def move_accuracy(win_before: float, win_after: float) -> float:
    """lila's AccuracyPercent for one move, 0..100."""
    if win_after >= win_before:
        return 100.0
    raw = 103.1668100711649 * math.exp(-0.04354415386753951 * (win_before - win_after))
    return max(0.0, min(100.0, raw - 3.166924740191411 + 1))


def classify(cp_before: int, mate_before: int, cp_after: int, mate_after: int) -> str | None:
    """Judge a move from mover-side evals, as lila's Advice does."""
    if mate_after < 0 and mate_before >= 0:
        # Walked into a forced mate. How bad depends on how lost it was already.
        if cp_before < -999:
            return "inaccuracy"
        if cp_before < -700:
            return "mistake"
        return "blunder"
    if mate_before > 0 and mate_after <= 0:
        # Let a forced mate slip.
        if cp_after > 999:
            return "inaccuracy"
        if cp_after > 700:
            return "mistake"
        return "blunder"
    if mate_before and mate_before == mate_after:
        return None  # mate either way; longer or shorter isn't judged
    drop = winning_chances(cp_before) - winning_chances(cp_after)
    for threshold, name in JUDGEMENTS:
        if drop >= threshold:
            return name
    return None


# --- engines -----------------------------------------------------------------


class Evaluator(Protocol):
    name: str

    def evaluate(self, board: chess.Board, game: object = None) -> Eval: ...

    def close(self) -> None: ...


class StockfishEvaluator:
    def __init__(self, path: str, depth: int, hash_mb: int = 64):
        self.engine = chess.engine.SimpleEngine.popen_uci(path)
        self.engine.configure({"Threads": 1, "Hash": hash_mb})
        self.limit = chess.engine.Limit(depth=depth)
        self.name = self.engine.id.get("name", "unknown engine")

    def evaluate(self, board: chess.Board, game: object = None) -> Eval:
        info = self.engine.analyse(board, self.limit, game=game)
        score = info["score"].white()
        pv = info.get("pv") or []
        return Eval(
            cp=score.score(),
            mate=score.mate(),
            best=pv[0].uci() if pv else None,
            pv=" ".join(m.uci() for m in pv[:10]) or None,
        )

    def close(self) -> None:
        try:
            self.engine.quit()
        except chess.engine.EngineError:
            pass


# --- position cache ----------------------------------------------------------


class PositionCache:
    """Eval cache: in-flight results in memory, everything else in SQLite.

    Worker threads read through their own connections. Only the main thread
    writes (with the game's moves), so a game's positions and its analysis row
    are committed together.
    """

    MAX_MEMORY = 200_000

    def __init__(self, db_path: str, eval_key: str, conn: sqlite3.Connection | None = None):
        self.db_path = db_path
        self.eval_key = eval_key
        self._shared_conn = conn  # for :memory: databases in tests
        self._mem: dict[str, Eval] = {}
        self._lock = threading.Lock()
        self._local = threading.local()

    def _conn(self) -> sqlite3.Connection:
        if self._shared_conn is not None:
            return self._shared_conn
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._local.conn = db.connect(self.db_path, migrate_schema=False)
        return conn

    def get(self, key: str) -> Eval | None:
        with self._lock:
            hit = self._mem.get(key)
            if hit is not None:
                return hit
            # The shared connection isn't safe to use outside the lock.
            if self._shared_conn is not None:
                return self._db_get(key)
        return self._db_get(key)

    def _db_get(self, key: str) -> Eval | None:
        row = self._conn().execute(
            "SELECT cp, mate, best_uci, pv FROM positions WHERE fen_key = ? AND eval_key = ?",
            (key, self.eval_key),
        ).fetchone()
        return Eval(row[0], row[1], row[2], row[3]) if row else None

    def put(self, key: str, ev: Eval) -> None:
        with self._lock:
            if len(self._mem) >= self.MAX_MEMORY:
                self._mem.clear()  # everything older is in SQLite by now
            self._mem[key] = ev


# --- per-game analysis -------------------------------------------------------


@dataclass
class GameResult:
    game_id: int
    moves: list[dict] = field(default_factory=list)
    new_positions: dict[str, Eval] = field(default_factory=dict)
    pgn_error: str | None = None


def judge(cp_before: int, mate_before: int, cp_after: int, mate_after: int) -> dict:
    win_before, win_after = win_pct(cp_before), win_pct(cp_after)
    return {
        "win_before": round(win_before, 2),
        "win_after": round(win_after, 2),
        "accuracy": round(move_accuracy(win_before, win_after), 2),
        "class": classify(cp_before, mate_before, cp_after, mate_after),
    }


def analyze_game(
    game_id: int,
    pgn: str,
    color_name: str,
    evaluator: Evaluator,
    cache: PositionCache,
    base: int | None = None,
) -> GameResult:
    result = GameResult(game_id)
    game = chess.pgn.read_game(io.StringIO(pgn))
    if game is None:
        result.pgn_error = "no game in PGN"
        return result
    if game.errors:
        result.pgn_error = str(game.errors[0])
    color = chess.WHITE if color_name == "white" else chess.BLACK
    board = game.board()

    def evaluate(b: chess.Board) -> Eval:
        if (ev := terminal_eval(b)) is not None:
            return ev
        key = fen_key(b)
        ev = result.new_positions.get(key) or cache.get(key)
        if ev is None:
            ev = evaluator.evaluate(b, game=game_id)
            cache.put(key, ev)
            result.new_positions[key] = ev
        return ev

    for node in game.mainline():
        move = node.move
        if board.turn != color:
            board.push(move)
            continue
        ply, key = board.ply(), fen_key(board)
        before = evaluate(board)
        san = board.san(move)
        best_san = None
        if before.best:
            best = chess.Move.from_uci(before.best)
            if board.is_legal(best):
                best_san = board.san(best)
        board.push(move)
        after = evaluate(board)
        cp_b, mate_b = before.pov_cp(color), before.pov_mate(color)
        cp_a, mate_a = after.pov_cp(color), after.pov_mate(color)
        move_row = {
            "ply": ply, "fen_key": key, "move_uci": move.uci(), "move_san": san,
            "best_uci": before.best, "best_san": best_san,
            "cp_before": cp_b, "mate_before": mate_b,
            "cp_after": cp_a, "mate_after": mate_a,
            "clock": node.clock(),
            **judge(cp_b, mate_b, cp_a, mate_a),
        }
        move_row.update(_features(move_row, base))
        result.moves.append(move_row)
    return result


def _features(m: dict, base: int | None) -> dict:
    return features.move_features(
        fen_key=m["fen_key"], move_uci=m["move_uci"], ply=m["ply"], clock=m["clock"],
        base=base, win_before=m["win_before"], win_after=m["win_after"], cls=m["class"],
    )


# --- storage -----------------------------------------------------------------

MOVE_COLUMNS = (
    "ply", "fen_key", "move_uci", "move_san", "best_uci", "best_san", "cp_before",
    "mate_before", "cp_after", "mate_after", "win_before", "win_after", "accuracy",
    "class", "clock", "phase", "piece", "time_trouble", "decisive",
)


def _summary(moves: list[dict]) -> dict:
    classes = [m["class"] for m in moves]
    return {
        "own_moves": len(moves),
        "accuracy": round(sum(m["accuracy"] for m in moves) / len(moves), 2) if moves else None,
        "inaccuracies": classes.count("inaccuracy"),
        "mistakes": classes.count("mistake"),
        "blunders": classes.count("blunder"),
    }


def save_result(
    conn: sqlite3.Connection, result: GameResult, eval_key: str, engine: str
) -> None:
    """Store a game's moves, new positions and analysis row in one transaction."""
    summary = _summary(result.moves)
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO positions (fen_key, eval_key, cp, mate, best_uci, pv) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(k, eval_key, e.cp, e.mate, e.best, e.pv) for k, e in result.new_positions.items()],
        )
        conn.execute("DELETE FROM moves WHERE game_id = ?", (result.game_id,))
        conn.executemany(
            f"INSERT INTO moves (game_id, {', '.join(MOVE_COLUMNS)}) "
            f"VALUES (?, {', '.join('?' * len(MOVE_COLUMNS))})",
            [(result.game_id, *(m[c] for c in MOVE_COLUMNS)) for m in result.moves],
        )
        conn.execute(
            """
            INSERT INTO game_analysis (
                game_id, eval_key, classify_version, engine, analyzed_at, own_moves,
                accuracy, inaccuracies, mistakes, blunders, pgn_error
            ) VALUES (?, ?, ?, ?, CAST(strftime('%s', 'now') AS INTEGER), ?, ?, ?, ?, ?, ?)
            ON CONFLICT (game_id) DO UPDATE SET
                eval_key = excluded.eval_key, classify_version = excluded.classify_version,
                engine = excluded.engine, analyzed_at = excluded.analyzed_at,
                own_moves = excluded.own_moves, accuracy = excluded.accuracy,
                inaccuracies = excluded.inaccuracies, mistakes = excluded.mistakes,
                blunders = excluded.blunders, pgn_error = excluded.pgn_error
            """,
            (
                result.game_id, eval_key, CLASSIFY_VERSION, engine, summary["own_moves"],
                summary["accuracy"], summary["inaccuracies"], summary["mistakes"],
                summary["blunders"], result.pgn_error,
            ),
        )


def reclassify(conn: sqlite3.Connection, eval_key: str) -> int:
    """Re-judge stored moves whose classification is out of date. No engine."""
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT game_id FROM game_analysis WHERE eval_key = ? AND classify_version != ?",
            (eval_key, CLASSIFY_VERSION),
        )
    ]
    for game_id in ids:
        (time_control,) = conn.execute(
            "SELECT time_control FROM games WHERE id = ?", (game_id,)
        ).fetchone()
        base = features.base_seconds(time_control)
        rows = conn.execute(
            "SELECT ply, fen_key, move_uci, clock, cp_before, mate_before, cp_after, mate_after "
            "FROM moves WHERE game_id = ? ORDER BY ply",
            (game_id,),
        ).fetchall()
        moves = []
        for r in rows:
            m = dict(r) | judge(r["cp_before"], r["mate_before"], r["cp_after"], r["mate_after"])
            m.update(_features(m, base))
            moves.append(m)
        summary = _summary(moves)
        with conn:
            conn.executemany(
                "UPDATE moves SET win_before = ?, win_after = ?, accuracy = ?, class = ?, "
                "phase = ?, piece = ?, time_trouble = ?, decisive = ? "
                "WHERE game_id = ? AND ply = ?",
                [(m["win_before"], m["win_after"], m["accuracy"], m["class"], m["phase"],
                  m["piece"], m["time_trouble"], m["decisive"], game_id, m["ply"])
                 for m in moves],
            )
            conn.execute(
                "UPDATE game_analysis SET classify_version = ?, accuracy = ?, "
                "inaccuracies = ?, mistakes = ?, blunders = ? WHERE game_id = ?",
                (CLASSIFY_VERSION, summary["accuracy"], summary["inaccuracies"],
                 summary["mistakes"], summary["blunders"], game_id),
            )
    return len(ids)


def _pending_query(
    select: str,
    eval_key: str,
    player: str | None,
    since: int | None,
    account_id: int | None = None,
    retry_failed: bool = True,
) -> tuple[str, list]:
    query = f"""
        SELECT {select} FROM games g
        JOIN accounts a ON a.id = g.account_id
        LEFT JOIN game_analysis ga ON ga.game_id = g.id
        WHERE (ga.game_id IS NULL OR ga.eval_key != ?)
    """
    args: list = [eval_key]
    if player:
        query += " AND a.player = ?"
        args.append(player)
    if since is not None:
        query += " AND g.played_at >= ?"
        args.append(since)
    if account_id is not None:
        query += " AND g.account_id = ?"
        args.append(account_id)
    if not retry_failed:
        query += " AND g.failed_key IS NOT ?"
        args.append(eval_key)
    return query, args


def pending_games(
    conn: sqlite3.Connection,
    eval_key: str,
    *,
    player: str | None = None,
    since: int | None = None,
    account_id: int | None = None,
    retry_failed: bool = True,
    limit: int | None = None,
) -> list[sqlite3.Row]:
    """Games never analysed, or analysed under different settings.

    Newest first, so any run works backwards from today and the games that
    matter most are done first. retry_failed=False leaves out games whose
    analysis already failed under these settings, so the hourly schedule
    doesn't retry a broken game forever; a job queued by hand still does.
    """
    query, args = _pending_query(
        "g.id, g.pgn, g.color, g.time_control", eval_key, player, since, account_id,
        retry_failed,
    )
    query += " ORDER BY g.played_at DESC, g.id DESC"
    if limit:
        query += " LIMIT ?"
        args.append(limit)
    return conn.execute(query, args).fetchall()


def count_pending(
    conn: sqlite3.Connection,
    eval_key: str,
    *,
    player: str | None = None,
    since: int | None = None,
    account_id: int | None = None,
    retry_failed: bool = True,
) -> int:
    query, args = _pending_query(
        "COUNT(*)", eval_key, player, since, account_id, retry_failed
    )
    return conn.execute(query, args).fetchone()[0]


def prune_positions(conn: sqlite3.Connection) -> int:
    """Drop cached evals for settings no game uses any more."""
    with conn:
        cur = conn.execute(
            "DELETE FROM positions WHERE eval_key NOT IN "
            "(SELECT DISTINCT eval_key FROM game_analysis)"
        )
    return cur.rowcount


# --- driver ------------------------------------------------------------------


class AnalysisRunning(Exception):
    pass


@contextmanager
def analysis_lock(db_path: str) -> Iterator[None]:
    """Only one analyser per database, or two runs would analyse the same games."""
    if db_path == ":memory:":
        yield
        return
    path = f"{db_path}.analyze.lock"
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AnalysisRunning(f"another analysis is running on {db_path}") from None
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@dataclass
class Report:
    analyzed: int = 0
    reclassified: int = 0
    failed: int = 0
    positions_searched: int = 0
    seconds: float = 0.0
    total: int = 0  # games pending when the run started
    cancelled: bool = False


def analyze(
    conn: sqlite3.Connection,
    db_path: str,
    *,
    depth: int,
    evaluator_factory: Callable[[], Evaluator],
    workers: int = 1,
    player: str | None = None,
    since: int | None = None,
    account_id: int | None = None,
    retry_failed: bool = True,
    limit: int | None = None,
    progress: Callable[[Report], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Report:
    """Analyse every pending game, newest first. Each game commits alone.

    should_stop is polled every couple of seconds. When it returns True,
    games not yet started are dropped and the ones in progress are finished
    and saved, so no completed engine work is thrown away.
    """
    started = time.monotonic()
    eval_key = analysis_key(depth)
    report = Report(reclassified=reclassify(conn, eval_key))
    games = pending_games(
        conn, eval_key, player=player, since=since, account_id=account_id,
        retry_failed=retry_failed, limit=limit,
    )
    report.total = len(games)
    if progress:
        progress(report)
    if not games:
        report.seconds = time.monotonic() - started
        return report

    cache = PositionCache(db_path, eval_key, conn if db_path == ":memory:" else None)
    local = threading.local()
    evaluators: list[Evaluator] = []
    evaluators_lock = threading.Lock()

    def evaluator() -> Evaluator:
        ev = getattr(local, "evaluator", None)
        if ev is None:
            ev = local.evaluator = evaluator_factory()
            with evaluators_lock:
                evaluators.append(ev)
        return ev

    def work(row: sqlite3.Row) -> tuple[GameResult, str]:
        base = features.base_seconds(row["time_control"])
        try:
            ev = evaluator()
            return analyze_game(row["id"], row["pgn"], row["color"], ev, cache, base), ev.name
        except chess.engine.EngineTerminatedError:
            # Engine died: start a fresh one and retry this game once.
            local.evaluator = None
            ev = evaluator()
            return analyze_game(row["id"], row["pgn"], row["color"], ev, cache, base), ev.name

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            todo = iter(games)
            in_flight: dict[Future, sqlite3.Row] = {}

            def top_up() -> None:
                # A bounded window keeps newest-first order and makes Ctrl-C quick.
                while len(in_flight) < workers * 2:
                    row = next(todo, None)
                    if row is None:
                        return
                    in_flight[pool.submit(work, row)] = row

            top_up()
            while in_flight:
                done, _ = wait(in_flight, timeout=2, return_when=FIRST_COMPLETED)
                for fut in done:
                    row = in_flight.pop(fut)
                    try:
                        result, engine = fut.result()
                    except Exception:
                        log.exception("game %s: analysis failed", row["id"])
                        report.failed += 1
                        with conn:
                            conn.execute("UPDATE games SET failed_key = ? WHERE id = ?",
                                         (eval_key, row["id"]))
                        continue
                    save_result(conn, result, eval_key, engine)
                    report.analyzed += 1
                    report.positions_searched += len(result.new_positions)
                    if progress:
                        progress(report)
                if not report.cancelled and should_stop and should_stop():
                    report.cancelled = True
                    log.info("cancel requested; finishing games already in progress")
                    for fut in list(in_flight):
                        if fut.cancel():  # not started yet
                            in_flight.pop(fut)
                if not report.cancelled:
                    top_up()
    finally:
        for ev in evaluators:
            ev.close()
    prune_positions(conn)
    report.seconds = time.monotonic() - started
    return report


# --- validation against lichess ---------------------------------------------


def _pgn_pov(score: chess.engine.PovScore, color: chess.Color) -> tuple[int, int]:
    pov = score.pov(color)
    if pov.is_mate():
        mate = pov.mate()
        return (CP_CEILING if mate > 0 else -CP_CEILING), (1 if mate > 0 else -1)
    return max(-CP_CEILING, min(CP_CEILING, pov.score())), 0


def classify_from_pgn_evals(pgn: str, color_name: str) -> dict[int, str | None]:
    """ply -> our rules applied to the [%eval]s lichess put in the PGN.

    The first move has no eval before it and is skipped.
    """
    game = chess.pgn.read_game(io.StringIO(pgn))
    color = chess.WHITE if color_name == "white" else chess.BLACK
    out: dict[int, str | None] = {}
    board = game.board()
    prev = None
    for node in game.mainline():
        after = node.eval()
        if board.turn == color and prev is not None and after is not None:
            out[board.ply()] = classify(*_pgn_pov(prev, color), *_pgn_pov(after, color))
        board.push(node.move)
        prev = after
    return out


@dataclass
class Validation:
    # (lichess's judgement, ours) -> count; "-" = no judgement
    rules: dict[tuple[str, str], int] = field(default_factory=dict)
    engine: dict[tuple[str, str], int] = field(default_factory=dict)
    games: int = 0


def validate(conn: sqlite3.Connection, eval_key: str) -> Validation:
    """Compare with lichess's own judgements on games lichess analysed.

    rules:  our classifier on lichess's evals. Tests the judgement rules alone.
    engine: our full analysis. Adds engine and depth differences.
    """
    import json

    result = Validation()
    rows = conn.execute(
        """
        SELECT g.id, g.pgn, g.color, g.site_judgements FROM games g
        JOIN game_analysis ga ON ga.game_id = g.id
        WHERE g.site_judgements IS NOT NULL AND ga.eval_key = ?
        """,
        (eval_key,),
    ).fetchall()
    for row in rows:
        result.games += 1
        theirs = {int(k): v for k, v in json.loads(row["site_judgements"]).items()}
        from_evals = classify_from_pgn_evals(row["pgn"], row["color"])
        ours = {m["ply"]: m["class"] for m in conn.execute(
            "SELECT ply, class FROM moves WHERE game_id = ?", (row["id"],))}
        for ply, cls in from_evals.items():
            pair = (theirs.get(ply) or "-", cls or "-")
            result.rules[pair] = result.rules.get(pair, 0) + 1
        for ply, cls in ours.items():
            if ply not in from_evals:
                continue  # same move set as the rules check
            pair = (theirs.get(ply) or "-", cls or "-")
            result.engine[pair] = result.engine.get(pair, 0) + 1
    return result
