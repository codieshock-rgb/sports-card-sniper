"""Explicit ISO-8601 formatting (UTC). Built by hand so the output never depends on platform
strftime/locale behaviour; eBay filters need exactly YYYY-MM-DDTHH:MM:SS.000Z."""
from __future__ import annotations

from datetime import date, datetime, timezone


def iso_utc(dt: datetime, ebay: bool = False) -> str:
    u = dt.astimezone(timezone.utc)
    base = f"{u.year:04d}-{u.month:02d}-{u.day:02d}T{u.hour:02d}:{u.minute:02d}:{u.second:02d}"
    return base + (".000Z" if ebay else "+00:00")


def iso_date(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d}"
