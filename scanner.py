"""Juiced Sports Cards - eBay sports card deal scanner (entry point).

GitHub Actions runs `python scanner.py` every 15 minutes (triggered by cron-job.org via
workflow_dispatch). All logic lives in the `sniper/` package; settings live in config/*.yaml.

    python scanner.py              live run (needs EBAY_CLIENT_ID, EBAY_CLIENT_SECRET,
                                   TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID; SOLDCOMPS_API_KEY optional)
    python scanner.py --dry-run    offline run against tests/fixtures/dry_run.json, prints alerts
"""
from sniper.pipeline import main

if __name__ == "__main__":
    raise SystemExit(main())
