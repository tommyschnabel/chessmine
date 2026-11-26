"""CLI: python -m chessmine {ingest,accounts}"""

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

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg = config.load()
    conn = db.connect(cfg.db_path)

    if args.command == "ingest":
        if not cfg.accounts and not conn.execute("SELECT 1 FROM accounts").fetchone():
            print("no accounts: set CHESS_ACCOUNTS", file=sys.stderr)
            return 2
        ingest.sync_all(conn, new_session(), cfg, player=args.player)
    elif args.command == "accounts":
        ingest.seed_accounts(conn, cfg)
        rows = conn.execute(
            """
            SELECT a.player, a.site, a.username, COUNT(g.id) AS games, s.cursor
            FROM accounts a
            LEFT JOIN games g ON g.account_id = a.id
            LEFT JOIN sync_state s ON s.account_id = a.id
            GROUP BY a.id ORDER BY a.player, a.site, a.username
            """
        ).fetchall()
        for r in rows:
            print(f"{r['player']:<16} {r['site']:<9} {r['username']:<24} {r['games']:>6} games")
    return 0


if __name__ == "__main__":
    sys.exit(main())
