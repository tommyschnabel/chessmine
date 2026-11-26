"""CLI: python -m chessmine {ingest,accounts,web}"""

from __future__ import annotations

import argparse
import logging
import sys

from . import config, db, ingest
from .sources.common import new_session


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="chessmine")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ingest = sub.add_parser("ingest", help="fetch new games for tracked accounts")
    p_ingest.add_argument("--player", help="only this player's accounts")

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
    elif args.command == "accounts":
        ingest.seed_accounts(conn, cfg)
        for r in db.list_accounts(conn):
            status = f"error: {r['last_error']}" if r["last_error"] else ""
            print(
                f"{r['player']:<16} {r['site']:<9} {r['username']:<24} "
                f"{r['games']:>6} games  [{r['source']}] {status}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
