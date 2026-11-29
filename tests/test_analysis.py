import chess
import pytest

from chessmine import analysis, db
from chessmine.analysis import Eval, classify, fen_key, move_accuracy, win_pct
from chessmine.config import Account
from chessmine.sources.common import Game

PIECE_CP = {chess.PAWN: 100, chess.KNIGHT: 300, chess.BISHOP: 300, chess.ROOK: 500,
            chess.QUEEN: 900, chess.KING: 0}


def material(board):
    return sum(PIECE_CP[p.piece_type] * (1 if p.color else -1)
               for p in board.piece_map().values())


class MaterialEvaluator:
    """Fake engine: material after the best immediate capture. Counts calls."""

    name = "material 1.0"

    def __init__(self, calls):
        self.calls = calls

    def evaluate(self, board, game=None):
        self.calls.append(fen_key(board))
        sign = 1 if board.turn == chess.WHITE else -1
        best, best_score = next(iter(board.legal_moves)), sign * material(board)
        for move in board.generate_legal_captures():
            board.push(move)
            score = sign * material(board)
            board.pop()
            if score > best_score:
                best, best_score = move, score
        return Eval(cp=sign * best_score, mate=None, best=best.uci(), pv=best.uci())

    def close(self):
        pass


# White hangs the queen: 3. Qh5?? Nxh5.
HANG_QUEEN = """[Event "t"]
[Result "0-1"]

1. e4 e5 2. Qf3 Nf6 3. Qh5 Nxh5 0-1
"""
# Same opening as HANG_QUEEN, different finish: positions after 1.e4 e5 2.Qf3 shared.
SHARED_OPENING = """[Event "t"]
[Result "1-0"]

1. e4 e5 2. Qf3 Nf6 3. Nc3 Nc6 1-0
"""
SCHOLARS_MATE = """[Event "t"]
[Result "1-0"]

1. e4 e5 2. Qh5 Nc6 3. Bc4 Nf6 4. Qxf7# 1-0
"""


def make_game(id, pgn, color="white"):
    return Game(site_game_id=id, url=f"https://x/{id}", played_at=int(id[-1]) if id[-1].isdigit() else 0,
                color=color, result="win", time_class="blitz", time_control="180+0", rated=True,
                player_rating=1500, opponent="o", opponent_rating=1500, eco=None, opening=None,
                pgn=pgn)


ACCT = 1


@pytest.fixture
def conn():
    conn = db.connect(":memory:")
    assert db.add_web_account(conn, Account("lichess", "me")) == ACCT
    return conn


def add(conn, *games):
    for g in games:
        db.insert_game(conn, ACCT, g)
    conn.commit()


def run(conn, calls, depth=16, **kw):
    return analysis.analyze(conn, ":memory:", depth=depth,
                            evaluator_factory=lambda: MaterialEvaluator(calls), **kw)


# --- judgment maths ---------------------------------------------------------


def test_win_pct_matches_lichess_curve():
    assert win_pct(0) == 50
    assert win_pct(5000) == win_pct(1000)  # clamped
    assert round(win_pct(100), 1) == 59.1
    assert round(win_pct(-300), 1) == 24.9


def test_move_accuracy():
    assert move_accuracy(60, 60) == 100
    assert move_accuracy(60, 70) == 100
    assert 0 <= move_accuracy(97, 3) < 5
    assert 70 < move_accuracy(60, 55) < 90


@pytest.mark.parametrize(
    "before,after,expected",
    [
        ((0, 0), (-30, 0), None),            # small slip
        ((0, 0), (-80, 0), "inaccuracy"),    # winning chances drop 0.15
        ((0, 0), (-140, 0), "mistake"),      # 0.25
        ((0, 0), (-250, 0), "blunder"),      # 0.43
        ((900, 0), (700, 0), None),          # still winning: sigmoid flattens
        ((0, 0), (-1000, -1), "blunder"),    # walked into mate
        ((-800, 0), (-1000, -1), "mistake"),
        ((-1000, 0), (-1000, -1), "inaccuracy"),
        ((1000, 1), (400, 0), "blunder"),    # let a mate slip
        ((1000, 1), (1000, 0), "inaccuracy"),
        ((1000, 1), (1000, 1), None),        # mate either way
        ((-1000, -1), (-1000, -1), None),
    ],
)
def test_classify(before, after, expected):
    assert classify(*before, *after) == expected


def test_eval_pov_and_terminal():
    assert Eval(cp=150, mate=None).pov_cp(chess.BLACK) == -150
    assert Eval(cp=None, mate=3).pov_cp(chess.WHITE) == 1000
    assert Eval(cp=None, mate=-2).pov_mate(chess.WHITE) == -1
    board = chess.Board()
    for san in ["f3", "e5", "g4", "Qh4#"]:
        board.push_san(san)
    mate = analysis.terminal_eval(board)
    assert mate.pov_mate(chess.BLACK) == 1 and mate.pov_cp(chess.BLACK) == 1000


def test_fen_key_ignores_move_counters():
    a = chess.Board()
    for san in ["Nf3", "Nf6", "Ng1", "Ng8"]:
        a.push_san(san)
    assert fen_key(a) == fen_key(chess.Board())


# --- analyzing games ---------------------------------------------------------


def test_analyze_game_judges_only_tracked_side(conn):
    add(conn, make_game("g1", HANG_QUEEN, color="white"))
    run(conn, [])
    rows = conn.execute("SELECT ply, move_san, best_san, class FROM moves ORDER BY ply").fetchall()
    assert [r["ply"] for r in rows] == [0, 2, 4]  # white's moves only
    assert rows[-1]["move_san"] == "Qh5" and rows[-1]["class"] == "blunder"
    summary = conn.execute("SELECT * FROM game_analysis").fetchone()
    assert (summary["own_moves"], summary["blunders"], summary["engine"]) == (3, 1, "material 1.0")
    assert summary["eval_key"] == analysis.analysis_key(16)


def test_black_side_and_terminal_mate_needs_no_engine(conn):
    add(conn, make_game("g1", SCHOLARS_MATE, color="white"))
    calls = []
    run(conn, calls)
    mate_move = conn.execute("SELECT * FROM moves WHERE move_san = 'Qxf7#'").fetchone()
    assert mate_move["mate_after"] == 1 and mate_move["class"] is None
    final = "r1bqkb1r/pppp1Qpp/2n2n2/4p3/2B1P3/8/PPPP1PPP/RNB1K1NR b KQkq -"
    assert final not in calls


def test_never_reanalyzes_unchanged_games(conn):
    add(conn, make_game("g1", HANG_QUEEN))
    calls = []
    first = run(conn, calls)
    assert first.analyzed == 1 and calls
    calls.clear()
    second = run(conn, calls)
    assert (second.analyzed, second.reclassified, calls) == (0, 0, [])

    add(conn, make_game("g2", SHARED_OPENING))  # only the new game is analyzed
    third = run(conn, calls)
    assert third.analyzed == 1


def test_position_cache_shares_openings_across_games(conn):
    add(conn, make_game("g1", HANG_QUEEN))
    calls = []
    run(conn, calls)
    add(conn, make_game("g2", SHARED_OPENING))
    calls.clear()
    run(conn, calls)
    # 1.e4 e5 2.Qf3 Nf6 positions are cached; only new positions are searched.
    assert len(calls) == len(set(calls))
    assert fen_key(chess.Board()) not in calls


def test_depth_change_reanalyzes_and_prunes_old_cache(conn):
    add(conn, make_game("g1", HANG_QUEEN))
    run(conn, [], depth=16)
    calls = []
    report = run(conn, calls, depth=18)
    assert report.analyzed == 1 and calls
    keys = {r[0] for r in conn.execute("SELECT DISTINCT eval_key FROM positions")}
    assert keys == {analysis.analysis_key(18)}
    assert conn.execute("SELECT COUNT(*) FROM moves").fetchone()[0] == 3  # replaced, not doubled


def test_eval_logic_bump_reanalyzes(conn, monkeypatch):
    add(conn, make_game("g1", HANG_QUEEN))
    run(conn, [])
    monkeypatch.setattr(analysis, "EVAL_LOGIC_VERSION", analysis.EVAL_LOGIC_VERSION + 1)
    calls = []
    assert run(conn, calls).analyzed == 1 and calls


def test_classify_bump_reclassifies_without_engine(conn, monkeypatch):
    add(conn, make_game("g1", HANG_QUEEN))
    run(conn, [])
    monkeypatch.setattr(analysis, "CLASSIFY_VERSION", analysis.CLASSIFY_VERSION + 1)
    monkeypatch.setattr(analysis, "JUDGMENTS", ((1.9, "blunder"),))  # stricter rules
    calls = []
    report = run(conn, calls)
    assert (report.analyzed, report.reclassified, calls) == (0, 1, [])
    row = conn.execute("SELECT classify_version, blunders FROM game_analysis").fetchone()
    assert tuple(row) == (analysis.CLASSIFY_VERSION, 0)
    assert run(conn, calls).reclassified == 0  # and only once


def test_newest_first_and_limit(conn):
    add(conn, make_game("g1", HANG_QUEEN), make_game("g2", SHARED_OPENING))
    run(conn, [], limit=1)
    analyzed = [r[0] for r in conn.execute(
        "SELECT g.site_game_id FROM game_analysis ga JOIN games g ON g.id = ga.game_id")]
    assert analyzed == ["g2"]


def test_failed_game_is_retried_next_run(conn):
    add(conn, make_game("g1", HANG_QUEEN))

    class Broken(MaterialEvaluator):
        def evaluate(self, board, game=None):
            raise RuntimeError("engine exploded")

    report = analysis.analyze(conn, ":memory:", depth=16, evaluator_factory=lambda: Broken([]))
    assert (report.analyzed, report.failed) == (0, 1)
    assert run(conn, []).analyzed == 1


def test_engine_crash_restarts_engine_and_retries(conn):
    add(conn, make_game("g1", HANG_QUEEN))
    made = []

    class DiesOnce(MaterialEvaluator):
        def evaluate(self, board, game=None):
            if len(made) == 1:
                raise chess.engine.EngineTerminatedError("gone")
            return super().evaluate(board, game)

    def factory():
        made.append(1)
        return DiesOnce([])

    assert analysis.analyze(conn, ":memory:", depth=16, evaluator_factory=factory).analyzed == 1
    assert len(made) == 2


def test_deleting_account_removes_analysis(conn):
    add(conn, make_game("g1", HANG_QUEEN))
    run(conn, [])
    db.delete_web_account(conn, ACCT)
    assert conn.execute("SELECT COUNT(*) FROM moves").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM game_analysis").fetchone()[0] == 0


def test_analysis_lock_blocks_second_run(tmp_path):
    path = str(tmp_path / "x.db")
    with analysis.analysis_lock(path):
        with pytest.raises(analysis.AnalysisRunning):
            with analysis.analysis_lock(path):
                pass
    with analysis.analysis_lock(path):  # released
        pass


def test_validate_rules_and_engine(conn):
    pgn = """[Event "t"]
[Result "0-1"]

1. e4 { [%eval 0.2] } 1... e5 { [%eval 0.2] } 2. Qf3 { [%eval 0.1] } 2... Nf6 { [%eval 0.1] }
3. Qh5 { [%eval -8.0] } 3... Nxh5 { [%eval -8.0] } 0-1
"""
    g = make_game("g1", pgn)
    db.insert_game(conn, ACCT, Game(**{**g.__dict__, "has_evals": True,
                                        "site_judgments": '{"4": "blunder"}'}))
    conn.commit()
    run(conn, [])
    v = analysis.validate(conn, analysis.analysis_key(16))
    assert v.games == 1
    # First move has no prior eval, so plies 2 and 4 are compared.
    assert v.rules == {("-", "-"): 1, ("blunder", "blunder"): 1}
    assert v.engine == {("-", "-"): 1, ("blunder", "blunder"): 1}


def test_stockfish_evaluator_matches_python_chess_api(monkeypatch):
    # The other tests use fake evaluators, so check the real one's calls
    # against python-chess's engine interface (no Stockfish needed).
    from unittest import mock

    engine = mock.create_autospec(chess.engine.SimpleEngine, instance=True)
    engine.id = {"name": "Stockfish 19"}
    engine.analyse.return_value = {
        "score": chess.engine.PovScore(chess.engine.Cp(35), chess.WHITE),
        "pv": [chess.Move.from_uci("e2e4"), chess.Move.from_uci("e7e5")],
    }
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", lambda path: engine)
    ev = analysis.StockfishEvaluator("stockfish", depth=8)
    assert ev.name == "Stockfish 19"
    assert ev.evaluate(chess.Board()) == analysis.Eval(cp=35, mate=None, best="e2e4", pv="e2e4 e7e5")
    ev.close()
    engine.quit.assert_called_once()
