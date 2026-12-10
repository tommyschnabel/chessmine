from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from chessmine import analysis, db, insights, openings
from chessmine.config import Account, load
from chessmine.web.app import create_app
from chessmine.web.charts import bar_chart, line_chart
from chessmine.web.pages import month_points, move_no
from chessmine.web.sync import SyncRunner

from .test_analysis import HANG_QUEEN, SHARED_OPENING, MaterialEvaluator, make_game
from .test_insights import HANG_QUEEN_2


@pytest.fixture
def client(tmp_path):
    cfg = load({"CHESS_DB_PATH": str(tmp_path / "p.db")})
    conn = db.connect(cfg.db_path)
    acct = db.add_web_account(conn, Account("lichess", "me"))
    db.add_web_account(conn, Account("chesscom", "other"))
    for g in (make_game("g1", HANG_QUEEN), make_game("g2", HANG_QUEEN),
              make_game("g3", HANG_QUEEN_2), make_game("g4", SHARED_OPENING)):
        db.insert_game(conn, acct, g)
    conn.commit()
    analysis.analyze(conn, cfg.db_path, depth=cfg.analysis_depth,
                     evaluator_factory=lambda: MaterialEvaluator([]))
    openings.label_games(conn)
    runner = SyncRunner(cfg, lambda: None, spawn=lambda fn: None)
    client = TestClient(create_app(cfg, runner=runner))
    client.conn = conn
    return client


def repeat_fen(client):
    return insights.repeats(client.conn, insights.Filter())[0]["fen_key"]


def test_overview(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "games analyzed" in r.text and "Qh5" in r.text
    assert "<svg" not in r.text or "Not enough data" in r.text  # one month only: no line
    # Filters narrow everything; filter params survive into the nav links.
    r = client.get("/?color=black&tc=blitz")
    assert "No analyzed games match" in r.text
    assert 'href="/repeats?tc=blitz&amp;color=black"' in r.text
    assert 'name="account"' in r.text  # two accounts: account checkboxes shown
    assert 'localStorage.setItem(STORE' in r.text  # filter bar remembers itself


def test_overview_best_and_worst_openings(client, monkeypatch):
    def fake(n):
        return [{"line": f"Line {i}", "color": "white", "games": 10, "analyzed": 10, "won": 5,
                 "drawn": 0, "lost": 5, "exit_win": 10.0 * i} for i in range(n)]

    def sections(text):
        best = text.split("come out of best")[1].split("</section>")[0]
        worst = text.split("come out of worst")[1].split("Where it goes wrong")[0]
        return best, worst

    monkeypatch.setattr(insights, "openings", lambda conn, f, min_games: fake(12))
    best, worst = sections(client.get("/").text)
    assert "sort=exit_best" in client.get("/").text
    assert best.index("Line 11") < best.index("Line 7") and "Line 6" not in best
    assert worst.index("Line 0") < worst.index("Line 4") and "Line 5" not in worst
    # Few openings: split between the two lists, none shown twice.
    monkeypatch.setattr(insights, "openings", lambda conn, f, min_games: fake(3))
    best, worst = sections(client.get("/").text)
    assert "Line 2" in best and "Line 0" in worst and "Line 1" in worst
    assert "Line 0" not in best and "Line 2" not in worst


def test_account_checkboxes(client):
    r = client.get("/?account=2")  # only the account with no games
    assert "No analyzed games match" in r.text
    assert 'type="checkbox" name="account" value="2" data-name="other" checked' in r.text
    assert '<summary title="None checked means every account">other</summary>' in r.text
    r = client.get("/?account=1&account=2&color=white")
    assert "games analyzed" in r.text
    assert 'href="/repeats?account=1&amp;account=2&amp;color=white"' in r.text
    assert client.get("/?account=x").status_code == 200  # junk means every account


def test_repeats_tabs(client):
    r = client.get("/repeats")
    assert r.status_code == 200 and "Qh5" in r.text and "2 / 2" in r.text  # won / played
    assert ">Detected <button type=\"button\" class=\"info\"" in r.text
    r = client.get("/repeats?tab=spots")
    assert "Qxf6" in r.text
    assert "Nothing here" in client.get("/repeats?tab=repertoire").text
    assert "Nothing here" in client.get("/repeats?min_games=3").text
    assert client.get("/repeats?tab=bogus").status_code == 200


def test_position_page(client):
    fen = repeat_fen(client)
    r = client.get(f"/position?fen={quote(fen)}")
    assert r.status_code == 200
    assert "White to move" in r.text and "<svg" in r.text
    assert "Qh5" in r.text and "Qxf6" in r.text and "/games/" in r.text
    r = client.get(f"/position?fen={quote(fen)}&move=b1c3")
    assert 'class="clickable selected"' in r.text
    assert client.get("/position?fen=nonsense").status_code == 400
    empty = "8/8/8/8/8/8/8/K6k w - -"
    assert client.get(f"/position?fen={quote(empty)}").status_code == 404


def test_openings_pages(client):
    r = client.get("/openings")
    assert r.status_code == 200 and "King&#39;s Pawn Game" in r.text
    assert ">W / D / L</a>" in r.text and "Games won / drawn / lost" in r.text
    assert client.get("/openings?sort=exit").status_code == 200
    r = client.get("/openings/line", params={"family": "King's Pawn Game", "color": "white"})
    assert r.status_code == 200 and "Napoleon Attack" in r.text and "Qh5" in r.text
    assert client.get("/openings/line?family=x&color=red").status_code == 400


def test_opening_board(client):
    assert openings.example("Sicilian Defense")["pgn"] == "1. e4 c5"
    assert openings.example("Sicilian Defense: Najdorf Variation")["name"].endswith("Najdorf Variation")
    assert openings.example("Nonexistent Opening") is None
    # Each opening row can expand to its book position, loaded on first click.
    r = client.get("/openings")
    assert 'data-expand="op-1"' in r.text and 'id="op-1" class="expand-row" hidden' in r.text
    assert "/openings/board?line=King" in r.text
    r = client.get("/openings/board", params={"line": "Sicilian Defense", "color": "black"})
    assert r.status_code == 200 and "<svg" in r.text and "1. e4 c5" in r.text
    assert "from black's side" in r.text
    r = client.get("/openings/board", params={"line": "Nonexistent Opening"})
    assert "No book position" in r.text and "<svg" not in r.text


def test_patterns(client):
    r = client.get("/patterns")
    assert r.status_code == 200
    assert "By phase" in r.text and "queen" in r.text and 'class="bar"' in r.text
    assert ">W / D / L <button" in r.text and "data-tip=\"Games won / drawn / lost\"" in r.text


def test_game_page(client):
    r = client.get("/games/1")
    assert r.status_code == 200
    assert 'class="mv cur blunder"' in r.text  # opens on the first mistake
    assert "You played <strong>Qh5</strong>" in r.text
    r = client.get("/games/1?pos=0")
    assert 'class="mv cur' in r.text and "You played <strong>e4</strong>" in r.text
    assert client.get("/games/1?pos=999").status_code == 200  # clamped to the end
    assert client.get("/games/999").status_code == 404


def test_chart_helpers():
    assert "Not enough data" in line_chart([("a", 1)])
    svg = line_chart([("2025-01", 80.0), ("2025-02", None), ("2025-03", 90.0)])
    assert svg.count('class="dot"') == 2 and 'data-tip="2025-03: 90.0"' in svg
    svg = line_chart(month_points(
        [{"month": "2025-01", "games": 7, "a": 80.0}, {"month": "2025-02", "games": 9, "a": 90.0}],
        lambda t: t["a"], lambda v: f"{v:.1f}%"))
    assert 'data-tip="Feb 2025: 90.0% · 9 games"' in svg and "<title>" not in svg
    svg = bar_chart([("pawn", 10.0, "10 per 100"), ("queen", 20.0, "<b>")])
    assert svg.count('class="bar"') == 2 and "&lt;b&gt;" in svg
    assert (move_no(0), move_no(5)) == ("1.", "3…")
