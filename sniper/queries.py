"""Query planner.

Builds every search from config/watchlist.yaml (players by sport + tier, card types, serial
numbers, sloppy listings, misspellings, lots, holds), then each run picks the searches that are
most overdue, weighted by how productive they have been, until the discovery budget is spent.

Efficiency tricks (all documented eBay Browse behaviour):
  * several players / terms per call with eBay's OR syntax "(a, b, c) suffix" (q <= 100 chars)
  * limit=200 results per call (same cost as 50)
  * Buy It Now searches only ask for listings that started since that search last ran
    (itemStartDate filter), so nothing is fetched twice and nothing is missed between runs
  * auction searches only ask for listings ending inside the window (itemEndDate filter)
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Iterable

from .config import Config
from .parser import PlayerIndex

MAX_Q = 100


@dataclass(frozen=True)
class Query:
    id: str
    q: str
    family: str
    category: str = "singles"          # singles | lots
    modes: tuple[str, ...] = ("auction_ending", "bin_new")
    weight: float = 1.0
    refresh_min: int = 60
    hold_max_price: float | None = None


@dataclass(frozen=True)
class PlannedSearch:
    query: Query
    mode: str
    minutes_since: float | None


def pack_or(terms: list[str], suffix: str = "", prefix: str = "") -> list[str]:
    """Pack terms into '(a, b, c) suffix' strings no longer than 100 characters."""
    out: list[str] = []
    cur: list[str] = []
    fixed = len(prefix) + len(suffix) + 4  # "(", ")", spaces
    for t in terms:
        t = t.strip()
        if not t:
            continue
        trial = cur + [t]
        if fixed + len(", ".join(trial)) > MAX_Q and cur:
            out.append(_fmt(cur, suffix, prefix))
            cur = [t]
        else:
            cur = trial
    if cur:
        out.append(_fmt(cur, suffix, prefix))
    return out


def _fmt(terms: list[str], suffix: str, prefix: str) -> str:
    core = terms[0] if len(terms) == 1 else "(" + ", ".join(terms) + ")"
    return " ".join(x for x in (prefix, core, suffix) if x).strip()[:MAX_Q]


def typo_variants(name: str) -> list[str]:
    """Cheap, realistic typos of a surname: drop a doubled letter, double a single one, swap two."""
    last = name.split()[-1].lower()
    last = re.sub(r"[^a-z]", "", last)
    out: set[str] = set()
    if len(last) < 6:
        return []
    for i in range(1, len(last) - 1):
        if last[i] == last[i - 1]:
            out.add(last[:i] + last[i + 1:])               # mahommes -> drop
    for i in range(2, len(last) - 1):
        if last[i] in "mnlstr" and last[i] != last[i - 1] and last[i] != last[i + 1]:
            out.add(last[:i] + last[i] + last[i:])          # double a consonant
            break
    i = len(last) // 2
    out.add(last[:i - 1] + last[i] + last[i - 1] + last[i + 1:])   # swap middle letters
    out.discard(last)
    return sorted(out)[:2]


def build_queries(cfg: Config, players: PlayerIndex) -> list[Query]:
    wl = cfg.watchlist
    refresh = wl.get("refresh_minutes") or {}
    modes_all = tuple(cfg.get("discovery.modes", ["auction_ending", "bin_new"]))
    qs: list[Query] = []

    def add(qid: str, q: str, family: str, *, category: str = "singles", modes: Iterable[str] | None = None,
            weight: float = 1.0, hold_max: float | None = None) -> None:
        m = tuple(x for x in (modes or modes_all) if x in modes_all) or modes_all
        qs.append(Query(qid, q, family, category, m, weight, int(refresh.get(family, 60)), hold_max))

    if cfg.get("discovery.firehose", True) and "bin_new" in modes_all:
        add("firehose:singles", "", "firehose", modes=("bin_new",), weight=3.0)

    for h in cfg.get("holds", []) or []:
        add(f"hold:{h['query']}", h["query"], "hold", weight=2.5, hold_max=h.get("max_price"))

    suffixes = wl.get("tier_suffixes") or {}
    tier_weight = {"stars": 1.3, "rookies": 1.3, "emerging": 1.2, "prospects": 1.1, "legends": 0.9}
    by_group: dict[tuple[str, str], list[str]] = {}
    for p in players.players:
        by_group.setdefault((p.sport, p.tier), []).append(p.search)
    for (sport, tier), names in sorted(by_group.items()):
        for suffix in suffixes.get(tier, ["auto"]):
            for i, q in enumerate(pack_or(names, suffix)):
                add(f"{tier}:{sport}:{suffix}:{i}", q, tier, weight=tier_weight.get(tier, 1.0))

    sports = sorted((wl.get("players") or {}).keys()) or ["football", "basketball", "baseball", "hockey"]
    for gi, group in enumerate(wl.get("card_types") or []):
        for sport in sports:
            for j, q in enumerate(pack_or([str(t) for t in group], prefix=sport)):
                add(f"type:{sport}:{gi}:{j}", q, "card_types", weight=1.0)

    for gi, group in enumerate(wl.get("serials") or []):
        for sport in sports:
            for j, q in enumerate(pack_or([str(t) for t in group], prefix=sport)):
                add(f"serial:{sport}:{gi}:{j}", q, "serials", weight=0.9)

    sloppy = wl.get("sloppy") or {}
    for gi, group in enumerate(sloppy.get("generic_titles") or []):
        for j, q in enumerate(pack_or([str(t) for t in group])):
            add(f"sloppy:generic:{gi}:{j}", q, "sloppy", weight=1.1)
    for gi, group in enumerate(sloppy.get("misspellings") or []):
        for j, q in enumerate(pack_or([str(t) for t in group])):
            add(f"sloppy:typo:{gi}:{j}", q, "sloppy", weight=1.2)
    typos: list[str] = []
    for p in players.players:
        typos.extend(p.misspellings)
        if sloppy.get("auto_player_typos", True) and p.tier in ("stars", "rookies", "emerging"):
            typos.extend(typo_variants(p.name))
    typos = sorted(set(typos))
    for j, q in enumerate(pack_or(typos)):
        add(f"sloppy:player_typos:{j}", q, "sloppy", weight=1.2)

    if cfg.get("discovery.include_lots", True):
        for gi, group in enumerate(wl.get("lots") or []):
            for j, q in enumerate(pack_or([str(t) for t in group])):
                add(f"lots:{gi}:{j}", q, "lots", category="lots", weight=0.6)
    return qs


def plan(queries: list[Query], stats: dict, now: float, n_calls: int, seed: str = "") -> list[PlannedSearch]:
    """Pick up to n_calls (query, mode) searches: most overdue x weight x past yield first."""
    cands: list[tuple[float, str, PlannedSearch]] = []
    for q in queries:
        for mode in q.modes:
            st = stats.get((q.id, mode))
            if st is None or not st["last_run"]:
                overdue, since = 4.0, None
            else:
                since = (now - st["last_run"]) / 60
                overdue = min(4.0, since / max(1, q.refresh_min))
            if overdue < 0.5 and q.family not in ("firehose",):
                continue  # ran recently enough
            runs = st["runs"] if st is not None else 0
            yld = 0.0
            if st is not None:
                yld = min(2.0, (st["alerts"] * 3 + st["candidates"] * 0.3) / (runs + 3))
            pri = q.weight * overdue * (1 + yld)
            if mode == "auction_ending":
                pri *= 1.05  # ending-soon auctions are time critical
            tie = hashlib.md5(f"{seed}{q.id}{mode}".encode()).hexdigest()
            cands.append((pri, tie, PlannedSearch(q, mode, since)))
    cands.sort(key=lambda c: (-c[0], c[1]))
    return [c[2] for c in cands[:max(0, n_calls)]]
