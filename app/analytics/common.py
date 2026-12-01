"""Utilidades compartidas por los indicadores: ventanas de tiempo, percentiles, KPIs."""

import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.config import TZ

DAYS = 30
_FRACTION_RE = re.compile(r"(\.\d{6})\d+")


# --- utilidades -------------------------------------------------------------
def parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(_FRACTION_RE.sub(r"\1", ts.replace("Z", "+00:00")))


def local(ts: str) -> datetime:
    return parse_ts(ts).astimezone(TZ)


def pctl(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def money(v: float) -> str:
    return f"${v:,.2f}" if abs(v) >= 1 else f"${v:,.4f}"


def ratio(a: float, b: float) -> float:
    return round(a / b * 100, 1) if b else 0.0


class Window:
    """Ventanas de tiempo en hora local: últimos 30 días y mes en curso."""

    def __init__(self, now: datetime | None = None) -> None:
        self.now = (now or datetime.now(UTC)).astimezone(TZ)
        self.today = self.now.date()
        self.days: list[date] = [self.today - timedelta(days=i) for i in range(DAYS - 1, -1, -1)]
        self.start_30 = datetime.combine(self.days[0], datetime.min.time(), TZ)
        self.month_start = datetime.combine(self.today.replace(day=1), datetime.min.time(), TZ)
        nxt = (self.today.replace(day=28) + timedelta(days=4)).replace(day=1)
        self.days_in_month = (nxt - self.today.replace(day=1)).days

    def in_30(self, dt: datetime) -> bool:
        return dt >= self.start_30

    def in_month(self, dt: datetime) -> bool:
        return dt >= self.month_start

    def day_index(self, dt: datetime) -> int | None:
        i = (dt.date() - self.days[0]).days
        return i if 0 <= i < DAYS else None

    def month_projection(self, mtd: float) -> float:
        elapsed = (self.now - self.month_start).total_seconds() / 86400
        return mtd / elapsed * self.days_in_month if elapsed > 0.5 else mtd

    def day_keys(self) -> list[str]:
        return [d.isoformat() for d in self.days]


def kpi(label: str, value: Any, fmt: str, sub: str | None = None, status: str | None = None) -> dict:
    out: dict[str, Any] = {"label": label, "value": value, "fmt": fmt}
    if sub:
        out["sub"] = sub
    if status:
        out["status"] = status
    return out


def coverage(rows: list[tuple[str, str]], extra_last: str | None = None) -> dict:
    first = rows[0][0] if rows else None
    last = rows[-1][0] if rows else None
    if extra_last and (not last or extra_last > last):
        last = extra_last
    return {"first": first, "last": last, "lines": len(rows)}
