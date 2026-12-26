"""Command line entry point: `oddly <command>`."""

from __future__ import annotations

import argparse
import logging
from contextlib import ExitStack
from datetime import date
from pathlib import Path

from oddly import db
from oddly.config import PROJECT_ROOT, config_file, init_config, load_sources
from oddly.ingest.backfill import run_backfill
from oddly.ingest.cache import RawCache
from oddly.ingest.data_api import DataApiClient
from oddly.ingest.gamma import GammaClient
from oddly.ingest.http import CachedJsonClient
from oddly.ingest.pipeline import (
    ingest_market_trades,
    ingest_markets,
    ingest_wallet_trades,
    markets_missing_for_wallets,
    wallets_with_large_positions,
)


def _resolve(path):
    return path if path.is_absolute() else PROJECT_ROOT / path


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="oddly", description="Oddly: an anomaly detector for Polymarket")
    p.add_argument("--config", default=None, help="path to sources.yaml")
    p.add_argument("--db", default=None, help="DuckDB path (default from config)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    it = sub.add_parser("init", help="copy the default config files into DIR/config for editing")
    it.add_argument("dir", nargs="?", default=".", help="default: the current directory")

    m = sub.add_parser("ingest-market", help="market metadata + taker trades from the APIs")
    m.add_argument("condition_ids", nargs="*")
    m.add_argument("--from-file", default=None, help="file with one condition id per line (e.g. from find-surprises)")
    m.add_argument("--refresh", action="store_true", help="re-fetch even if cached")
    m.add_argument(
        "--wallet-histories-min-usdc", type=float, default=None, metavar="USDC",
        help="also load the full history of every wallet that bought at least this much in the market",
    )  # fmt: skip
    m.add_argument(
        "--wallet-histories-for-rule1", action="store_true",
        help="load full histories only for wallets rule 1 could flag (thresholds from rules.yaml); "
             "rule 2 needs none",
    )  # fmt: skip
    m.add_argument(
        "--max-wallet-pages", type=int, default=20,
        help="page limit (1,000 trades each) per wallet history; longer ones stay marked incomplete",
    )  # fmt: skip

    w = sub.add_parser("ingest-wallet", help="a wallet's full trade history from the Data API")
    w.add_argument("wallets", nargs="*")
    w.add_argument("--from-file", help="file with one wallet address per line")
    w.add_argument("--refresh", action="store_true")
    w.add_argument("--max-pages", type=int, default=None, help="stop a wallet after this many pages")
    w.add_argument(
        "--with-markets", action="store_true",
        help="also fetch metadata of every market these wallets traded that is not stored yet "
        "(rule 3 needs it to know which positions won)",
    )  # fmt: skip

    b = sub.add_parser("backfill", help="load historical fills from the Envio dataset")
    b.add_argument("--from", dest="start", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    b.add_argument("--to", dest="end", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    b.add_argument("--source", default=None, help="hf:// URL or local mirror directory")
    b.add_argument("--condition", action="append", dest="conditions", help="limit to these markets")

    fs = sub.add_parser("find-surprises", help="list resolved markets whose winner was a long shot just before the outcome became known")
    fs.add_argument("--end-from", default=None, help="market end date from, YYYY-MM-DD")
    fs.add_argument("--end-to", default=None, help="market end date to, YYYY-MM-DD")
    fs.add_argument("--from-file", default=None, help="screen exactly these condition ids (e.g. from build-frame)")
    fs.add_argument("--min-volume-shares", type=float, default=None, help="Gamma volume is in shares, not USDC")
    fs.add_argument("--max-scan", type=int, default=200, help="at most this many price-series requests")
    fs.add_argument("--max-price", type=float, default=None, help="default: rule 2 max_entry_price")
    fs.add_argument("--lookback-hours", type=float, default=None, help="default: rule 2 window_hours")
    fs.add_argument("--threshold", type=float, default=None, help="default: rule 2 price_decided_threshold")
    fs.add_argument("--save", default=None, help="write condition ids here (one per line) plus a .json sidecar")
    fs.add_argument("--save-controls", default=None, help="also write a random sample of scanned non-surprise markets here")
    fs.add_argument("--controls", type=int, default=100, help="size of the control sample")
    fs.add_argument("--seed", type=int, default=0, help="seed for the control sample")

    bt = sub.add_parser("backtest", help="run the rules over stored data and write a report")
    bt.add_argument("--rules", default=None, help="rules.yaml (default config/rules.yaml)")
    bt.add_argument("--only", action="append", help="run only this rule id (repeatable)")
    bt.add_argument("--from", dest="start", type=date.fromisoformat, default=None, help="YYYY-MM-DD")
    bt.add_argument("--to", dest="end", type=date.fromisoformat, default=None, help="YYYY-MM-DD (exclusive)")
    bt.add_argument("--condition", action="append", dest="conditions", help="limit to these markets")
    bt.add_argument("--out", default=None, help="report directory (default data/reports/<run_id>)")
    bt.add_argument("--top", type=int, default=20, help="rows in the top markets/wallets tables")

    lv = sub.add_parser("live", help="daily review queue: screen recently resolved markets, load surprises, run the rules")
    lv.add_argument("--days", type=int, default=7, help="markets whose end date is in the last N days")
    lv.add_argument("--now", default=None, help="ISO date-time to use as 'now' (default: current UTC time)")
    lv.add_argument("--max-scan", type=int, default=None, help="at most this many price-history requests")
    lv.add_argument("--rules", default=None, help="rules.yaml (default config/rules.yaml)")
    lv.add_argument("--frame-config", default=None, help="frame.yaml (default config/frame.yaml)")
    lv.add_argument("--story-template", default=None, help="live story with {placeholders} (docs/demo/live.yaml)")
    lv.add_argument("--story-out", default=None, help="write the filled story here, for export-site --story")

    wt = sub.add_parser("watch", help="watch list: large cheap buys in open markets, scored once they resolve")
    wt.add_argument("--now", default=None, help="ISO date-time to use as 'now' (default: current UTC time)")
    wt.add_argument("--max-markets", type=int, default=None, help="watch at most this many markets (for tests)")
    wt.add_argument("--watch-config", default=None, help="watch.yaml (default config/watch.yaml)")
    wt.add_argument("--frame-config", default=None, help="frame.yaml (default config/frame.yaml)")
    wt.add_argument("--site-out", default=None, help="also write the public watch page (market level) here")

    bf = sub.add_parser("build-frame", help="list the markets a backtest speaks for and draw a seeded sample")
    bf.add_argument("--end-from", required=True, help="market end date from, YYYY-MM-DD")
    bf.add_argument("--end-to", required=True, help="market end date to, YYYY-MM-DD (inclusive)")
    bf.add_argument("--frame-config", default=None, help="frame.yaml (default config/frame.yaml)")
    bf.add_argument("--sample", type=int, required=True, help="sample size")
    bf.add_argument("--seed", type=int, default=0)
    bf.add_argument("--save", required=True, help="write the sampled ids here (+ .json with frame counts)")
    bf.add_argument(
        "--from-cache", action="store_true",
        help="build the frame from the stored /markets/keyset pages instead of listing Gamma again",
    )  # fmt: skip

    cs = sub.add_parser(
        "compare-strata",
        help="weight backtests over several market samples to the population; rule 2 winners vs losers",
    )
    cs.add_argument(
        "--stratum", nargs=3, action="append", required=True, metavar=("NAME", "DB", "SHARE"),
        help="a sample: name, DuckDB path, share of the scanned population it stands for (e.g. 91/3000)",
    )  # fmt: skip
    cs.add_argument(
        "--markets", nargs=2, action="append", default=[], metavar=("NAME", "FILE"),
        help="restrict stratum NAME to the condition ids in FILE (one per line), e.g. a random subset "
             "whose wallet histories were loaded; its weight per market follows",
    )  # fmt: skip
    cs.add_argument("--rules", default=None, help="rules.yaml (default config/rules.yaml)")
    cs.add_argument("--out", required=True, help="report directory")
    cs.add_argument("--reps", type=int, default=1000, help="bootstrap repetitions")
    cs.add_argument("--seed", type=int, default=0, help="bootstrap seed")
    cs.add_argument(
        "--entry-price", nargs=2, type=float, default=None, metavar=("LOW", "HIGH"),
        help="compare late positions with average entry price in [LOW, HIGH) instead of rule 2's band "
             "(below max_entry_price); rule 2's alerts and calibration are unchanged",
    )  # fmt: skip

    ec = sub.add_parser("eval-cases", help="check whether the rules flag publicly reported cases (market level)")
    ec.add_argument("--cases", default=str(config_file("known_cases.yaml")))
    ec.add_argument("--reference", action="append", default=[], metavar="NAME=DB",
                    help="database whose latest run's alerts the case scores are ranked against (repeatable)")
    ec.add_argument("--out", default=str(PROJECT_ROOT / "data" / "reports" / "cases"))
    ec.add_argument("--rules", default=None)
    sv = sub.add_parser("serve", help="read-only dashboard: alert list, alert detail, market view")
    sv.add_argument("--rules", default=None, help="rules.yaml for the market view's risk score (default config/rules.yaml)")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)

    ex = sub.add_parser("export-site", help="static HTML demo of the top alerts (e.g. for GitHub Pages)")
    ex.add_argument("--sample", action="append", required=True, metavar="NAME=DB",
                    help="a database to take alerts from; repeat to merge several")  # fmt: skip
    ex.add_argument("--out", required=True, help="output directory (replaced)")
    ex.add_argument("--top", type=int, default=150, help="number of alerts to export")
    ex.add_argument("--no-mask", action="store_true", help="keep real wallet addresses and tx / trade ids")
    ex.add_argument("--salt", default="oddly-demo", help="salt for the wallet pseudonyms")
    ex.add_argument("--rules", default=None, help="rules.yaml for the market risk score")
    ex.add_argument("--link", action="append", default=[], metavar="TEXT=URL", help="header link; repeatable")
    ex.add_argument("--intro", default="", help="intro paragraph on the alert list")
    ex.add_argument("--story", default=None, help="landing-page story file (e.g. docs/demo/story.yaml)")

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    if args.cmd == "init":
        target = Path(args.dir)
        written = init_config(target)
        for f in written:
            print(f"wrote {f}")
        print(f"{len(written)} new file(s) in {target / 'config'}; existing files were left as they are")
        return
    cfg = load_sources(args.config) if args.config else load_sources()
    if args.cmd == "compare-strata":
        _compare_strata(args, p)
        return
    if args.cmd == "export-site":
        from oddly.ui.site import Source, export_site

        def pair(v: str, what: str) -> tuple[str, str]:
            if "=" not in v:
                p.error(f"{what} must look like NAME=VALUE, got {v!r}")
            return tuple(v.split("=", 1))  # type: ignore[return-value]

        sources = [Source(n, Path(d)) for n, d in (pair(v, "--sample") for v in args.sample)]
        res = export_site(
            sources, Path(args.out), top=args.top, mask=not args.no_mask, salt=args.salt,
            rules_path=args.rules, links=dict(pair(v, "--link") for v in args.link), intro=args.intro,
            story_path=args.story,
        )  # fmt: skip
        print(f"wrote {res['alerts']} alert pages, {res['markets']} market pages and {res['cards']} cards to {args.out}")
        return
    if args.cmd == "serve":  # read-only: opens the DB without the schema/write connection
        import uvicorn

        from oddly.ui.app import create_app

        path = args.db or _resolve(cfg.database.path)
        print(f"serving {path} at http://{args.host}:{args.port}")
        uvicorn.run(create_app(path, args.rules), host=args.host, port=args.port, log_level="warning")
        return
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

    if args.cmd == "eval-cases":
        _eval_cases(con, args, p)
        return

    cache = RawCache(_resolve(cfg.cache.raw_dir))
    with ExitStack() as stack:
        data_http = stack.enter_context(CachedJsonClient(
            cfg.data_api.base_url, cache,
            min_interval_seconds=cfg.data_api.min_interval_seconds, max_retries=cfg.data_api.max_retries,
        ))  # fmt: skip
        data_api = DataApiClient(data_http, cfg.data_api.page_size)
        if args.cmd == "find-surprises":
            if not args.from_file and not (args.end_from and args.end_to):
                p.error("find-surprises needs --from-file or both --end-from and --end-to")
            _find_surprises(args, cfg, cache, data_api, stack)
            return
        if args.cmd == "build-frame":
            _build_frame(args, cfg, cache, stack)
            return
        if args.cmd == "watch":
            _watch(args, cfg, cache, stack, con, data_api)
            print(f"HTTP requests sent: {data_http.requests_sent} (data api)")
            return
        if args.cmd == "live":
            _live(args, cfg, cache, stack, con, data_api)
            print(f"HTTP requests sent: {data_http.requests_sent} (data api)")
            return
        if args.cmd == "ingest-market":
            if args.from_file:
                args.condition_ids += [
                    ln.strip() for ln in Path(args.from_file).read_text().splitlines() if ln.strip()
                ]
            if not args.condition_ids:
                p.error("ingest-market needs condition ids or --from-file")
            gamma_http = stack.enter_context(CachedJsonClient(
                cfg.gamma_api.base_url, cache,
                min_interval_seconds=cfg.gamma_api.min_interval_seconds, max_retries=cfg.gamma_api.max_retries,
            ))  # fmt: skip
            gamma = GammaClient(gamma_http, cfg.gamma_api.page_size, cfg.gamma_api.condition_ids_per_request)
            rule1 = None
            if args.wallet_histories_for_rule1:
                from oddly.rules import load_rules

                rule1 = next(iter(load_rules(only=["fresh_wallet_single_market"]).rules))
            n = ingest_markets(con, gamma, data_api, args.condition_ids, refresh=args.refresh)
            print(f"{n} markets stored")
            for cid in args.condition_ids:
                offered, inserted = ingest_market_trades(con, data_api, cid, refresh=args.refresh)
                print(f"{cid}: {inserted} new trades ({offered} fetched)")
                wallets = None
                if args.wallet_histories_for_rule1:
                    wallets = rule1.history_candidates(con, cid)
                elif args.wallet_histories_min_usdc is not None:
                    wallets = wallets_with_large_positions(con, cid, args.wallet_histories_min_usdc)
                if wallets is not None:
                    complete = sum(
                        ingest_wallet_trades(con, data_api, w, refresh=args.refresh,
                                             max_pages=args.max_wallet_pages)[2]
                        for w in wallets
                    )  # fmt: skip
                    print(f"{cid}: {len(wallets)} wallet histories loaded, {complete} complete")
        elif args.cmd == "ingest-wallet":
            if args.from_file:
                args.wallets += [ln.strip() for ln in Path(args.from_file).read_text().splitlines() if ln.strip()]
            if not args.wallets:
                p.error("ingest-wallet needs wallets or --from-file")
            for wallet in args.wallets:
                offered, inserted, complete = ingest_wallet_trades(
                    con, data_api, wallet, refresh=args.refresh, max_pages=args.max_pages
                )
                note = "" if complete else f" (stopped at {args.max_pages} pages; history marked incomplete)"
                print(f"{wallet}: {inserted} new trades ({offered} fetched){note}")
            if args.with_markets:
                missing = markets_missing_for_wallets(con, args.wallets)
                gamma_http = stack.enter_context(CachedJsonClient(
                    cfg.gamma_api.base_url, cache,
                    min_interval_seconds=cfg.gamma_api.min_interval_seconds, max_retries=cfg.gamma_api.max_retries,
                ))  # fmt: skip
                gamma = GammaClient(gamma_http, cfg.gamma_api.page_size, cfg.gamma_api.condition_ids_per_request)
                n = ingest_markets(con, gamma, data_api, missing, refresh=args.refresh) if missing else 0
                print(f"{len(missing)} markets missing, {n} stored")
        print(f"HTTP requests sent: {data_http.requests_sent} (data api)")


def _find_surprises(args, cfg, cache, data_api, stack) -> None:
    from oddly.backtest.surprises import find_surprises, sample_controls, save_controls, save_surprises, scan_markets
    from oddly.rules import load_rules

    r2 = next(r for r in load_rules(only=["pre_resolution_concentration"]).rules)
    max_price = args.max_price if args.max_price is not None else r2.config.max_entry_price
    lookback = args.lookback_hours if args.lookback_hours is not None else r2.config.window_hours
    threshold = args.threshold if args.threshold is not None else r2.config.price_decided_threshold
    gamma_http = stack.enter_context(CachedJsonClient(
        cfg.gamma_api.base_url, cache,
        min_interval_seconds=cfg.gamma_api.min_interval_seconds, max_retries=cfg.gamma_api.max_retries,
    ))  # fmt: skip
    gamma = GammaClient(gamma_http, cfg.gamma_api.page_size, cfg.gamma_api.condition_ids_per_request)
    print(f"winner < {max_price} within {lookback:g}h before it first held >= {threshold} until resolution")
    scanned, found, others = 0, [], []
    if args.from_file:
        ids = [ln.strip().lower() for ln in Path(args.from_file).read_text().splitlines() if ln.strip()]
        by_id = {r["conditionId"].lower(): r for r in gamma.markets_by_condition(ids)}
        missing = [c for c in ids if c not in by_id]
        if missing:
            print(f"note: {len(missing)} ids not returned by Gamma")
        results = scan_markets(
            [by_id[c] for c in ids if c in by_id], data_api,
            max_price=max_price, lookback_hours=lookback, threshold=threshold,
        )  # fmt: skip
    else:
        results = find_surprises(
            gamma, data_api, end_date_min=args.end_from, end_date_max=args.end_to,
            max_price=max_price, lookback_hours=lookback, threshold=threshold,
            min_volume_shares=args.min_volume_shares, max_scan=args.max_scan,
        )  # fmt: skip
    for row, s in results:
        scanned += 1
        if s is None:
            others.append(row["conditionId"].lower())
        if s:
            found.append(s)
            print(f"{s.condition_id}  min {s.min_price_before:.3f}  decided {s.deciding_time:%Y-%m-%d %H:%M}  "
                  f"{s.winning_outcome!r}  {(s.question or '')[:70]}")
    print(f"{len(found)} surprise markets out of {scanned} scanned")
    if args.save:
        save_surprises(args.save, found)
        print(f"saved to {args.save} (+ .json)")
    if args.save_controls:
        controls = sample_controls(others, args.controls, args.seed)
        save_controls(args.save_controls, controls, seed=args.seed, scanned=scanned, surprises=len(found))
        print(f"{len(controls)} control markets (seed {args.seed}) saved to {args.save_controls} (+ .json)")


def _live(args, cfg, cache, stack, con, data_api) -> None:
    from datetime import UTC, datetime

    from oddly.backtest.frame import load_frame_config
    from oddly.ingest.gamma import GammaClient
    from oddly.live import run_live
    from oddly.rules import load_rules

    gamma_http = stack.enter_context(CachedJsonClient(
        cfg.gamma_api.base_url, cache,
        min_interval_seconds=cfg.gamma_api.min_interval_seconds, max_retries=cfg.gamma_api.max_retries,
    ))  # fmt: skip
    gamma = GammaClient(gamma_http, cfg.gamma_api.page_size, cfg.gamma_api.condition_ids_per_request)
    loaded = load_rules(args.rules) if args.rules else load_rules()
    frame_cfg, _ = load_frame_config(args.frame_config) if args.frame_config else load_frame_config()
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(UTC).replace(tzinfo=None)
    r = run_live(con, gamma, data_api, loaded, frame_cfg, now=now, days=args.days, max_scan=args.max_scan)
    print(f"listed {r.listed}, in frame {r.in_frame} ({r.already_scanned} scanned before), "
          f"screened {r.scanned}, surprises {len(r.surprises)}")  # fmt: skip
    for k, v in sorted(r.skipped.items()):
        print(f"  not in frame: {k}: {v}")
    print(f"run {r.run.run_id} (rules config {r.run.config_hash}): "
          + ", ".join(f"{k} {v}" for k, v in r.run.per_rule.items()))  # fmt: skip
    if args.story_template and args.story_out:
        import yaml

        from oddly.live import fill_story, live_numbers

        story = fill_story(yaml.safe_load(Path(args.story_template).read_text()),
                           live_numbers(con, r.run, days=args.days, now=now))  # fmt: skip
        Path(args.story_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.story_out).write_text(yaml.safe_dump(story, sort_keys=False, allow_unicode=True))
        print(f"story: {args.story_out}")


def _watch(args, cfg, cache, stack, con, data_api) -> None:
    from datetime import UTC, datetime

    from oddly.backtest.frame import load_frame_config
    from oddly.ingest.gamma import GammaClient
    from oddly.watch import load_watch_config, run_watch, track_record, watch_entries

    gamma_http = stack.enter_context(CachedJsonClient(
        cfg.gamma_api.base_url, cache,
        min_interval_seconds=cfg.gamma_api.min_interval_seconds, max_retries=cfg.gamma_api.max_retries,
    ))  # fmt: skip
    gamma = GammaClient(gamma_http, cfg.gamma_api.page_size, cfg.gamma_api.condition_ids_per_request)
    watch = load_watch_config(args.watch_config) if args.watch_config else load_watch_config()
    frame_cfg, _ = load_frame_config(args.frame_config) if args.frame_config else load_frame_config()
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(UTC).replace(tzinfo=None)
    r = run_watch(con, gamma, data_api, watch, frame_cfg, now=now, max_markets=args.max_markets)
    print(f"listed {r.listed}, in scope {r.in_scope}; {r.batches} batches ({r.truncated_batches} truncated), "
          f"{r.fills} buys in the window, {r.qualifying} qualifying positions, {r.new_entries} new entries")
    for k, v in sorted(r.skipped.items()):
        print(f"  out of scope: {k}: {v}")
    t = track_record(watch_entries(con))
    lift = "n/a" if t["lift"] is None else f"{t['lift']:.2f}"
    ci = "" if not t["lift_90"] else f" (90%: {t['lift_90'][0]:.2f}-{t['lift_90'][1]:.2f})"
    print(f"watch list: {t['entries']} entries, {t['open']} open, {t['resolved']} resolved in "
          f"{t['markets_resolved']} markets: {t['wins']} won vs {t['implied_wins']:.1f} implied, lift {lift}{ci}"
          f" (watch config {watch.config_hash})")
    if args.site_out:
        from oddly.watch import export_watch_page

        print(f"page: {export_watch_page(con, args.site_out, watch, now=now)}")


def _build_frame(args, cfg, cache, stack) -> None:
    from oddly.backtest.frame import build_frame, cached_listing, load_frame_config, save_sample
    from oddly.backtest.surprises import sample_controls

    frame_cfg, frame_yaml = load_frame_config(args.frame_config) if args.frame_config else load_frame_config()
    gamma_http = stack.enter_context(CachedJsonClient(
        cfg.gamma_api.base_url, cache,
        min_interval_seconds=cfg.gamma_api.min_interval_seconds, max_retries=cfg.gamma_api.max_retries,
    ))  # fmt: skip
    gamma = GammaClient(gamma_http, cfg.gamma_api.page_size, cfg.gamma_api.condition_ids_per_request)
    if args.from_cache:
        rows = cached_listing(_resolve(cfg.cache.raw_dir), cfg.gamma_api.base_url)
        frame = build_frame(rows, end_from=args.end_from, end_to=args.end_to, cfg=frame_cfg,
                            stop_after_created_past=None)  # fmt: skip
    else:
        rows = gamma.iter_markets(closed=True, end_date_min=args.end_from, end_date_max=args.end_to)
        frame = build_frame(rows, end_from=args.end_from, end_to=args.end_to, cfg=frame_cfg)
    sample = sample_controls(frame.condition_ids, args.sample, args.seed)
    save_sample(args.save, sample, {
        "end_from": args.end_from, "end_to": args.end_to, "seed": args.seed,
        "listing": "cached /markets/keyset pages" if args.from_cache else "live /markets/keyset",
        "frame_size": len(frame.condition_ids), "sampled": len(sample),
        "counts": dict(frame.counts), "frame_config": frame_yaml,
    })  # fmt: skip
    for k, v in frame.counts.most_common():
        print(f"{k}: {v:,}")
    print(f"{len(sample)} of {len(frame.condition_ids):,} sampled (seed {args.seed}); saved to {args.save} (+ .json)")
    print(f"HTTP requests sent: {gamma_http.requests_sent} (gamma)")


def _backtest(con, args) -> None:
    from datetime import datetime

    from oddly.backtest import build_report, run_rules, write_report
    from oddly.rules import RunWindow, load_rules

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


def _eval_cases(con, args, parser) -> None:
    from oddly.backtest.cases import evaluate, latest_run, load_cases, write_cases_report
    from oddly.backtest.report import DISCLAIMER
    from oddly.rules import load_rules

    refs = []
    for v in args.reference:
        if "=" not in v:
            parser.error(f"--reference must look like NAME=DB, got {v!r}")
        name, path = v.split("=", 1)
        refs.append((name, db.connect(path)))
    run_id = latest_run(con)
    if run_id is None:
        parser.error("no rule run in this database: run `oddly backtest` first")
    loaded = load_rules(args.rules) if args.rules else load_rules()
    report = evaluate(con, loaded, load_cases(args.cases), run_id, refs)
    path = write_cases_report(Path(args.out), report, DISCLAIMER)
    print(f"{report['cases_flagged']} of {len(report['cases'])} cases flagged on the reported outcome; report: {path}")


def _compare_strata(args, parser) -> None:
    from oddly.backtest.strata import Stratum, build_strata_report, parse_share, write_strata_report
    from oddly.rules import load_rules

    shares = []
    for name, _path, share in args.stratum:
        try:
            shares.append(parse_share(share))
        except (ValueError, ZeroDivisionError) as e:
            parser.error(f"stratum {name}: {e}")
    if abs(sum(shares) - 1) > 0.01:
        print(f"note: stratum shares add up to {sum(shares):.3f}, not 1")
    strata = [Stratum(name, db.connect(path), share) for (name, path, _), share in zip(args.stratum, shares, strict=True)]
    names = {s.name: s for s in strata}
    for name, file in args.markets:
        if name not in names:
            parser.error(f"--markets: no stratum named {name}")
        names[name].only_markets = [ln.strip() for ln in Path(file).read_text().splitlines() if ln.strip()]
    loaded = load_rules(args.rules) if args.rules else load_rules()
    band = tuple(args.entry_price) if args.entry_price else None
    if band and not 0 <= band[0] < band[1] <= 1:
        parser.error("--entry-price: need 0 <= LOW < HIGH <= 1")
    report = build_strata_report(strata, loaded, args.reps, args.seed, band=band)
    path = write_strata_report(Path(args.out), report)
    for s in report["strata"]:
        print(f"{s['name']}: {s['resolved_markets']} markets, run {s['run_id']}, "
              f"{s['late_longshot_positions']} late long-shot positions")
    print(f"report: {path}")


if __name__ == "__main__":
    main()
