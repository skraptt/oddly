"""Command line entry point: `pmad <command>`."""

from __future__ import annotations

import argparse
import logging
from contextlib import ExitStack
from datetime import date
from pathlib import Path

from pmad import db
from pmad.config import PROJECT_ROOT, load_sources
from pmad.ingest.backfill import run_backfill
from pmad.ingest.cache import RawCache
from pmad.ingest.data_api import DataApiClient
from pmad.ingest.gamma import GammaClient
from pmad.ingest.http import CachedJsonClient
from pmad.ingest.pipeline import (
    ingest_market_trades,
    ingest_markets,
    ingest_wallet_trades,
    wallets_with_large_positions,
)


def _resolve(path):
    return path if path.is_absolute() else PROJECT_ROOT / path


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="pmad", description="Polymarket anomaly detector")
    p.add_argument("--config", default=None, help="path to sources.yaml")
    p.add_argument("--db", default=None, help="DuckDB path (default from config)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("ingest-market", help="market metadata + taker trades from the APIs")
    m.add_argument("condition_ids", nargs="+")
    m.add_argument("--refresh", action="store_true", help="re-fetch even if cached")
    m.add_argument(
        "--wallet-histories-min-usdc", type=float, default=None, metavar="USDC",
        help="also load the full history of every wallet that bought at least this much in the market",
    )  # fmt: skip
    m.add_argument(
        "--max-wallet-pages", type=int, default=20,
        help="page limit (1,000 trades each) per wallet history; longer ones stay marked incomplete",
    )  # fmt: skip

    w = sub.add_parser("ingest-wallet", help="a wallet's full trade history from the Data API")
    w.add_argument("wallets", nargs="+")
    w.add_argument("--refresh", action="store_true")
    w.add_argument("--max-pages", type=int, default=None, help="stop a wallet after this many pages")

    b = sub.add_parser("backfill", help="load historical fills from the Envio dataset")
    b.add_argument("--from", dest="start", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    b.add_argument("--to", dest="end", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    b.add_argument("--source", default=None, help="hf:// URL or local mirror directory")
    b.add_argument("--condition", action="append", dest="conditions", help="limit to these markets")

    bt = sub.add_parser("backtest", help="run the rules over stored data and write a report")
    bt.add_argument("--rules", default=None, help="rules.yaml (default config/rules.yaml)")
    bt.add_argument("--only", action="append", help="run only this rule id (repeatable)")
    bt.add_argument("--from", dest="start", type=date.fromisoformat, default=None, help="YYYY-MM-DD")
    bt.add_argument("--to", dest="end", type=date.fromisoformat, default=None, help="YYYY-MM-DD (exclusive)")
    bt.add_argument("--condition", action="append", dest="conditions", help="limit to these markets")
    bt.add_argument("--out", default=None, help="report directory (default data/reports/<run_id>)")
    bt.add_argument("--top", type=int, default=20, help="rows in the top markets/wallets tables")

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    cfg = load_sources(args.config) if args.config else load_sources()
    con = db.connect(args.db or _resolve(cfg.database.path))

    if args.cmd == "backfill":
        res = run_backfill(
            con, args.source or cfg.backfill.source, args.start, args.end,
            cfg.backfill.exchange_addresses, condition_ids=args.conditions,
            usdc_decimals=cfg.backfill.usdc_decimals,
        )  # fmt: skip
        print(
            f"months {res.months[0]}..{res.months[-1]}: {res.trades_inserted} new trades "
            f"({res.trades_offered} read), {res.markets_inserted} new markets"
        )
        return

    if args.cmd == "backtest":
        _backtest(con, args)
        return

    cache = RawCache(_resolve(cfg.cache.raw_dir))
    with ExitStack() as stack:
        data_http = stack.enter_context(CachedJsonClient(
            cfg.data_api.base_url, cache,
            min_interval_seconds=cfg.data_api.min_interval_seconds, max_retries=cfg.data_api.max_retries,
        ))  # fmt: skip
        data_api = DataApiClient(data_http, cfg.data_api.page_size)
        if args.cmd == "ingest-market":
            gamma_http = stack.enter_context(CachedJsonClient(
                cfg.gamma_api.base_url, cache,
                min_interval_seconds=cfg.gamma_api.min_interval_seconds, max_retries=cfg.gamma_api.max_retries,
            ))  # fmt: skip
            gamma = GammaClient(gamma_http, cfg.gamma_api.page_size, cfg.gamma_api.condition_ids_per_request)
            n = ingest_markets(con, gamma, data_api, args.condition_ids, refresh=args.refresh)
            print(f"{n} markets stored")
            for cid in args.condition_ids:
                offered, inserted = ingest_market_trades(con, data_api, cid, refresh=args.refresh)
                print(f"{cid}: {inserted} new trades ({offered} fetched)")
                if args.wallet_histories_min_usdc is not None:
                    wallets = wallets_with_large_positions(con, cid, args.wallet_histories_min_usdc)
                    complete = sum(
                        ingest_wallet_trades(con, data_api, w, refresh=args.refresh,
                                             max_pages=args.max_wallet_pages)[2]
                        for w in wallets
                    )  # fmt: skip
                    print(f"{cid}: {len(wallets)} wallet histories loaded, {complete} complete")
        elif args.cmd == "ingest-wallet":
            for wallet in args.wallets:
                offered, inserted, complete = ingest_wallet_trades(
                    con, data_api, wallet, refresh=args.refresh, max_pages=args.max_pages
                )
                note = "" if complete else f" (stopped at {args.max_pages} pages; history marked incomplete)"
                print(f"{wallet}: {inserted} new trades ({offered} fetched){note}")
        print(f"HTTP requests sent: {data_http.requests_sent} (data api)")


def _backtest(con, args) -> None:
    from datetime import datetime

    from pmad.backtest import build_report, run_rules, write_report
    from pmad.rules import RunWindow, load_rules

    loaded = load_rules(args.rules, args.only) if args.rules else load_rules(only=args.only)
    window = RunWindow(
        start=datetime.combine(args.start, datetime.min.time()) if args.start else None,
        end=datetime.combine(args.end, datetime.min.time()) if args.end else None,
        condition_ids=tuple(args.conditions) if args.conditions else None,
    )
    result = run_rules(con, loaded, window)
    report = build_report(con, loaded, result, args.top)
    out = Path(args.out) if args.out else PROJECT_ROOT / "data" / "reports" / result.run_id
    path = write_report(out, report, result)
    for rule_id, n in result.per_rule.items():
        print(f"{rule_id}: {n} alerts")
    print(f"run {result.run_id} (rules config {result.config_hash}); report: {path}")


if __name__ == "__main__":
    main()
