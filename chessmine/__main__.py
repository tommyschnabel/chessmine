"""CLI: python -m chessmine {serve,ingest,analyze,worker,validate,accounts,web}"""

from __future__ import annotations

import argparse
import logging
import sys

from . import analysis, config, db, ingest
from .sources.common import new_session


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="chessmine")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ingest = sub.add_parser("ingest", help="fetch new games for tracked accounts")
    p_ingest.add_argument("--account", help="only this account, as site:username")

    p_an = sub.add_parser("analyze", help="run Stockfish over games not yet analyzed")
    p_an.add_argument("--account", help="only this account's games, as site:username")
    p_an.add_argument("--limit", type=int, help="at most this many games (newest first)")
    p_an.add_argument("--years", type=int, help="only games from the last N years")
    p_an.add_argument("--workers", type=int, help="engine processes (default ANALYSIS_WORKERS)")

    p_worker = sub.add_parser(
        "worker", help="no web UI: ingest hourly and run the analysis queue forever"
    )
    p_worker.add_argument("--interval", type=int, default=3600, help="seconds between ingests")

    p_serve = sub.add_parser("serve", help="web UI plus the worker, in one process")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--interval", type=int, default=3600, help="seconds between ingests")

    sub.add_parser("validate", help="compare our judgments with lichess's own analysis")

    sub.add_parser("accounts", help="list tracked accounts and game counts")

    p_rep = sub.add_parser("report", help="repeated mistakes, openings and where mistakes happen")
    p_rep.add_argument("--account", help="only this account, as site:username")
    p_rep.add_argument("--time-class", choices=["bullet", "blitz", "rapid", "classical", "daily"])
    p_rep.add_argument("--color", choices=["white", "black"])
    p_rep.add_argument("--days", type=int, help="only games from the last N days")
    p_rep.add_argument("--decisive", action="store_true",
                       help="only mistakes made while the game was in the balance")
    p_rep.add_argument("--inaccuracies", action="store_true", help="count inaccuracies too")
    p_rep.add_argument("--top", type=int, default=15)

    p_web = sub.add_parser("web", help="run the web UI")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=8000)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg = config.load()
    if args.command in ("web", "serve"):
        return run_web(cfg, args)
    if args.command == "worker":
        from .worker import Worker

        Worker(cfg, interval=args.interval).run_forever()
        return 0

    conn = db.connect(cfg.db_path)

    if args.command == "ingest":
        if not cfg.accounts and not conn.execute("SELECT 1 FROM accounts").fetchone():
            print("no accounts: set CHESS_ACCOUNTS", file=sys.stderr)
            return 2
        ingest.seed_accounts(conn, cfg)
        ids = None if args.account is None else [account_arg(conn, args.account)]
        ingest.sync_all(conn, new_session(), cfg, account_ids=ids)
    elif args.command == "analyze":
        return run_analyze(cfg, conn, args)
    elif args.command == "report":
        return run_report(cfg, conn, args)
    elif args.command == "validate":
        return run_validate(cfg, conn)
    elif args.command == "accounts":
        ingest.seed_accounts(conn, cfg)
        for r in db.list_accounts(conn):
            status = f"error: {r['last_error']}" if r["last_error"] else ""
            print(
                f"{r['site']:<9} {r['username']:<24} "
                f"{r['games']:>6} games  [{r['source']}] {status}"
            )
    return 0


def account_arg(conn, spec: str) -> int:
    """'lichess:AliceChess' -> its account id, or exit with a message."""
    site_raw, _, username = spec.partition(":")
    site = config.SITE_ALIASES.get(site_raw.strip().lower())
    id = db.account_id(conn, site, username.strip()) if site and username else None
    if id is None:
        sys.exit(f"no tracked account {spec!r} (expected site:username)")
    return id


def run_web(cfg: config.Config, args) -> int:
    import threading
    from contextlib import closing

    import uvicorn

    from .web.app import create_app

    app = create_app(cfg)
    with closing(db.connect(cfg.db_path)) as conn:
        app.state.runner.resume(conn)
    if args.command == "serve":
        from .worker import Worker

        worker = Worker(cfg, interval=args.interval)
        threading.Thread(target=worker.run_forever, name="worker", daemon=True).start()
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=True,
                forwarded_allow_ips="*")
    return 0


def run_analyze(cfg: config.Config, conn, args) -> int:
    """One-off run from the CLI, outside the job queue."""
    import time

    from . import jobs

    log = logging.getLogger("chessmine.analyze")
    started = time.monotonic()

    def progress(r: analysis.Report) -> None:
        done = r.analyzed + r.failed
        if done and (done % 25 == 0 or done == r.total):
            rate = done / max(time.monotonic() - started, 1e-9)
            eta = (r.total - done) / rate / 60
            log.info("%d/%d games (%.1f/s, ~%.0f min left)", done, r.total, rate, eta)

    try:
        with analysis.analysis_lock(cfg.db_path):
            report = analysis.analyze(
                conn,
                cfg.db_path,
                depth=cfg.analysis_depth,
                evaluator_factory=lambda: analysis.StockfishEvaluator(
                    cfg.stockfish_path, cfg.analysis_depth, cfg.analysis_hash_mb
                ),
                workers=args.workers or cfg.analysis_workers,
                account_id=None if args.account is None else account_arg(conn, args.account),
                since=jobs.since_for(args.years),
                limit=args.limit,
                progress=progress,
            )
    except analysis.AnalysisRunning as exc:
        print(exc, file=sys.stderr)
        return 1
    log.info(
        "analyzed %d games (%d failed), reclassified %d, %d positions searched, %.0fs",
        report.analyzed, report.failed, report.reclassified,
        report.positions_searched, report.seconds,
    )
    return 1 if report.failed else 0


def run_report(cfg: config.Config, conn, args) -> int:
    from . import insights, openings

    labeled = openings.label_games(conn)
    if labeled:
        print(f"named the opening of {labeled} games")
    analysis.reclassify(conn, analysis.analysis_key(cfg.analysis_depth))
    f = insights.Filter(
        accounts=() if args.account is None else (account_arg(conn, args.account),),
        time_class=args.time_class, color=args.color, days=args.days,
        decisive=args.decisive,
        classes=insights.ALL_BAD if args.inaccuracies else insights.BAD,
        eval_key=analysis.analysis_key(cfg.analysis_depth),
    )
    s = insights.summary(conn, f)
    if not s["games"]:
        print("no analyzed games match")
        return 1
    print(f"{s['games']} analyzed games: accuracy {s['accuracy']:.1f}%, score {100 * s['score']:.0f}%, "
          f"{s['bad_per_game']:.2f} mistakes/game ({s['blunders']:.2f} blunders)\n")

    print("REPEATED MISTAKES (same position, same move)")
    print(f"  {'move':<8}{'best':<8}{'won':>9}{'avg loss':>10}{'ply':>5}  kind")
    for r in insights.repeats(conn, f, limit=args.top):
        print(f"  {r['move_san']:<8}{r['best_san'] or '?':<8}{r['won']:>4}/{r['played']:<4}"
              f"{r['avg_loss']:>10.1f}{r['ply']:>5}  {r['kind']}")

    print("\nTROUBLE SPOTS (same position, different wrong moves)")
    for r in insights.trouble_spots(conn, f, limit=min(args.top, 10)):
        print(f"  ply {r['ply']:>3}: wrong in {r['games']}, won {r['won']}/{r['reached']}, played "
              f"{r['moves_played']}; best {r['best_san']}")

    print("\nOPENINGS")
    print(f"  {'opening':<34}{'color':<7}{'games':>6}{'score':>7}{'acc':>6}{'out of book':>13}")
    for r in insights.openings(conn, f)[: args.top]:
        acc = f"{r['accuracy']:.1f}" if r["accuracy"] else "-"
        loss = f"{r['exit_win']:.0f}%" if r["exit_win"] is not None else "-"
        print(f"  {r['line'][:33]:<34}{r['color']:<7}{r['games']:>6}{100 * r['score']:>6.0f}%"
              f"{acc:>6}{loss:>13}")

    for dim in ("phase", "time_trouble", "piece", "time_class"):
        cells = ", ".join(
            f"{r['bucket']}: {r['bad_per_100']:.1f}" for r in insights.breakdown(conn, f, dim)
        )
        print(f"\nmistakes per 100 moves by {dim}: {cells}")
    return 0


def run_validate(cfg: config.Config, conn) -> int:
    fetched = ingest.backfill_lichess_judgments(conn, new_session(), cfg)
    if fetched:
        print(f"fetched lichess judgments for {fetched} games")
    v = analysis.validate(conn, analysis.analysis_key(cfg.analysis_depth))
    if not v.games:
        print("no analyzed games that lichess also analyzed")
        return 1
    print(f"{v.games} games lichess analyzed\n")
    print_confusion("RULES: our classifier on lichess's evals vs lichess's judgments", v.rules)
    print_confusion("ENGINE: our full analysis vs lichess's judgments", v.engine)
    return 0


def print_confusion(title: str, counts: dict) -> None:
    labels = ["-", "inaccuracy", "mistake", "blunder"]
    print(title)
    print(f"  {'lichess/ours':<14}" + "".join(f"{l:>12}" for l in labels))
    for theirs in labels:
        print(f"  {theirs:<14}" + "".join(f"{counts.get((theirs, o), 0):>12}" for o in labels))
    total = sum(counts.values())
    agree = sum(n for (a, b), n in counts.items() if a == b)
    print(f"  exact agreement {agree}/{total} ({100 * agree / max(total, 1):.1f}%)")
    for label in labels[1:]:
        theirs_n = sum(n for (a, _), n in counts.items() if a == label)
        ours_n = sum(n for (_, b), n in counts.items() if b == label)
        print(f"  {label:<11} lichess {theirs_n:>5}  ours {ours_n:>5}  both {counts.get((label, label), 0):>5}")
    print()


if __name__ == "__main__":
    sys.exit(main())
