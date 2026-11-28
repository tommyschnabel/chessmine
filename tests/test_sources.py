import json

import pytest
import requests

from chessmine.sources import chesscom, lichess
from chessmine.sources.common import get

from .fakes import FakeResponse, FakeSession
from .samples import chesscom_game, lichess_game


# --- lichess -----------------------------------------------------------------


def test_lichess_parse_white_win():
    g = lichess.parse_game(lichess_game(), "carol")
    assert g.color == "white"
    assert g.result == "win"
    assert g.url == "https://lichess.org/abcd1234"
    assert g.time_class == "blitz"
    assert g.time_control == "180+2"
    assert g.player_rating == 1500
    assert g.opponent == "rival"
    assert g.opponent_rating == 1550
    assert g.eco == "C20"
    assert g.played_at == 1_700_000_300
    assert not g.has_evals


def test_lichess_parse_black_loss_links_black_side():
    g = lichess.parse_game(lichess_game(white="rival", black="Carol"), "Carol")
    assert g.color == "black"
    assert g.result == "loss"
    assert g.url.endswith("/black")


def test_lichess_parse_draw_and_evals():
    g = lichess.parse_game(lichess_game(winner=None, status="draw", analysis=True), "carol")
    assert g.result == "draw"
    assert g.has_evals


def test_lichess_parse_ai_opponent():
    raw = lichess_game()
    raw["players"]["black"] = {"aiLevel": 5}
    assert lichess.parse_game(raw, "carol").opponent == "Stockfish level 5"


def test_lichess_parse_correspondence():
    raw = lichess_game(speed="correspondence", daysPerTurn=2)
    del raw["clock"]
    g = lichess.parse_game(raw, "carol")
    assert g.time_class == "daily"
    assert g.time_control == "1/172800"


@pytest.mark.parametrize(
    "raw",
    [
        lichess_game(variant="chess960"),
        lichess_game(status="aborted"),
        lichess_game(white="a", black="b"),
    ],
)
def test_lichess_parse_skips(raw):
    assert lichess.parse_game(raw, "carol") is None


def test_lichess_fetch_sends_params_and_token():
    url = lichess.EXPORT_URL.format(username="carol")
    session = FakeSession({url: FakeResponse(lines=[lichess_game(), b"", lichess_game(id="x")])})
    games = list(lichess.fetch_games(session, "carol", since_ms=5, token="lip_t"))
    assert [g["id"] for g in games] == ["abcd1234", "x"]
    call = session.calls[0]
    assert call["params"]["since"] == "5"
    assert call["params"]["sort"] == "dateAsc"
    assert call["params"]["evals"] == "true"
    assert call["headers"]["Authorization"] == "Bearer lip_t"


def test_lichess_fetch_without_token_has_no_auth_header():
    url = lichess.EXPORT_URL.format(username="carol")
    session = FakeSession({url: FakeResponse(lines=[])})
    list(lichess.fetch_games(session, "carol"))
    assert "Authorization" not in session.calls[0]["headers"]
    assert "since" not in session.calls[0]["params"]


# --- chess.com ---------------------------------------------------------------


def test_chesscom_parse_draw_as_black():
    g = chesscom.parse_game(chesscom_game(), "carol_cc")
    assert g.color == "black"
    assert g.result == "draw"
    assert g.site_game_id == "11111111-2222-3333-4444-555555555555"
    assert g.eco == "B90"
    assert g.opening == "Sicilian Defense Najdorf Variation"
    assert g.time_class == "rapid"
    assert g.opponent == "other"
    assert g.played_at == 1_709_661_600


@pytest.mark.parametrize(
    "mine,expected",
    [("win", "win"), ("checkmated", "loss"), ("timeout", "loss"), ("abandoned", "loss"),
     ("repetition", "draw"), ("timevsinsufficient", "draw")],
)
def test_chesscom_result_codes(mine, expected):
    raw = chesscom_game(black_result=mine)
    assert chesscom.parse_game(raw, "Carol_CC").result == expected


def test_chesscom_falls_back_to_pgn_end_time():
    raw = chesscom_game()
    del raw["end_time"]
    assert chesscom.parse_game(raw, "carol_cc").played_at == 1_709_661_600


def test_chesscom_skips_variants_and_strangers():
    assert chesscom.parse_game(chesscom_game(rules="chess960"), "carol_cc") is None
    assert chesscom.parse_game(chesscom_game(), "someone") is None


def test_archive_month():
    assert chesscom.archive_month("https://api.chess.com/pub/player/x/games/2024/03") == "2024/03"


# --- http helper -------------------------------------------------------------


def test_get_retries_429_with_retry_after():
    waits = []
    session = FakeSession(
        {"u": [FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(200, body={})]}
    )
    get(session, "u", sleep=waits.append)
    assert waits == [7.0]
    assert len(session.calls) == 2


def test_get_429_defaults_to_one_minute():
    waits = []
    session = FakeSession({"u": [FakeResponse(429), FakeResponse(200, body={})]})
    get(session, "u", sleep=waits.append)
    assert waits == [60.0]


def test_get_gives_up_and_raises():
    session = FakeSession({"u": FakeResponse(503)})
    with pytest.raises(requests.HTTPError):
        get(session, "u", max_tries=3, sleep=lambda _: None)
    assert len(session.calls) == 3


def test_get_does_not_retry_404():
    session = FakeSession({})
    with pytest.raises(requests.HTTPError):
        get(session, "missing", sleep=lambda _: None)
    assert len(session.calls) == 1


# --- username lookup ---------------------------------------------------------


def test_lichess_lookup_returns_canonical_case():
    url = lichess.USER_URL.format(username="alicechess")
    session = FakeSession({url: FakeResponse(body={"id": "alicechess", "username": "AliceChess"})})
    assert lichess.lookup_user(session, "alicechess") == "AliceChess"


def test_lichess_lookup_missing_or_closed():
    assert lichess.lookup_user(FakeSession({}), "nobody") is None
    url = lichess.USER_URL.format(username="closed")
    session = FakeSession({url: FakeResponse(body={"id": "closed", "disabled": True})})
    assert lichess.lookup_user(session, "closed") is None


def test_lichess_lookup_server_error_raises():
    url = lichess.USER_URL.format(username="x")
    with pytest.raises(requests.HTTPError):
        lichess.lookup_user(FakeSession({url: FakeResponse(500)}), "x", max_tries=1)


def test_chesscom_lookup_uses_lowercase_url_and_profile_case():
    url = chesscom.PLAYER_URL.format(username="bobplays1")
    body = {"username": "bobplays1",
            "url": "https://www.chess.com/member/BobPlays1", "status": "premium"}
    session = FakeSession({url: FakeResponse(body=body)})
    assert chesscom.lookup_user(session, "BOBPLAYS1") == "BobPlays1"


def test_chesscom_lookup_missing_or_closed():
    assert chesscom.lookup_user(FakeSession({}), "nobody") is None
    url = chesscom.PLAYER_URL.format(username="gone")
    body = {"username": "gone", "status": "closed:fair_play_violations"}
    assert chesscom.lookup_user(FakeSession({url: FakeResponse(body=body)}), "gone") is None


# --- lichess judgements ------------------------------------------------------


def test_site_judgements_index_by_ply():
    raw = lichess_game(analysis=False)
    raw["analysis"] = [
        {"eval": 20},
        {"eval": 25, "judgment": {"name": "Inaccuracy"}},
        {"eval": 300, "judgment": {"name": "Blunder"}},
        {"mate": 2},
    ]
    g = lichess.parse_game(raw, "carol")
    assert json.loads(g.site_judgements) == {"1": "inaccuracy", "2": "blunder"}
    assert lichess.parse_game(lichess_game(), "carol").site_judgements is None


def test_fetch_games_by_ids_batches_posts():
    session = FakeSession({lichess.EXPORT_IDS_URL: FakeResponse(lines=[{"id": "a"}])})
    ids = [f"id{i}" for i in range(lichess.EXPORT_IDS_MAX + 1)]
    out = list(lichess.fetch_games_by_ids(session, ids, token="lip_t"))
    assert len(session.calls) == 2 and len(out) == 2
    assert session.calls[1]["data"] == ids[-1]
    assert session.calls[0]["params"]["evals"] == "true"
    assert session.calls[0]["headers"]["Authorization"] == "Bearer lip_t"


def test_chesscom_skips_games_from_a_set_up_position():
    odds = chesscom_game()
    odds["pgn"] = ('[SetUp "1"]\n[FEN "r1bqkb1r/pppppppp/8/8/8/8/PPPPPPPP/NNNNKNNN w kq - 0 1"]\n'
                   + odds["pgn"])
    assert chesscom.parse_game(odds, "Carol_CC") is None
    standard = chesscom_game()
    standard["pgn"] = ('[SetUp "1"]\n[FEN "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"]\n'
                       + standard["pgn"])
    assert chesscom.parse_game(standard, "Carol_CC") is not None
