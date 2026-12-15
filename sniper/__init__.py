"""Juiced Sports Cards deal scanner (sports-card-sniper).

Modules:
    config    - settings.yaml / watchlist.yaml loading with defaults
    http      - retrying HTTP helper with backoff
    ebay      - eBay Browse API client + per-run / per-day call budget
    parser    - title -> CardIdentity (player, year, set, parallel, serial, grade ...)
    queries   - query planner (players, card types, serials, sloppy listings, lots) with rotation
    pricing   - pluggable comp providers + cache (active asks, SoldComps.io, manual comps)
    profit    - fees / tax / shipping / ROI / max bid & max offer
    scoring   - 0-100 deal score, capped by pricing confidence
    alerts    - Telegram formatting, tiers, dedupe
    db        - SQLite history (listings, prices, comps, scores, alerts, query stats)
    monitor   - last call pings, final prices, grade flips, weekly recap
    pipeline  - one scan run, live or dry-run against fixtures
"""

__version__ = "2.0.0"
