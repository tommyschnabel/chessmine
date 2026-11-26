"""Minimal raw API payloads shaped like the real lichess and chess.com responses."""

LICHESS_PGN = """[Event "Rated Blitz game"]
[Site "https://lichess.org/abcd1234"]
[White "Carol"]
[Black "rival"]
[Result "1-0"]

1. e4 e5 2. Qh5 Nc6 3. Bc4 Nf6 4. Qxf7# 1-0
"""

CHESSCOM_PGN = """[Event "Live Chess"]
[Site "Chess.com"]
[White "other"]
[Black "Carol_CC"]
[Result "1/2-1/2"]
[ECO "B90"]
[ECOUrl "https://www.chess.com/openings/Sicilian-Defense-Najdorf-Variation"]
[EndDate "2024.03.05"]
[EndTime "18:00:00"]

1. e4 c5 2. Nf3 d6 1/2-1/2
"""


def lichess_game(
    id="abcd1234",
    white="Carol",
    black="rival",
    winner="white",
    status="mate",
    created_at=1_700_000_000_000,
    variant="standard",
    analysis=False,
    **extra,
):
    game = {
        "id": id,
        "rated": True,
        "variant": variant,
        "speed": "blitz",
        "perf": "blitz",
        "createdAt": created_at,
        "lastMoveAt": created_at + 300_000,
        "status": status,
        "players": {
            "white": {"user": {"name": white, "id": white.lower()}, "rating": 1500},
            "black": {"user": {"name": black, "id": black.lower()}, "rating": 1550},
        },
        "opening": {"eco": "C20", "name": "King's Pawn Game: Wayward Queen Attack", "ply": 3},
        "clock": {"initial": 180, "increment": 2, "totalTime": 260},
        "pgn": LICHESS_PGN,
    }
    if winner is not None:
        game["winner"] = winner
    if analysis:
        game["analysis"] = [{"eval": 20}]
    game.update(extra)
    return game


def chesscom_game(
    uuid="11111111-2222-3333-4444-555555555555",
    white="other",
    black="Carol_CC",
    white_result="agreed",
    black_result="agreed",
    rules="chess",
    end_time=1_709_661_600,
):
    return {
        "url": "https://www.chess.com/game/live/101",
        "pgn": CHESSCOM_PGN,
        "time_control": "600",
        "end_time": end_time,
        "rated": True,
        "uuid": uuid,
        "time_class": "rapid",
        "rules": rules,
        "eco": "https://www.chess.com/openings/Sicilian-Defense-Najdorf-Variation",
        "white": {"username": white, "rating": 1210, "result": white_result},
        "black": {"username": black, "rating": 1190, "result": black_result},
    }
