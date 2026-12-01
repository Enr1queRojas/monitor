"""
Historia persistente de logs en SQLite.

Docker borra los logs de un contenedor cuando se recrea (cada despliegue), así que
el monitor guarda su propia copia para que los totales (costo, uso) no se pierdan.

- `lines`: cada línea útil, deduplicada por (servicio, timestamp, texto). Releer
  `docker logs` tras un reinicio no duplica nada.
- `heartbeats`: los health checks se compactan a un registro por minuto (son ~95 %
  del volumen y solo importan para medir disponibilidad).
"""

import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Iterator

_FRACTION_RE = re.compile(r"\.(\d+)Z$")


def norm_ts(ts: str) -> str:
    """Docker recorta ceros finales de los nanosegundos; se rellenan para que ordenar como texto sea correcto."""
    m = _FRACTION_RE.search(ts)
    if m:
        return ts[: m.start()] + "." + m.group(1).ljust(9, "0")[:9] + "Z"
    if ts.endswith("Z") and "." not in ts[-12:]:
        return ts[:-1] + ".000000000Z"
    return ts


class History:
    def __init__(self, path: str | Path, commit_every: float = 1.0) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level="DEFERRED")
        self._lock = threading.Lock()
        self._commit_every = commit_every
        self._last_commit = time.monotonic()
        self._pending = 0
        with self._lock:
            c = self._conn
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute(
                "CREATE TABLE IF NOT EXISTS lines ("
                " service TEXT NOT NULL, ts TEXT NOT NULL, line TEXT NOT NULL,"
                " PRIMARY KEY (service, ts, line)) WITHOUT ROWID"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS heartbeats ("
                " service TEXT NOT NULL, minute TEXT NOT NULL, n INTEGER NOT NULL, last_ts TEXT NOT NULL,"
                " PRIMARY KEY (service, minute)) WITHOUT ROWID"
            )
            c.commit()

    # --- escritura ---------------------------------------------------------
    def add_line(self, service: str, ts: str, line: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO lines (service, ts, line) VALUES (?, ?, ?)",
                (service, norm_ts(ts), line),
            )
            self._maybe_commit()

    def add_heartbeat(self, service: str, ts: str) -> None:
        ts = norm_ts(ts)
        with self._lock:
            self._conn.execute(
                "INSERT INTO heartbeats (service, minute, n, last_ts) VALUES (?, ?, 1, ?)"
                " ON CONFLICT (service, minute) DO UPDATE SET"
                "  n = n + (excluded.last_ts > last_ts),"
                "  last_ts = max(last_ts, excluded.last_ts)",
                (service, ts[:16], ts),
            )
            self._maybe_commit()

    def _maybe_commit(self) -> None:
        self._pending += 1
        now = time.monotonic()
        if self._pending >= 2000 or now - self._last_commit >= self._commit_every:
            self._conn.commit()
            self._pending = 0
            self._last_commit = now

    def flush(self) -> None:
        with self._lock:
            self._conn.commit()
            self._pending = 0
            self._last_commit = time.monotonic()

    # --- lectura -----------------------------------------------------------
    def last_ts(self, service: str) -> str | None:
        with self._lock:
            a = self._conn.execute("SELECT max(ts) FROM lines WHERE service = ?", (service,)).fetchone()[0]
            b = self._conn.execute(
                "SELECT max(last_ts) FROM heartbeats WHERE service = ?", (service,)
            ).fetchone()[0]
        vals = [v for v in (a, b) if v]
        return max(vals) if vals else None

    def lines(self, service: str, since: str | None = None) -> list[tuple[str, str]]:
        q = "SELECT ts, line FROM lines WHERE service = ?"
        args: list[str] = [service]
        if since:
            q += " AND ts >= ?"
            args.append(since)
        with self._lock:
            return self._conn.execute(q + " ORDER BY ts", args).fetchall()

    def recent_lines(self, service: str, limit: int) -> Iterator[tuple[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, line FROM lines WHERE service = ? ORDER BY ts DESC LIMIT ?",
                (service, limit),
            ).fetchall()
        return reversed(rows)

    def heartbeat_minutes(self, service: str, since: str | None = None) -> list[tuple[str, int, str]]:
        q = "SELECT minute, n, last_ts FROM heartbeats WHERE service = ?"
        args: list[str] = [service]
        if since:
            q += " AND minute >= ?"
            args.append(since[:16])
        with self._lock:
            return self._conn.execute(q + " ORDER BY minute", args).fetchall()

    def heartbeat_summary(self, service: str, since: str) -> tuple[str | None, int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT max(last_ts), coalesce(sum(n), 0) FROM heartbeats WHERE service = ? AND minute >= ?",
                (service, since[:16]),
            ).fetchone()
        return row[0], int(row[1])
