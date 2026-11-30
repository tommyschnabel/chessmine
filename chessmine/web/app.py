"""Web UI. Server-rendered Jinja templates; HTMX swaps fragments in place.

Every form also works without JavaScript: non-HTMX posts get a redirect on
success or the full page with the error.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from urllib.parse import quote

import requests
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from .. import analysis, config, db, ingest, jobs
from ..config import SITE_ALIASES, Account
from ..sources import chesscom, lichess
from ..sources.common import new_session
from .pages import add_pages
from .sync import SyncRunner

HERE = Path(__file__).parent

# Both sites allow letters, digits, '_' and '-' (lichess 2-30 chars, chess.com
# 3-25). Checking here also keeps anything odd out of the API URL paths.
USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{2,30}$")

LOOKUP = {"lichess": lichess.lookup_user, "chesscom": chesscom.lookup_user}
SITE_NAMES = {"lichess": "lichess", "chesscom": "chess.com"}
PROFILE_URLS = {
    "lichess": "https://lichess.org/@/{}",
    "chesscom": "https://www.chess.com/member/{}",
}


def ago(ts: int | float | None) -> str:
    if not ts:
        return "never"
    secs = max(0, int(time.time() - ts))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{secs // size}{unit} ago"
    return "just now"


def duration(secs: float | None) -> str:
    if secs is None:
        return "–"
    secs = int(secs)
    if secs < 60:
        return f"{secs}s"
    h, m = divmod(secs // 60, 60)
    return f"{h}h {m}m" if h else f"{m}m"


def info_button(text: str) -> Markup:
    """An (i) button for a table header; ui.js shows text as a tooltip."""
    t = escape(text)
    return Markup(f'<button type="button" class="info" aria-label="{t}" data-tip="{t}">\u24d8</button>')


def static_url(name: str, _cache: dict[str, str] = {}) -> str:
    """/static/<name>?v=<content hash>, so browsers refetch a file once it changes."""
    if name not in _cache:
        digest = hashlib.sha256((HERE / "static" / name).read_bytes()).hexdigest()[:10]
        _cache[name] = f"/static/{name}?v={digest}"
    return _cache[name]


def create_app(
    cfg: config.Config | None = None,
    *,
    session_factory: Callable[[], requests.Session] = new_session,
    runner: SyncRunner | None = None,
) -> FastAPI:
    cfg = cfg or config.load()
    conn = db.connect(cfg.db_path)
    ingest.seed_accounts(conn, cfg)
    conn.close()
    runner = runner or SyncRunner(cfg, session_factory)

    app = FastAPI(title="chessmine", docs_url=None, redoc_url=None)
    app.state.runner = runner
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["ago"] = ago
    templates.env.filters["duration"] = duration
    templates.env.filters["who"] = jobs.who
    def sync_status() -> dict | None:
        """None when no sync is running, else the progress text for the UI."""
        p = ingest.PROGRESS
        if not (p.active or runner.running):
            return None
        lines = []
        if p.account:
            site, _, user = p.account.partition(":")
            line = f"Syncing {user} on {SITE_NAMES.get(site, site)}"
            if p.total > 1:
                line += f" (account {p.index} of {p.total})"
            lines.append(line)
            lines.append(", ".join(filter(None, [p.detail, f"{p.new_games:,} new games"])))
        else:
            lines.append("Syncing…")
        if runner.queued:
            lines.append(f"{runner.queued} more queued")
        return {"text": "\n".join(lines)}

    templates.env.globals.update(
        info=info_button, sync_status=sync_status,
        static=static_url,
        site_names=SITE_NAMES, profile_urls=PROFILE_URLS,
        auth_enabled=cfg.auth_header is not None, anon_adds_per_hour=cfg.anon_adds_per_hour,
    )

    @app.middleware("http")
    async def identify(request: Request, call_next):
        # Templates read request.state.user / .authed.
        user = request.headers.get(cfg.auth_header, "").strip() if cfg.auth_header else ""
        request.state.user = user or None
        request.state.authed = cfg.auth_header is None or bool(user)
        path = request.url.path
        if not request.state.authed and (path == "/analysis" or path.startswith("/analysis/")):
            # The whole analysis page (job queue, queueing, canceling) is for
            # signed-in users. A page visit is sent to sign in and back.
            if request.method == "GET" and request.headers.get("HX-Request") != "true":
                back = path + (f"?{request.url.query}" if request.url.query else "")
                return RedirectResponse(f"/login?next={quote(back, safe='/')}", status_code=303)
            return Response("Sign in to use the analysis page.", status_code=403,
                            media_type="text/plain")
        return await call_next(request)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        # For clients that ask for the conventional path; PNG is fine there.
        return FileResponse(HERE / "static" / "favicon-32.png", media_type="image/png")

    @app.get("/login")
    def login(request: Request, next: str = "/"):
        """Send the visitor to LOGIN_URL, which brings them back to `next`.
        Without LOGIN_URL, redirect straight back: the proxy is expected to
        require sign-in on this path, so they return carrying the header."""
        safe = next if next.startswith("/") and not next.startswith("//") and "\\" not in next else "/"
        if cfg.login_url:
            return_to = str(request.base_url).rstrip("/") + safe
            return RedirectResponse(
                cfg.login_url.replace("{return_to}", quote(return_to, safe="")), status_code=303
            )
        return RedirectResponse(safe, status_code=303)

    def get_conn() -> Iterator[sqlite3.Connection]:
        conn = db.connect(cfg.db_path, migrate_schema=False)
        try:
            yield conn
        finally:
            conn.close()

    def is_htmx(request: Request) -> bool:
        return request.headers.get("HX-Request") == "true"

    def accounts_context(conn: sqlite3.Connection) -> dict:
        return {"accounts": db.list_accounts(conn), "runner": runner}

    def render_accounts(
        request: Request,
        conn: sqlite3.Connection,
        *,
        error: str | None = None,
        notice: str | None = None,
        form: dict | None = None,
        status: int = 400,
        fragment: str = "_accounts.html",
    ) -> Response:
        """After a POST: the fragment for HTMX, else redirect or full page."""
        if not is_htmx(request) and error is None:
            return RedirectResponse("/accounts", status_code=303)
        ctx = accounts_context(conn) | {"error": error, "notice": notice, "form": form or {}}
        name = fragment if is_htmx(request) else "accounts.html"
        # HTMX only swaps 2xx responses, so errors stay 200 there.
        code = status if error and not is_htmx(request) else 200
        response = templates.TemplateResponse(request, name, ctx, status_code=code)
        if is_htmx(request) and error is None:
            response.headers["HX-Trigger"] = "accountsChanged"  # refresh any accounts table
        return response

    @app.get("/accounts", response_class=HTMLResponse)
    def accounts_page(request: Request, conn=Depends(get_conn)):
        ctx = accounts_context(conn) | {"error": None, "notice": None, "form": {}}
        return templates.TemplateResponse(request, "accounts.html", ctx)

    @app.get("/accounts/table", response_class=HTMLResponse)
    def accounts_table(request: Request, conn=Depends(get_conn)):
        ctx = accounts_context(conn) | {"error": None, "notice": None, "form": {}}
        return templates.TemplateResponse(request, "_accounts.html", ctx)

    @app.post("/accounts")
    def add_account(
        request: Request,
        site: str = Form(...),
        username: str = Form(...),
        conn=Depends(get_conn),
    ):
        form = {"site": site, "username": username}
        render = partial(render_accounts, fragment="_add_account.html")
        site_key = SITE_ALIASES.get(site.strip().lower())
        username = username.strip().removeprefix("@")
        if site_key is None:
            return render(request, conn, error="Pick lichess or chess.com.", form=form)
        site_name = SITE_NAMES[site_key]
        if not USERNAME_RE.match(username):
            return render(
                request, conn, form=form,
                error="Usernames are 2–30 letters, digits, '_' or '-'.",
            )
        if db.account_id(conn, site_key, username) is not None:
            return render(
                request, conn, form=form,
                error=f"{site_name} account {username} is already tracked.",
            )
        slot = None
        if not request.state.authed:
            slot, wait = db.reserve_anon_addition(conn, cfg.anon_adds_per_hour)
            if slot is None:
                return render(
                    request, conn, form=form, status=429,
                    error=f"Visitors who aren't signed in can add {cfg.anon_adds_per_hour} "
                          f"accounts an hour between them. Try again in "
                          f"{max(1, round(wait / 60))} min, or sign in.",
                )
        added = False
        try:
            try:
                canonical = LOOKUP[site_key](session_factory(), username, max_tries=1)
            except requests.RequestException:
                return render(
                    request, conn, form=form,
                    error=f"Couldn't reach {site_name} to check that username. Try again.",
                )
            if canonical is None:
                return render(
                    request, conn, form=form,
                    error=f"No open {site_name} account named {username}.",
                )
            try:
                id = db.add_web_account(conn, Account(site_key, canonical))
            except db.AccountError as exc:
                return render(request, conn, error=str(exc), form=form)
            added = True
        finally:
            if slot is not None and not added:
                db.release_anon_addition(conn, slot)  # only real additions count
        runner.start([id], analyze=True)
        return render(
            request, conn,
            notice=f"Added {site_name} account {canonical}. Fetching its games now; "
                   "analysis is queued as soon as they're in.",
        )

    @app.post("/accounts/{id}/delete")
    def delete(request: Request, id: int, conn=Depends(get_conn)):
        if not request.state.authed:
            return render_accounts(request, conn, status=403, error="Sign in to delete accounts.")
        if runner.running:
            # The sync could be writing this account's games right now.
            return render_accounts(request, conn, error="A sync is running. Delete once it finishes.")
        try:
            db.delete_web_account(conn, id)
        except db.AccountError as exc:
            return render_accounts(request, conn, error=str(exc))
        return render_accounts(request, conn, notice="Account and its games deleted.")

    @app.post("/sync")
    def sync(request: Request, account_id: int | None = Form(None), conn=Depends(get_conn)):
        runner.start([account_id] if account_id is not None else None)
        if not is_htmx(request):
            return RedirectResponse("/accounts", status_code=303)
        response = templates.TemplateResponse(request, "_sync.html", {"runner": runner})
        response.headers["HX-Trigger"] = "syncStarted"  # the top-bar indicator picks it up
        return response

    @app.get("/sync/indicator", response_class=HTMLResponse)
    def sync_indicator(request: Request):
        return templates.TemplateResponse(request, "_sync_indicator.html", {})

    @app.get("/sync/status", response_class=HTMLResponse)
    def sync_status(request: Request):
        response = templates.TemplateResponse(request, "_sync.html", {"runner": runner})
        if not runner.running:
            # Polling stops once idle; tell the accounts table to refresh.
            response.headers["HX-Trigger"] = "accountsChanged"
        return response

    # --- analysis jobs ---------------------------------------------------------

    eval_key = analysis.analysis_key(cfg.analysis_depth)

    def jobs_context(conn: sqlite3.Connection, **extra) -> dict:
        current = jobs.running(conn)
        rate, eta = jobs.rate_and_eta(current) if current else (None, None)
        windows = [
            (key, jobs.scope_for(years),
             analysis.count_pending(conn, eval_key, since=jobs.since_for(years)))
            for key, years in jobs.WINDOWS.items()
        ]
        totals = conn.execute(
            "SELECT COUNT(*), COUNT(ga.game_id) FROM games g "
            "LEFT JOIN game_analysis ga ON ga.game_id = g.id AND ga.eval_key = ?",
            (eval_key,),
        ).fetchone()
        return {
            "current": current,
            "rate": rate,
            "eta": eta,
            "queue": jobs.queued(conn),
            "recent": jobs.recent(conn),
            "windows": windows,
            "games_total": totals[0],
            "games_analyzed": totals[1],
            "error": None,
            "notice": None,
        } | extra

    def picker_context(conn: sqlite3.Connection) -> dict:
        return {"accounts": db.list_accounts(conn)}

    def render_jobs(
        request: Request, conn: sqlite3.Connection, status: int = 400, **extra
    ) -> Response:
        if not is_htmx(request) and not extra.get("error"):
            return RedirectResponse("/analysis", status_code=303)
        ctx = jobs_context(conn, **extra)
        if is_htmx(request):
            return templates.TemplateResponse(request, "_jobs.html", ctx)
        ctx |= picker_context(conn)
        return templates.TemplateResponse(request, "analysis.html", ctx, status_code=status)

    @app.get("/analysis", response_class=HTMLResponse)
    def analysis_page(request: Request, conn=Depends(get_conn)):
        ctx = jobs_context(conn) | picker_context(conn)
        return templates.TemplateResponse(request, "analysis.html", ctx)

    @app.get("/analysis/jobs", response_class=HTMLResponse)
    def jobs_fragment(request: Request, conn=Depends(get_conn)):
        return templates.TemplateResponse(request, "_jobs.html", jobs_context(conn))

    @app.post("/analysis/jobs")
    def queue_job(
        request: Request,
        window: str = Form(...),
        account: str = Form(""),
        conn=Depends(get_conn),
    ):
        """account: '' for every account, else an account id."""
        if window not in jobs.WINDOWS:
            return render_jobs(request, conn, error="Pick a time window.")
        accounts = {r["id"]: r for r in db.list_accounts(conn)}
        account_id = None
        if account:
            if not account.isdigit() or int(account) not in accounts:
                return render_jobs(request, conn, error="No such account.")
            account_id = int(account)
        years = jobs.WINDOWS[window]
        _, created = jobs.enqueue(conn, years=years, account_id=account_id, source="web")
        whose = ""
        if account_id is not None:
            a = accounts[account_id]
            whose = f" for {a['username']} ({SITE_NAMES[a['site']]})"
        what = jobs.scope_for(years) + whose
        notice = f"Queued analysis of {what}." if created else f"Analysis of {what} is already queued."
        return render_jobs(request, conn, notice=notice)

    @app.post("/analysis/jobs/{id}/cancel")
    def cancel_job(request: Request, id: int, conn=Depends(get_conn)):
        state = jobs.cancel(conn, id)
        if state is None:
            return render_jobs(request, conn, error="No such job.")
        notice = {
            "canceled": "Removed from the queue.",
            "canceling": "Stopping: games already on the engines will finish and be saved.",
        }.get(state, f"That job is already {state}.")
        return render_jobs(request, conn, notice=notice)

    add_pages(app, templates, eval_key, get_conn)
    return app
