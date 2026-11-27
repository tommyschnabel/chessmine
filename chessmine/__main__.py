"""CLI: python -m chessmine {ingest,analyze,worker,validate,accounts,web}"""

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
    p_ingest.add_argument("--player", help="only this player's accounts")

    p_an = sub.add_parser("analyze", help="run Stockfish over games not yet analysed")
    p_an.add_argument("--player", help="only this player's games")
    p_an.add_argument("--limit", type=int, help="at most this many games (newest first)")
    p_an.add_argument("--workers", type=int, help="engine processes (default ANALYSIS_WORKERS)")

    p_worker = sub.add_parser("worker", help="loop forever: ingest, then analyze, then sleep")
    p_worker.add_argument("--interval", type=int, default=3600, help="seconds between runs")

    sub.add_parser("validate", help="compare our judgements with lichess's own analysis")

    sub.add_parser("accounts", help="list tracked accounts and game counts")

    p_web = sub.add_parser("web", help="run the web UI")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=8000)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg = config.load()
    if args.command == "web":
        import uvicorn

        from .web.app import create_app

        uvicorn.run(create_app(cfg), host=args.host, port=args.port, proxy_headers=True)
        return 0

    conn = db.connect(cfg.db_path)

    if args.command == "ingest":
        if not cfg.accounts and not conn.execute("SELECT 1 FROM accounts").fetchone():
            print("no accounts: set CHESS_ACCOUNTS", file=sys.stderr)
            return 2
        ingest.sync_all(conn, new_session(), cfg, player=args.player)
    elif args.command == "analyze":
        return run_analyze(cfg, conn, args)
    elif args.command == "worker":
        return run_worker(cfg, conn, args.interval)
    elif args.command == "validate":
        return run_validate(cfg, conn)
    elif args.command == "accounts":
        ingest.seed_accounts(conn, cfg)
        for r in db.list_accounts(conn):
            status = f"error: {r['last_error']}" if r["last_error"] else ""
            print(
                f"{r['player']:<16} {r['site']:<9} {r['username']:<24} "
                f"{r['games']:>6} games  [{r['source']}] {status}"
            )
    return 0


def run_analyze(cfg: config.Config, conn, args) -> int:
    log = logging.getLogger("chessmine.analyze")
    started = [0.0]

    def progress(done: int, total: int) -> None:
        import time

        if not started[0]:
            started[0] = time.monotonic()
        if done % 25 == 0 or done == total:
            rate = done / max(time.monotonic() - started[0], 1e-9)
            eta = (total - done) / rate / 60 if rate else 0
            log.info("%d/%d games (%.1f/s, ~%.0f min left)", done, total, rate, eta)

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
                player=args.player,
                limit=args.limit,
                progress=progress,
            )
    except analysis.AnalysisRunning as exc:
        print(exc, file=sys.stderr)
        return 1
    log.info(
        "analysed %d games (%d failed), reclassified %d, %d positions searched, %.0fs",
        report.analyzed, report.failed, report.reclassified,
        report.positions_searched, report.seconds,
    )
    return 1 if report.failed else 0


def run_worker(cfg: config.Config, conn, interval: int) -> int:
    """Ingest then analyse, forever. A failed pass is logged and retried next time.

    Analysis only touches games not yet analysed under the current settings,
    so after the first backfill each pass is quick.
    """
    import time

    log = logging.getLogger("chessmine.worker")
    no_limits = argparse.Namespace(player=None, limit=None, workers=None)
    while True:
        try:
            report = ingest.sync_all(conn, new_session(), cfg)
            log.info("ingest: %d new games, %d accounts failed",
                     sum(report.added.values()), len(report.errors))
            run_analyze(cfg, conn, no_limits)
        except Exception:
            log.exception("worker pass failed")
        log.info("sleeping %ds", interval)
        time.sleep(interval)


def run_validate(cfg: config.Config, conn) -> int:
    fetched = ingest.backfill_lichess_judgements(conn, new_session(), cfg)
    if fetched:
        print(f"fetched lichess judgements for {fetched} games")
    v = analysis.validate(conn, analysis.analysis_key(cfg.analysis_depth))
    if not v.games:
        print("no analysed games that lichess also analysed")
        return 1
    print(f"{v.games} games lichess analysed\n")
    print_confusion("RULES: our classifier on lichess's evals vs lichess's judgements", v.rules)
    print_confusion("ENGINE: our full analysis vs lichess's judgements", v.engine)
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
