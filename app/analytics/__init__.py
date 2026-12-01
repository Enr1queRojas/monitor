"""Indicadores por aplicación calculados sobre la historia persistente (app/storage.py).

Cada `build_*` devuelve el mismo esquema, que el front pinta de forma genérica:
  {service, generated_at, tz, coverage, notes, kpis: [...], sections: [...]}

Tipos de sección: segbar, stacked_daily, columns, hbars, table, lines.
Formatos (fmt): usd, int, pct, ms, s, tok, ts, date, text, bytes, num2.
"""

import threading
import time
from collections.abc import Callable
from typing import Any

from app.analytics.dbagg import build_dbagg
from app.analytics.hcvrp import build_hcvrp
from app.analytics.ventas import build_ventas
from app.storage import History

BUILDERS: dict[str, Callable[[History], dict[str, Any]]] = {
    "dbagg-dbagg-1": build_dbagg,
    "ventasgg-sales-bot": build_ventas,
    "hcvrp-hcvrp-1": build_hcvrp,
}


class AnalyticsCache:
    def __init__(
        self,
        history: History,
        ttl: float = 15.0,
        extra: dict[str, Callable[[History], dict[str, Any]]] | None = None,
    ) -> None:
        self._history = history
        self._ttl = ttl
        self._builders = {**BUILDERS, **(extra or {})}
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def get(self, service: str) -> dict[str, Any] | None:
        builder = self._builders.get(service)
        if not builder:
            return None
        with self._lock:
            hit = self._cache.get(service)
            if hit and time.monotonic() - hit[0] < self._ttl:
                return hit[1]
            data = builder(self._history)
            self._cache[service] = (time.monotonic(), data)
            return data
