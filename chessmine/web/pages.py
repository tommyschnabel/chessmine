"""Insight pages: overview, repeats, positions, openings, patterns, games."""

from __future__ import annotations

import calendar
import io
import sqlite3
import time
from collections.abc import Callable
from urllib.parse import urlencode

import chess
import chess.pgn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from .. import analysis, db, insights, openings
from ..features import PIECE_NAMES
from . import charts

MIN_MONTH_GAMES = 5  # months with fewer games are too noisy to chart

TIME_CLASSES = ("bullet", "blitz", "rapid", "classical", "daily")
PERIODS = (("30", "30 days"), ("90", "90 days"), ("365", "1 year"), ("730", "2 years"), ("", "all time"))
# Query parameters that make up the filter, kept on every link between pages.
FILTER_KEYS = ("account", "tc", "color", "days", "rated", "inacc", "opening")


def move_no(ply: int) -> str:
    """Ply 4 -> '3.', ply 5 -> '3…' (the move number as written before the move)."""
    return f"{ply // 2 + 1}{'.' if ply % 2 == 0 else '…'}"


def month_name(month: str) -> str:
    """'2026-11' -> 'Nov 2026'."""
    y, m = month.split("-")
    return f"{calendar.month_abbr[int(m)]} {y}"


def month_points(trend: list[dict], value: Callable[[dict], float | None],
                 fmt: Callable[[float], str]) -> list[tuple[str, float | None, str]]:
    """Chart points per month, each with a tooltip naming the month and its game count."""
    out = []
    for t in trend:
        v = value(t)
        tip = f"{month_name(t['month'])}: {fmt(v) if v is not None else '–'} · {t['games']} games"
        out.append((t["month"], v, tip))
    return out


def pct(v: float | None) -> str:
    return "–" if v is None else f"{v:.0f}%"


def parse_filter(request: Request, eval_key: str) -> tuple[insights.Filter, dict[str, str]]:
    q = request.query_params
    params: dict[str, str | list[str]] = {k: q[k] for k in FILTER_KEYS if q.get(k)}
    accounts = sorted({int(v) for v in q.getlist("account") if v.isdigit()})
    if accounts:
        params["account"] = [str(a) for a in accounts]
    else:
        params.pop("account", None)
    days = params.get("days", "")
    f = insights.Filter(
        accounts=tuple(accounts),
        time_class=params.get("tc") if params.get("tc") in TIME_CLASSES else None,
        color=params.get("color") if params.get("color") in ("white", "black") else None,
        days=int(days) if days.isdigit() and int(days) > 0 else None,
        opening=params.get("opening"),
        rated=params.get("rated") == "1",
        classes=insights.ALL_BAD if params.get("inacc") == "1" else insights.BAD,
        eval_key=eval_key,
    )
    return f, params


def add_pages(
    app: FastAPI,
    templates: Jinja2Templates,
    eval_key: str,
    get_conn: Callable,
) -> None:
    templates.env.filters["pct"] = pct
    templates.env.filters["move_no"] = move_no
    templates.env.filters["date"] = lambda ts: time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "?"
    templates.env.globals.update(
        piece_names=PIECE_NAMES, time_classes=TIME_CLASSES, periods=PERIODS,
    )

    def page(request: Request, conn: sqlite3.Connection, name: str, **ctx) -> HTMLResponse:
        f, params = parse_filter(request, eval_key)
        accounts = db.list_accounts(conn)

        def url(path: str, **extra) -> str:
            merged = {**params, **{k: v for k, v in extra.items() if v is not None}}
            merged = {k: v for k, v in merged.items() if v != ""}
            return path + ("?" + urlencode(merged, doseq=True) if merged else "")

        base = {"f": f, "params": params, "accounts": accounts, "url": url}
        return templates.TemplateResponse(request, name, base | ctx)

    # --- overview -------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def overview(request: Request, conn=Depends(get_conn)):
        f, _ = parse_filter(request, eval_key)
        s = insights.summary(conn, f)
        trend = insights.trend(conn, f)
        charted = [t for t in trend if t["games"] >= MIN_MONTH_GAMES]
        repeats = [r for r in insights.repeats(conn, f, limit=50) if r["kind"] == "blunder"][:6]
        ranked = sorted(
            (r for r in insights.openings(conn, f, min_games=10) if r["exit_win"] is not None
             and r["analyzed"] >= 5),
            key=lambda r: r["exit_win"],
        )
        # Worst from one end, best from the other; with few openings, split them so none shows twice.
        n_worst = min(5, (len(ranked) + 1) // 2)
        costly = ranked[:n_worst]
        best = ranked[n_worst:][::-1][:5]
        phases = insights.breakdown(conn, f, "phase")
        return page(
            request, conn, "overview.html",
            s=s, repeats=repeats, costly=costly, best=best, phases=phases,
            accuracy_chart=charts.line_chart(
                month_points(charted, lambda t: t["accuracy"], lambda v: f"{v:.1f}%"),
                label="Accuracy by month",
                fmt=lambda v: f"{v:.1f}%", width=460, height=200),
            mistakes_chart=charts.line_chart(
                month_points(charted, lambda t: t["bad_per_game"], lambda v: f"{v:.2f}"), y_min=0,
                label="Mistakes per game by month", fmt=lambda v: f"{v:.2f}",
                width=460, height=200),
            trend=trend,
        )

    # --- repeats --------------------------------------------------------------

    @app.get("/repeats", response_class=HTMLResponse)
    def repeats(request: Request, tab: str = "blunder", min_games: int = 2, conn=Depends(get_conn)):
        f, _ = parse_filter(request, eval_key)
        min_games = max(2, min(min_games, 50))
        if tab == "spots":
            rows = insights.trouble_spots(conn, f, min_games=min_games, limit=150)
        else:
            tab = tab if tab in ("blunder", "repertoire") else "blunder"
            rows = [r for r in insights.repeats(conn, f, min_games=min_games, limit=400)
                    if r["kind"] == tab][:150]
        return page(request, conn, "repeats.html", rows=rows, tab=tab, min_games=min_games)

    # --- one position ---------------------------------------------------------

    @app.get("/position", response_class=HTMLResponse)
    def position(request: Request, fen: str, move: str | None = None, conn=Depends(get_conn)):
        f, _ = parse_filter(request, eval_key)
        try:
            board = chess.Board(f"{fen} 0 1")
        except ValueError:
            raise HTTPException(400, "bad position") from None
        detail = insights.position(conn, f, fen)
        if not detail["moves"]:
            raise HTTPException(404, "you haven't played from this position (with these filters)")
        moves = detail["moves"]
        chosen = next((m for m in moves if m["move_uci"] == move), None) or next(
            (m for m in moves if m["class"] in ("mistake", "blunder")), moves[0])
        best_uci = next((m["best_uci"] for m in moves if m["best_uci"]), None)
        best_san = next((m["best_san"] for m in moves if m["best_san"]), None)
        svg = charts.board_svg(
            board, orientation=board.turn, played=chosen["move_uci"], best=best_uci,
            played_is_bad=chosen["class"] is not None,
        )
        return page(
            request, conn, "position.html", fen=fen, board=svg, moves=moves, chosen=chosen,
            best_san=best_san, games=detail["games"],
            to_move="White" if board.turn else "Black",
            lichess=f"https://lichess.org/analysis/{fen.replace(' ', '_')}",
        )

    # --- openings -------------------------------------------------------------

    SORTS = {
        "games": lambda r: -r["games"],
        "score": lambda r: r["score"],
        "exit": lambda r: r["exit_win"] if r["exit_win"] is not None else 100,
        "exit_best": lambda r: -r["exit_win"] if r["exit_win"] is not None else 100,
        "accuracy": lambda r: r["accuracy"] or 100,
        "mistakes": lambda r: -(r["bad_per_game"] or 0),
    }

    @app.get("/openings", response_class=HTMLResponse)
    def openings_page(request: Request, sort: str = "games", conn=Depends(get_conn)):
        f, _ = parse_filter(request, eval_key)
        rows = insights.openings(conn, f, min_games=3)
        rows.sort(key=SORTS.get(sort, SORTS["games"]))
        return page(request, conn, "openings.html", rows=rows, sort=sort)

    @app.get("/openings/board", response_class=HTMLResponse)
    def opening_board(request: Request, line: str, color: str = "white", conn=Depends(get_conn)):
        """Fragment for an expanded opening row: the book position of the line."""
        ex = openings.example(line)
        svg = None
        if ex:
            board = chess.Board()
            for m in ex["moves"]:
                board.push(m)
            svg = charts.board_svg(board, orientation=color != "black",
                                   lastmove=ex["moves"][-1] if ex["moves"] else None, size=260)
        return page(request, conn, "_opening_board.html", ex=ex, board=svg, line=line,
                    color=color if color in ("white", "black") else "white")

    @app.get("/openings/line", response_class=HTMLResponse)
    def opening_line(request: Request, family: str, color: str, conn=Depends(get_conn)):
        f, _ = parse_filter(request, eval_key)
        if color not in ("white", "black"):
            raise HTTPException(400, "color must be white or black")
        scoped = insights.Filter(**{**f.__dict__, "opening": family, "color": color})
        variations = insights.opening_variations(conn, scoped, family, color)
        reps = insights.repeats(conn, scoped, limit=30)
        spots = insights.trouble_spots(conn, scoped, limit=15)
        s = insights.summary(conn, scoped)
        return page(request, conn, "opening.html", family=family, color=color,
                    variations=variations, reps=reps, spots=spots, s=s)

    # --- patterns -------------------------------------------------------------

    @app.get("/patterns", response_class=HTMLResponse)
    def patterns(request: Request, conn=Depends(get_conn)):
        f, _ = parse_filter(request, eval_key)
        names = {
            "phase": lambda b: b,
            "piece": lambda b: PIECE_NAMES.get(b, b),
            "time_trouble": lambda b: "under 10% clock" if b else "clock ok",
            "time_class": lambda b: b,
            "color": lambda b: f"as {b}",
        }
        order = {"phase": ["opening", "middlegame", "endgame"], "piece": list("PNBRQK")}
        sections = []
        for dim, title in (
            ("phase", "By phase"), ("piece", "By piece moved"), ("time_trouble", "By clock"),
            ("time_class", "By time control"), ("color", "By color"),
        ):
            rows = insights.breakdown(conn, f, dim)
            if dim in order:
                rows.sort(key=lambda r: order[dim].index(r["bucket"]) if r["bucket"] in order[dim] else 99)
            for r in rows:
                r["name"] = names[dim](r["bucket"])
            chart = charts.bar_chart(
                [(r["name"], r["bad_per_100"],
                  f"{r['bad_per_100']:.1f} per 100 moves ({r['bad']} of {r['moves']} moves)")
                 for r in rows],
                label=f"Mistakes per 100 moves, {title.lower()}",
            )
            sections.append({"title": title, "rows": rows, "chart": chart})
        trend = insights.trend(conn, f)
        charted = [t for t in trend if t["games"] >= MIN_MONTH_GAMES]
        return page(
            request, conn, "patterns.html", sections=sections, trend=trend,
            min_month_games=MIN_MONTH_GAMES,
            accuracy_chart=charts.line_chart(
                month_points(charted, lambda t: t["accuracy"], lambda v: f"{v:.1f}%"),
                label="Accuracy by month",
                fmt=lambda v: f"{v:.1f}%"),
            mistakes_chart=charts.line_chart(
                month_points(charted, lambda t: t["bad_per_game"], lambda v: f"{v:.2f}"), y_min=0,
                label="Mistakes per game by month", fmt=lambda v: f"{v:.2f}"),
            score_chart=charts.line_chart(
                month_points(charted, lambda t: 100 * t["score"], lambda v: f"{v:.0f}%"), y_min=0, y_max=100,
                reference=50, label="Score by month", fmt=lambda v: f"{v:.0f}%"),
        )

    # --- one game -------------------------------------------------------------

    @app.get("/games/{game_id}", response_class=HTMLResponse)
    def game(request: Request, game_id: int, pos: int | None = None, conn=Depends(get_conn)):
        detail = insights.game(conn, game_id)
        if detail is None:
            raise HTTPException(404, "no such game")
        g, own = detail["game"], detail["moves"]
        pgn = chess.pgn.read_game(io.StringIO(g["pgn"]))
        board = pgn.board() if pgn else chess.Board()
        plies = []  # (ply, san, uci)
        for move in (pgn.mainline_moves() if pgn else []):
            plies.append((board.ply(), board.san(move), move.uci()))
            board.push(move)
        if pos is None:  # open on the first mistake
            pos = next((p for p, m in sorted(own.items()) if m["class"] in insights.BAD), 0)
        pos = max(0, min(pos, len(plies)))
        board = pgn.board() if pgn else chess.Board()
        for _, _, uci in plies[:pos]:
            board.push(chess.Move.from_uci(uci))
        here = own.get(pos)
        next_uci = plies[pos][2] if pos < len(plies) else None
        svg = charts.board_svg(
            board,
            orientation=chess.WHITE if g["color"] == "white" else chess.BLACK,
            played=next_uci,
            best=here["best_uci"] if here else None,
            played_is_bad=bool(here and here["class"]),
        )

        def game_url(p: int) -> str:
            return f"/games/{game_id}?pos={p}"

        points = []
        for p, m in sorted(own.items()):
            points.append((p, m["win_before"], None, ""))
            label = f"{(p // 2) + 1}{'.' if p % 2 == 0 else '…'} {m['move_san']}"
            text = f"{label}: {m['class'] or 'ok'}, {m['win_before']:.0f}% → {m['win_after']:.0f}%"
            points.append((p + 1, m["win_after"], m["class"], text))
        # Mistake markers sit on the 'after' point and link to where the move was made.
        eval_svg = charts.eval_chart(points, current=pos, link=lambda p: game_url(p - 1))
        rows = []
        for i in range(0, len(plies), 2):
            rows.append((i // 2 + 1, plies[i], plies[i + 1] if i + 1 < len(plies) else None))
        return page(
            request, conn, "game.html", g=g, own=own, pos=pos, board=svg, here=here,
            rows=rows, plies=plies, eval_chart=eval_svg, next_move=plies[pos] if pos < len(plies) else None,
            fen=analysis.fen_key(board), game_url=game_url,
        )
