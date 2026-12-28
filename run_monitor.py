"""
ACNABIN Tender Monitor — one monitoring run.

    python run_monitor.py                      # all enabled sources
    python run_monitor.py --source src_07_sonali_tender --source src_ngo_04_actionaid_bangladesh
    python run_monitor.py --sector NGO
    python run_monitor.py --no-epaper              # hourly run
    python run_monitor.py --epaper                 # daily newspaper run
    python run_monitor.py --pc-browser             # only the Cloudflare-protected papers (Jugantor, Pratidin)

Writes to Supabase when SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY are set; otherwise
writes data/local_run.json. Prints a summary including every source that failed.
"""

import argparse
import asyncio
import os
import sys

from app.utils.config import ConfigError, config
from app.utils.logging import logger


MIN_NEWSPAPER_MINUTES = 60.0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one ACNABIN tender monitoring cycle")
    parser.add_argument("--source", action="append", help="Only crawl this source id (repeatable)")
    parser.add_argument("--sector", choices=["BANK", "NGO", "IT"], help="Only crawl sources of this sector")
    parser.add_argument("--local", action="store_true", help="Do not write to Supabase; write data/local_run.json")
    kind = parser.add_mutually_exclusive_group()
    kind.add_argument("--epaper", dest="epaper", action="store_const", const=True,
                      help="Only newspaper e-paper sources (slow: every page is read by Gemini)")
    kind.add_argument("--no-epaper", dest="epaper", action="store_const", const=False,
                      help="Skip newspaper e-paper sources")
    parser.add_argument("--paper-group", metavar="K/N",
                        help="With --epaper: only the K-th of N shares of the newspapers (parallel GitHub jobs)")
    parser.add_argument("--pc-browser", action="store_true",
                        help="Newspapers that need a PC in Bangladesh: those read in Chrome (pc_browser) and those that "
                             "refuse GitHub's servers (local_pc)")
    parser.add_argument("--office-pc", action="store_true",
                        help="Only sources marked office_pc: sites that do not answer GitHub's servers but load normally "
                             "from a PC in Bangladesh (run hourly by the Windows task from scripts/install_office_pc_task.ps1)")
    parser.add_argument("--run-type", default=None,
                        help="Label stored in the runs table (default 'monitor'; 'office_pc' for the office PC task, "
                             "which GitHub uses as the PC's heartbeat)")
    args = parser.parse_args()
    run_type = args.run_type or ("office_pc" if args.office_pc else "monitor")
    group = None
    if args.paper_group:
        k, _, n = args.paper_group.partition("/")
        if not (args.epaper and k.isdigit() and n.isdigit() and 1 <= int(k) <= int(n)):
            parser.error("--paper-group needs --epaper and K/N with 1 <= K <= N")
        group = (int(k), int(n))
    if args.epaper or args.pc_browser:
        # Newspapers need far longer than the web pages: RUN_TIME_BUDGET_MINUTES=4 in a PC's .env cut every
        # morning's Jugantor / Pratidin read off after about 3.5 minutes.
        os.environ["RUN_TIME_BUDGET_MINUTES"] = str(max(MIN_NEWSPAPER_MINUTES, config.run_time_budget_minutes))
    if args.pc_browser:
        from app.crawler import pc_browser
        os.environ[pc_browser.ENV_FLAG] = "1"
        args.source = [s["id"] for s in config.sources if (s.get("pc_browser") or s.get("local_pc")) and s.get("enabled", True)]
    if args.office_pc:
        args.source = [s["id"] for s in config.sources if s.get("office_pc") and s.get("enabled", True)]

    try:
        config.validate()
    except ConfigError as e:
        logger.critical(f"Configuration error: {e}")
        return 1

    from app.db.supabase import Store
    from app.pipeline import Monitor

    store = Store()
    if args.local:
        store.client = None
    blocked = store.blocked_reason()
    if blocked:
        # Nothing can be read or stored, so nothing new can be recognised: say so plainly instead of crawling for nothing
        logger.critical(f"The database refuses all requests: {blocked}")
        if run_type != "bdjobs" and os.getenv("GITHUB_ACTIONS") == "true":   # BDJobs and the office PC run every 5-10 min
            asyncio.run(Monitor(store, run_type=run_type).alerter.send_status(
                "❌ Tender agent STOPPED: the Supabase database is blocked because its plan limit is used up. "
                "No tender is being checked or alerted. Upgrade the Supabase plan, or wait for the monthly limit to reset."))
        return 1
    if run_type == "office_pc" and args.office_pc:
        # The office PC task fires every 10 minutes; at night (19:00-09:00 Dhaka) it reads once an hour
        from datetime import datetime, timedelta, timezone
        from app.pipeline import _to_dt, is_night
        last = _to_dt(store.last_run_start("office_pc"))
        if is_night() and last and datetime.now(timezone.utc) - last < timedelta(minutes=55):
            logger.info("Night hours: the office PC reads once an hour; skipping this run")
            return 0
    monitor = Monitor(store, run_type=run_type)
    try:
        stats = asyncio.run(monitor.run(args.source, sector=args.sector, epaper=args.epaper, group=group))
    except Exception as e:
        # Tell Telegram that this run crashed (the normal per-run report is sent at the end of monitor.run)
        asyncio.run(monitor.report_run([], args.epaper, crashed=f"{type(e).__name__}: {e}"))
        raise

    print("\n=== ACNABIN Tender Monitor — run summary ===")
    for key, value in stats.items():
        print(f"  {key:18} {value}")
    failed = [s for s in monitor.source_results if not s["ok"]]
    if failed:
        print(f"\nSources with errors ({len(failed)}):")
        for s in sorted(failed, key=lambda r: r["source_id"]):
            print(f"  {s['source_id']:45} {s['error']}  {s['url']}")
    if not store.is_connected:
        print(f"\nLocal results written to {store.write_local_snapshot()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
