"""Small server-rendered SVG charts and boards. No JS.

Every chart is one series in the accent color, so it needs no legend: the
heading names it. Hover tooltips are SVG <title>s on hit areas larger than
the marks. Pages show the same numbers in a table next to each chart.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from html import escape

import chess
import chess.svg
from markupsafe import Markup

Fmt = Callable[[float], str]


def _num(v: float) -> str:
    return f"{v:.1f}"


def line_chart(
    points: Sequence[tuple[str, float | None] | tuple[str, float | None, str]],
    *,
    fmt: Fmt = _num,
    y_min: float | None = None,
    y_max: float | None = None,
    reference: float | None = None,
    width: int = 640,
    height: int = 180,
    label: str = "",
) -> Markup:
    """x labels (categorical, evenly spaced) against one value each.

    A point may carry a third item: its tooltip text (default "x: value").
    """
    pts = [(p[0], p[1], p[2] if len(p) > 2 else f"{p[0]}: {fmt(p[1])}")
           for p in points if p[1] is not None]
    if len(pts) < 2:
        return Markup('<p class="muted small">Not enough data for a chart yet.</p>')
    left, right, top, bottom = 44, 12, 12, 26
    ys = [y for _, y, _ in pts]
    lo = min(ys) if y_min is None else y_min
    hi = max(ys) if y_max is None else y_max
    if hi - lo < 1e-9:
        lo, hi = lo - 1, hi + 1
    pad = (hi - lo) * 0.08 if y_min is None or y_max is None else 0
    lo, hi = lo - (pad if y_min is None else 0), hi + (pad if y_max is None else 0)
    plot_w, plot_h = width - left - right, height - top - bottom
    step = plot_w / (len(pts) - 1)

    def sx(i: int) -> float:
        return left + i * step

    def sy(v: float) -> float:
        return top + plot_h * (1 - (v - lo) / (hi - lo))

    parts = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{escape(label)}">'
    ]
    # Recessive grid: three gridlines with tick labels.
    for frac in (0, 0.5, 1):
        v = lo + (hi - lo) * frac
        y = sy(v)
        parts.append(f'<line class="grid" x1="{left}" x2="{width - right}" y1="{y:.1f}" y2="{y:.1f}"/>')
        parts.append(f'<text class="tick" x="{left - 6}" y="{y + 4:.1f}" text-anchor="end">{escape(fmt(v))}</text>')
    if reference is not None and lo < reference < hi:
        y = sy(reference)
        parts.append(f'<line class="ref" x1="{left}" x2="{width - right}" y1="{y:.1f}" y2="{y:.1f}"/>')
    # X labels: at most ~8, always the first and last.
    every = max(1, round(len(pts) / 8))
    last = len(pts) - 1
    shown = [i for i in range(len(pts))
             # The last label always shows; drop a regular one that would collide with it.
             if i == last or (i % every == 0 and (last - i) * step > 64)]
    for n, i in enumerate(reversed(shown)):
        # Every other label, counting back from the last, is hidden on phones
        # (class "alt"), where the text is relatively bigger.
        cls = "tick alt" if n % 2 else "tick"
        parts.append(f'<text class="{cls}" x="{sx(i):.1f}" y="{height - 6}" text-anchor="middle">{escape(pts[i][0])}</text>')
    path = " ".join(f"{'M' if i == 0 else 'L'}{sx(i):.1f},{sy(y):.1f}" for i, (_, y, _) in enumerate(pts))
    parts.append(f'<path class="series" d="{path}"/>')
    for i, (_, y, tip) in enumerate(pts):
        # data-tip: the page's own tooltip (ui.js), which also opens on tap and focus.
        parts.append(
            f'<g class="pt" tabindex="0" data-tip="{escape(tip)}" aria-label="{escape(tip)}">'
            f'<circle class="hit" cx="{sx(i):.1f}" cy="{sy(y):.1f}" r="{max(step / 2, 8):.1f}"/>'
            f'<circle class="dot" cx="{sx(i):.1f}" cy="{sy(y):.1f}" r="4"/></g>'
        )
    parts.append("</svg>")
    return Markup("".join(parts))


def bar_chart(
    rows: Sequence[tuple[str, float, str]],
    *,
    fmt: Fmt = _num,
    width: int = 420,
    label: str = "",
) -> Markup:
    """Horizontal bars from zero: (label, value, tooltip detail)."""
    if not rows:
        return Markup('<p class="muted small">No data.</p>')
    bar_h, gap, left, right = 18, 8, 104, 52
    height = len(rows) * (bar_h + gap) + gap
    hi = max(v for _, v, _ in rows) or 1
    plot_w = width - left - right
    parts = [
        f'<svg class="chart bars" viewBox="0 0 {width} {height}" role="img" aria-label="{escape(label)}">'
    ]
    for i, (name, v, detail) in enumerate(rows):
        y = gap + i * (bar_h + gap)
        w = max(plot_w * v / hi, 2)
        parts.append(
            f'<g class="pt"><rect class="hit" x="0" y="{y - gap / 2}" width="{width}" height="{bar_h + gap}"/>'
            f'<text class="tick" x="{left - 8}" y="{y + bar_h / 2 + 4}" text-anchor="end">{escape(name)}</text>'
            f'<rect class="bar" x="{left}" y="{y}" width="{w:.1f}" height="{bar_h}" rx="4"/>'
            f'<text class="value" x="{left + w + 6:.1f}" y="{y + bar_h / 2 + 4}">{escape(fmt(v))}</text>'
            f"<title>{escape(name)}: {escape(detail)}</title></g>"
        )
    parts.append("</svg>")
    return Markup("".join(parts))


def eval_chart(
    points: Sequence[tuple[int, float, str | None, str]],
    *,
    current: int | None = None,
    link: Callable[[int], str],
    width: int = 640,
    height: int = 150,
) -> Markup:
    """The player's win% through a game: (ply, win%, class, label).

    Mistakes get a larger marker in the 'bad' status color, each a link to
    that position. 50% is drawn as the reference line.
    """
    if len(points) < 2:
        return Markup("")
    left, right, top, bottom = 34, 8, 8, 18
    plot_w, plot_h = width - left - right, height - top - bottom
    last = max(p for p, *_ in points) or 1

    def sx(p: int) -> float:
        return left + plot_w * p / last

    def sy(v: float) -> float:
        return top + plot_h * (1 - v / 100)

    parts = [f'<svg class="chart eval" viewBox="0 0 {width} {height}" role="img" aria-label="Your winning chances through the game">']
    for v in (0, 50, 100):
        cls = "ref" if v == 50 else "grid"
        parts.append(f'<line class="{cls}" x1="{left}" x2="{width - right}" y1="{sy(v):.1f}" y2="{sy(v):.1f}"/>')
        parts.append(f'<text class="tick" x="{left - 5}" y="{sy(v) + 4:.1f}" text-anchor="end">{v}%</text>')
    path = " ".join(f"{'M' if i == 0 else 'L'}{sx(p):.1f},{sy(v):.1f}" for i, (p, v, _, _) in enumerate(points))
    area = f"{path} L{sx(points[-1][0]):.1f},{sy(0):.1f} L{sx(points[0][0]):.1f},{sy(0):.1f} Z"
    parts.append(f'<path class="area" d="{area}"/><path class="series" d="{path}"/>')
    if current is not None:
        parts.append(f'<line class="cursor" x1="{sx(current):.1f}" x2="{sx(current):.1f}" y1="{top}" y2="{sy(0):.1f}"/>')
    for p, v, cls, text in points:
        if cls in ("mistake", "blunder"):
            parts.append(
                f'<a href="{escape(link(p))}"><g class="pt"><circle class="hit" cx="{sx(p):.1f}" cy="{sy(v):.1f}" r="10"/>'
                f'<circle class="dot {cls}" cx="{sx(p):.1f}" cy="{sy(v):.1f}" r="5"/>'
                f"<title>{escape(text)}</title></g></a>"
            )
    parts.append("</svg>")
    return Markup("".join(parts))


# --- boards -----------------------------------------------------------------

PLAYED = "#d64545cc"
BEST = "#2e9e5bcc"
NEUTRAL = "#3b6ea5aa"


def board_svg(
    board: chess.Board,
    *,
    orientation: chess.Color = chess.WHITE,
    played: str | None = None,
    best: str | None = None,
    played_is_bad: bool = True,
    lastmove: chess.Move | None = None,
    size: int = 400,
) -> Markup:
    """The position with your move and the engine's best as arrows."""
    arrows = []
    if best and best != played:
        m = chess.Move.from_uci(best)
        arrows.append(chess.svg.Arrow(m.from_square, m.to_square, color=BEST))
    if played:
        m = chess.Move.from_uci(played)
        arrows.append(chess.svg.Arrow(m.from_square, m.to_square,
                                      color=PLAYED if played_is_bad else NEUTRAL))
    return Markup(chess.svg.board(
        board, orientation=orientation, arrows=arrows, size=size, coordinates=True, lastmove=lastmove,
        colors={"square light": "#e8dcc4", "square dark": "#a7835a"},
    ))
