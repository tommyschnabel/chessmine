import chess
import pytest

from chessmine import analysis, db, features, insights, openings
from chessmine.config import Account

from .test_analysis import HANG_QUEEN, SHARED_OPENING, add, conn, make_game, run  # noqa: F401

# White hangs the queen a different way in the same position as HANG_QUEEN
# before move 3: 3. Qxf6?? gxf6 is a different wrong move from 3. Qh5??.
HANG_QUEEN_2 = """[Event "t"]
[Result "0-1"]

1. e4 e5 2. Qf3 Nf6 3. Qxf6 gxf6 0-1
"""


# --- features ---------------------------------------------------------------


def test_base_seconds():
    assert features.base_seconds("180+2") == 180
    assert features.base_seconds("300") == 300
    assert features.base_seconds("1/86400") is None
    assert features.base_seconds(None) is None


def test_phase():
    assert features.phase(chess.Board(), 0) == "opening"
    assert features.phase(chess.Board(), 20) == "middlegame"
    assert features.phase(chess.Board("4k3/8/8/8/8/8/8/R3K3 w - - 0 1"), 60) == "endgame"
    # Back rank cleared early: middlegame before ply 20.
    b = chess.Board("4k3/pppppppp/8/8/8/8/PPPPPPPP/4K3 w - - 0 1")
    assert features.phase(b, 4) == "endgame"


def test_move_features():
    key = analysis.fen_key(chess.Board())
    f = features.move_features(fen_key=key, move_uci="g1f3", ply=0, clock=10, base=180,
                               win_before=50, win_after=20, cls="blunder")
    assert f == {"phase": "opening", "piece": "N", "time_trouble": 1, "decisive": 1}
    f = features.move_features(fen_key=key, move_uci="e2e4", ply=0, clock=None, base=180,
                               win_before=5, win_after=1, cls="blunder")
    assert (f["time_trouble"], f["decisive"], f["piece"]) == (None, 0, "P")
    f = features.move_features(fen_key=key, move_uci="e2e4", ply=0, clock=100, base=None,
                               win_before=99, win_after=95, cls="mistake")
    assert (f["time_trouble"], f["decisive"]) == (None, 0)  # still clearly winning


# --- openings ---------------------------------------------------------------


def moves(uci):
    return [chess.Move.from_uci(m) for m in uci.split()]


def test_identify_names_deepest_book_position():
    o = openings.identify(moves("e2e4 c7c5 g1f3 d7d6 d2d4 c5d4 f3d4 g8f6 b1c3 a7a6"))
    assert (o.eco, o.name, o.family, o.ply) == (
        "B90", "Sicilian Defense: Najdorf Variation", "Sicilian Defense", 10)
    assert openings.identify(moves("d2d4 e7e5")).name == "Englund Gambit"
    assert openings.identify([]) is None


def test_identify_handles_transpositions():
    a = openings.identify(moves("g1f3 d7d5 d2d4"))
    b = openings.identify(moves("d2d4 d7d5 g1f3"))
    assert a.name == b.name


def test_label_games(conn):
    add(conn, make_game("g1", HANG_QUEEN), make_game("g2", "not a pgn"))
    conn.commit()
    assert openings.label_games(conn) == 2
    rows = dict(conn.execute("SELECT site_game_id, book_family FROM games").fetchall())
    assert rows["g1"] == "King's Pawn Game"  # : Napoleon Attack
    assert rows["g2"] is None
    assert openings.label_games(conn) == 0  # nothing left to do


# --- analysis fills the features --------------------------------------------


def test_analysis_and_reclassify_fill_features(conn, monkeypatch):
    add(conn, make_game("g1", HANG_QUEEN))
    run(conn, [])
    row = conn.execute("SELECT * FROM moves WHERE move_san = 'Qh5'").fetchone()
    assert (row["phase"], row["piece"], row["class"], row["decisive"]) == (
        "opening", "Q", "blunder", 1)
    conn.execute("UPDATE moves SET phase = NULL, piece = NULL")
    conn.execute("UPDATE game_analysis SET classify_version = 1")
    conn.commit()
    assert analysis.reclassify(conn, analysis.analysis_key(16)) == 1
    row = conn.execute("SELECT * FROM moves WHERE move_san = 'Qh5'").fetchone()
    assert (row["phase"], row["piece"]) == ("opening", "Q")


# --- insights ---------------------------------------------------------------


@pytest.fixture
def mined(conn):
    db.add_web_account(conn, Account("chesscom", "other"))
    add(conn, make_game("g1", HANG_QUEEN), make_game("g2", HANG_QUEEN),
        make_game("g3", HANG_QUEEN_2), make_game("g4", SHARED_OPENING))
    db.insert_game(conn, 2, make_game("x1", HANG_QUEEN))  # another account's
    conn.commit()
    run(conn, [])
    openings.label_games(conn)
    return conn


def test_repeats_find_same_move_in_same_position(mined):
    f = insights.Filter(accounts=(1,))
    rows = insights.repeats(mined, f)
    assert len(rows) == 1
    r = rows[0]
    assert (r["move_san"], r["games"], r["reached"], r["kind"]) == ("Qh5", 2, 4, "blunder")
    assert r["best_san"] and r["avg_loss"] > 30
    assert (r["won"], r["played"]) == (2, 2)  # fixture games are all wins
    # Named from the book up to this position, not the game's deeper line.
    assert r["opening"] and r["opening"].startswith("King's Pawn Game")
    mined.execute("UPDATE games SET result = 'loss' WHERE site_game_id = 'g1'")
    r = insights.repeats(mined, f)[0]
    assert (r["won"], r["played"]) == (1, 2)
    mined.execute("UPDATE games SET result = 'win' WHERE site_game_id = 'g1'")
    # Detected: when the second game with the mistake was analyzed, whatever
    # order the games were played in.
    def analyzed(gid, ts):
        mined.execute("UPDATE game_analysis SET analyzed_at = ? WHERE game_id ="
                      " (SELECT id FROM games WHERE site_game_id = ?)", (ts, gid))
    mined.execute("UPDATE games SET played_at = 1000 WHERE site_game_id = 'g1'")
    mined.execute("UPDATE games SET played_at = 2000 WHERE site_game_id = 'g2'")
    analyzed("g1", 9000)
    analyzed("g2", 5000)
    analyzed("g3", 1)  # analyzed first, but not this mistake
    assert insights.repeats(mined, f)[0]["detected"] == 9000
    # Every account together: the other account's game counts too.
    assert insights.repeats(mined, insights.Filter())[0]["games"] == 3
    assert insights.repeats(mined, f, min_games=3) == []


def test_trouble_spots_group_different_wrong_moves(mined):
    rows = insights.trouble_spots(mined, insights.Filter(accounts=(1,)))
    assert len(rows) == 1
    # The material-only fake engine also dislikes 3. Nc3 (it leaves e4 hanging).
    assert set(rows[0]["moves_played"].split(",")) == {"Qh5", "Qxf6", "Nc3"}
    assert (rows[0]["games"], rows[0]["reached"], rows[0]["won"]) == (4, 4, 4)
    mined.execute("UPDATE games SET result = 'draw' WHERE site_game_id IN ('g3', 'g4')")
    assert insights.trouble_spots(mined, insights.Filter(accounts=(1,)))[0]["won"] == 2


def test_position_detail(mined):
    key = insights.repeats(mined, insights.Filter(accounts=(1,)))[0]["fen_key"]
    p = insights.position(mined, insights.Filter(accounts=(1,)), key)
    assert {m["move_san"]: m["games"] for m in p["moves"]} == {"Qh5": 2, "Qxf6": 1, "Nc3": 1}
    assert len(p["games"]) == 4
    qh5 = next(m for m in p["moves"] if m["move_san"] == "Qh5")
    assert qh5["won"] + qh5["drawn"] + qh5["lost"] == 2
    assert qh5["win_after"] < 50

    # A move judged differently in different games shows its worst judgment,
    # not the alphabetically last one ("mistake" > "blunder").
    mined.execute("UPDATE moves SET class = 'mistake' WHERE rowid = (SELECT MIN(rowid) "
                  "FROM moves WHERE fen_key = ? AND move_san = 'Qh5')", (key,))
    p = insights.position(mined, insights.Filter(accounts=(1,)), key)
    classes = {m["move_san"]: m["class"] for m in p["moves"]}
    assert classes["Qh5"] == "blunder"


def test_openings_and_breakdown(mined):
    f = insights.Filter(accounts=(1,))
    rows = insights.openings(mined, f, min_games=1)
    assert [(r["line"], r["color"], r["games"]) for r in rows] == [("King's Pawn Game", "white", 4)]
    assert rows[0]["analyzed"] == 4 and rows[0]["bad_per_game"] > 0
    assert rows[0]["won"] + rows[0]["drawn"] + rows[0]["lost"] == 4
    assert insights.opening_variations(mined, f, "King's Pawn Game", "white")[0]["line"] == (
        "King's Pawn Game: Napoleon Attack")
    phases = {r["bucket"]: r for r in insights.breakdown(mined, f, "phase")}
    assert set(phases) == {"opening"}
    assert phases["opening"]["bad"] == 4
    pieces = {r["bucket"]: r for r in insights.breakdown(mined, f, "piece")}
    assert pieces["P"]["bad"] == 0 and pieces["P"]["bad_per_100"] == 0  # not NULL
    assert insights.breakdown(mined, insights.Filter(accounts=(1,), color="black"), "phase") == []


def test_summary_trend_and_game(mined):
    f = insights.Filter(accounts=(1,))
    s = insights.summary(mined, f)
    assert s["games"] == 4 and s["bad_per_game"] == pytest.approx(1.0)
    assert sum(r["games"] for r in insights.trend(mined, f)) == 4
    assert sum(r["won"] + r["drawn"] + r["lost"] for r in insights.trend(mined, f)) == 4
    g = insights.game(mined, 1)
    assert g["game"]["site_game_id"] == "g1" and 4 in g["moves"]
    assert insights.game(mined, 999) is None


def test_filters_inaccuracies_and_rated(mined):
    assert insights.summary(mined, insights.Filter(rated=True))["games"] == 5
    assert insights.summary(mined, insights.Filter(accounts=(1, 999)))["games"] == 4
    assert insights.summary(mined, insights.Filter(accounts=(999,)))["games"] == 0
    assert insights.summary(mined, insights.Filter(time_class="bullet"))["games"] == 0
    assert insights.summary(mined, insights.Filter(days=1))["games"] == 0  # played in 1970


def test_name_positions_stops_at_the_position(mined):
    # g1's opening is named after later moves; a position before them gets
    # the shorter line it was in at the time.
    g = mined.execute("SELECT book_name, book_ply FROM games WHERE site_game_id = 'g1'").fetchone()
    early = mined.execute("SELECT m.fen_key FROM moves m JOIN games g ON g.id = m.game_id"
                          " WHERE g.site_game_id = 'g1' AND m.ply < ? ORDER BY m.ply DESC LIMIT 1",
                          (g["book_ply"],)).fetchone()
    rows = [{"fen_key": early["fen_key"]}, {"fen_key": "no such position"}]
    openings.name_positions(mined, rows)
    assert rows[0]["opening"] and rows[0]["opening"] != g["book_name"]
    assert rows[1]["opening"] is None
