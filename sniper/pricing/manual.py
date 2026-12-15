"""Manual sold comps from config/manual_comps.yaml (real sales Codie looked up himself)."""
from __future__ import annotations

import logging
import statistics
from pathlib import Path

import yaml

from ..parser import CardIdentity, name_key, normalize
from .base import SOLD, PriceEstimate, days_ago, sold_confidence, spread_ratio

log = logging.getLogger(__name__)


class ManualCompsProvider:
    name = "manual comps"
    comp_type = SOLD

    def __init__(self, path: Path, min_comps: int = 3):
        self.min_comps = min_comps
        self.entries: list[dict] = []
        try:
            data = yaml.safe_load(path.read_text()) or []
            self.entries = [e for e in data if isinstance(e, dict) and e.get("sales")]
        except FileNotFoundError:
            pass
        except yaml.YAMLError as exc:
            log.warning("manual_comps.yaml unreadable (%s); ignoring it", exc)

    def available(self) -> bool:
        return bool(self.entries)

    @staticmethod
    def _matches(e: dict, card: CardIdentity) -> bool:
        if not card.player or name_key(str(e.get("player", ""))) != name_key(card.player):
            return False
        if e.get("year") and card.year and int(e["year"]) != card.year:
            return False
        if e.get("set") and card.set_name and normalize(str(e["set"])) != card.set_name:
            return False
        par = " ".join(sorted(normalize(str(e["parallel"])).split())) if e.get("parallel") else None
        if par != (card.parallel or None):
            return False
        if (int(e["serial"]) if e.get("serial") else None) != (card.print_run or None):
            return False
        if bool(e.get("auto", False)) != card.auto:
            return False
        g = normalize(str(e.get("grade", ""))).replace(" ", "") or None
        cg = f"{card.grader}{card.grade}" if card.graded else None
        return g == cg

    def estimate(self, card: CardIdentity, exclude_item_id: str | None = None) -> PriceEstimate | None:
        for e in self.entries:
            if not self._matches(e, card):
                continue
            sales = [s for s in e["sales"] if isinstance(s, dict) and s.get("price") is not None]
            prices = sorted(float(s["price"]) for s in sales)
            if len(prices) < self.min_comps:
                return None
            ages = [days_ago(str(s.get("date"))) for s in sales if s.get("date")]
            newest = min((a for a in ages if a is not None), default=None)
            spread = spread_ratio(prices)
            rows = [{"price": float(s["price"]), "date": str(s.get("date")), "title": "manual", "url": None} for s in sales]
            return PriceEstimate(round(statistics.median(prices), 2), len(prices), SOLD,
                                 sold_confidence(len(prices), newest, spread), self.name, newest_days=newest,
                                 spread=spread, comps=rows)
        return None
