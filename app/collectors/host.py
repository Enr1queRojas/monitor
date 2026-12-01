"""
Desempeño de la VM: CPU, RAM, disco, carga y presión (PSI) del host, más CPU/RAM por contenedor.

Sin montajes extra: dentro del contenedor `/proc/stat`, `/proc/meminfo`, `/proc/loadavg` y
`/proc/pressure/*` son del host (no hay lxcfs), y `statvfs("/data")` reporta el disco del host
porque el volumen vive en /var/lib/docker. CPU/RAM por contenedor salen de `docker stats`.

Cada `interval` segundos se toma una muestra; al cerrar cada minuto se guarda un agregado en
SQLite (tablas `vm_minutes` y `container_minutes` de app/storage.py) para ver picos de días atrás.
"""

import json
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.config import DOCKER_BIN, HOST_DISK_PATH, HOST_PROC
from app.storage import History

log = logging.getLogger("monitor.host")

PROC = HOST_PROC
DISK_PATH = HOST_DISK_PATH

_UNITS = {
    "b": 1,
    "kb": 1e3,
    "mb": 1e6,
    "gb": 1e9,
    "tb": 1e12,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}
_SIZE_RE = re.compile(r"([\d.]+)\s*([a-zA-Z]+)")


def parse_size(text: str | None) -> float:
    """'67.93MiB' / '2.888GB' / '0B' -> bytes."""
    m = _SIZE_RE.match((text or "").strip())
    if not m:
        return 0.0
    return float(m.group(1)) * _UNITS.get(m.group(2).lower(), 1)


def _pct(text: str | None) -> float:
    try:
        return float(str(text).replace("%", "").strip())
    except ValueError:
        return 0.0


# --- lecturas de /proc ---------------------------------------------------------
def read_cpu_times(proc: str = PROC) -> list[int]:
    """user nice system idle iowait irq softirq steal (jiffies acumulados de todos los núcleos)."""
    with open(f"{proc}/stat") as f:
        parts = f.readline().split()
    return [int(v) for v in parts[1:9]]


def cpu_usage(prev: list[int], cur: list[int]) -> dict[str, float]:
    d = [c - p for c, p in zip(cur, prev, strict=True)]
    total = sum(d)
    if total <= 0:
        return {"cpu": 0.0, "iowait": 0.0, "steal": 0.0}
    idle, iowait, steal = d[3], d[4], d[7]
    return {
        "cpu": round((total - idle - iowait) / total * 100, 2),
        "iowait": round(iowait / total * 100, 2),
        "steal": round(steal / total * 100, 2),
    }


def read_meminfo(proc: str = PROC) -> dict[str, int]:
    out: dict[str, int] = {}
    with open(f"{proc}/meminfo") as f:
        for line in f:
            key, _, rest = line.partition(":")
            vals = rest.split()
            if vals:
                out[key] = int(vals[0]) * 1024
    total = out.get("MemTotal", 0)
    avail = out.get("MemAvailable", out.get("MemFree", 0))
    return {
        "mem_total": total,
        "mem_used": total - avail,  # lo que de verdad ocupan los procesos (sin caché liberable)
        "mem_cache": out.get("Cached", 0) + out.get("Buffers", 0),
        "swap_total": out.get("SwapTotal", 0),
        "swap_used": out.get("SwapTotal", 0) - out.get("SwapFree", 0),
    }


def read_loadavg(proc: str = PROC) -> tuple[float, float, float]:
    with open(f"{proc}/loadavg") as f:
        a, b, c = f.read().split()[:3]
    return float(a), float(b), float(c)


def read_psi(proc: str = PROC) -> dict[str, float]:
    """% del tiempo (últimos 60 s) en que al menos un proceso esperó por el recurso."""
    out: dict[str, float] = {}
    for res in ("cpu", "memory", "io"):
        out[res] = 0.0
        try:
            with open(f"{proc}/pressure/{res}") as f:
                for line in f:
                    if line.startswith("some"):
                        kv = dict(p.split("=") for p in line.split()[1:])
                        out[res] = float(kv.get("avg60", 0))
        except OSError:
            pass
    return out


def read_disk(path: str = DISK_PATH) -> dict[str, int]:
    s = os.statvfs(path)
    total = s.f_blocks * s.f_frsize
    free = s.f_bfree * s.f_frsize
    avail = s.f_bavail * s.f_frsize
    used = total - free
    # Igual que df: el % se calcula sobre lo utilizable (sin el bloque reservado a root)
    return {"disk_total": used + avail, "disk_used": used}


# --- docker ----------------------------------------------------------------------
def fetch_container_stats(ncpu: int, timeout: float = 15.0) -> dict[str, dict[str, float]]:
    """CPU (% de toda la VM, no de un núcleo) y RAM en bytes de cada contenedor en marcha."""
    proc = subprocess.run(
        [DOCKER_BIN, "stats", "--no-stream", "--format", "{{json .}}"],
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"docker stats rc={proc.returncode}")
    out: dict[str, dict[str, float]] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        mem = str(item.get("MemUsage", "")).split("/")[0]
        out[item.get("Name", "?")] = {
            "cpu": round(_pct(item.get("CPUPerc")) / max(1, ncpu), 2),
            "mem": parse_size(mem),
        }
    return out


def fetch_docker_df(timeout: float = 20.0) -> list[dict[str, Any]]:
    proc = subprocess.run(
        [DOCKER_BIN, "system", "df", "--format", "{{json .}}"],
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"docker system df rc={proc.returncode}")
    rows = []
    for line in proc.stdout.splitlines():
        if line.strip():
            item = json.loads(line)
            rows.append(
                {
                    "type": item.get("Type", "?"),
                    "size": parse_size(item.get("Size")),
                    "reclaimable": parse_size(item.get("Reclaimable")),
                    "count": int(item.get("TotalCount") or 0),
                    "active": int(item.get("Active") or 0),
                }
            )
    return rows


# --- muestreador -------------------------------------------------------------------
def _minute(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M")


class HostSampler:
    def __init__(
        self,
        history: History,
        interval: float = 10.0,
        docker_interval: float = 30.0,
        df_interval: float = 900.0,
        retention_days: int = 30,
        on_sample: Callable[[], None] | None = None,
    ) -> None:
        self.history = history
        self.interval = interval
        self.docker_interval = docker_interval
        self.df_interval = df_interval
        self.retention_days = retention_days
        self.on_sample = on_sample
        self.ncpu = os.cpu_count() or 1
        self._lock = threading.Lock()
        self._current: dict[str, Any] | None = None
        self._containers: dict[str, dict[str, float]] = {}
        self._docker_df: list[dict[str, Any]] = []
        self._docker_df_ts: str | None = None
        self._minute: str | None = None
        self._samples: list[dict[str, Any]] = []
        self._csamples: dict[str, list[dict[str, float]]] = {}

    # --- lectura (thread-safe) ---
    def current(self) -> dict[str, Any] | None:
        with self._lock:
            if self._current is None:
                return None
            return {
                **self._current,
                "containers": {k: dict(v) for k, v in self._containers.items()},
            }

    def docker_df(self) -> tuple[list[dict[str, Any]], str | None]:
        with self._lock:
            return list(self._docker_df), self._docker_df_ts

    # --- ciclo ---
    def start(self) -> None:
        if not os.path.exists(f"{PROC}/stat"):
            # Desarrollo en Windows/macOS: no hay /proc del servidor que leer
            log.warning("sin %s/stat: no se mide la VM", PROC)
            return
        threading.Thread(target=self._run, daemon=True, name="host-sampler").start()
        threading.Thread(target=self._run_docker, daemon=True, name="docker-stats").start()

    def _run(self) -> None:
        prev = read_cpu_times()
        last_prune = 0.0
        while True:
            time.sleep(self.interval)
            try:
                cur = read_cpu_times()
                sample = {
                    "ts": datetime.now(UTC).isoformat(timespec="seconds"),
                    "ncpu": self.ncpu,
                    **cpu_usage(prev, cur),
                    **read_meminfo(),
                    **read_disk(),
                }
                prev = cur
                sample["load1"], sample["load5"], sample["load15"] = read_loadavg()
                psi = read_psi()
                sample["psi_cpu"], sample["psi_mem"], sample["psi_io"] = psi["cpu"], psi["memory"], psi["io"]
                self._add_sample(sample)
                now = time.time()
                if now - last_prune > 3600:
                    self.history.prune_host(_minute(now - self.retention_days * 86400))
                    last_prune = now
            except Exception:
                log.exception("no se pudo muestrear la VM")
                continue
            if self.on_sample:
                self.on_sample()

    def _run_docker(self) -> None:
        last_df = 0.0
        while True:
            try:
                stats = fetch_container_stats(self.ncpu)
                with self._lock:
                    self._containers = stats
                    for name, v in stats.items():
                        self._csamples.setdefault(name, []).append(v)
            except Exception as e:
                log.warning("docker stats falló: %s", e)
            if time.time() - last_df > self.df_interval:
                try:
                    df = fetch_docker_df()
                    with self._lock:
                        self._docker_df = df
                        self._docker_df_ts = datetime.now(UTC).isoformat(timespec="seconds")
                except Exception as e:
                    log.warning("docker system df falló: %s", e)
                last_df = time.time()
            time.sleep(self.docker_interval)

    def _add_sample(self, sample: dict[str, Any]) -> None:
        minute = sample["ts"][:16]
        vm_row, c_rows = None, []
        with self._lock:
            self._current = sample
            if self._minute is not None and minute != self._minute and self._samples:
                vm_row, c_rows = self._aggregate(self._minute)
                self._samples, self._csamples = [], {}
            self._minute = minute
            self._samples.append(sample)
        if vm_row:
            self.history.add_host_minute(vm_row, c_rows)

    def _aggregate(self, minute: str) -> tuple[dict[str, Any], list[tuple[str, str, float, float, float]]]:
        s = self._samples
        n = len(s)
        last = s[-1]
        vm_row = {
            "minute": minute,
            "cpu_avg": round(sum(x["cpu"] for x in s) / n, 2),
            "cpu_max": round(max(x["cpu"] for x in s), 2),
            "iowait": round(sum(x["iowait"] for x in s) / n, 2),
            "steal": round(sum(x["steal"] for x in s) / n, 2),
            "mem_used": int(max(x["mem_used"] for x in s)),
            "mem_total": last["mem_total"],
            "swap_used": int(max(x["swap_used"] for x in s)),
            "load1": round(max(x["load1"] for x in s), 2),
            "psi_cpu": round(max(x["psi_cpu"] for x in s), 2),
            "psi_mem": round(max(x["psi_mem"] for x in s), 2),
            "psi_io": round(max(x["psi_io"] for x in s), 2),
            "disk_used": last["disk_used"],
            "disk_total": last["disk_total"],
        }
        c_rows = []
        for name, vals in self._csamples.items():
            if vals:
                c_rows.append(
                    (
                        name,
                        minute,
                        round(sum(v["cpu"] for v in vals) / len(vals), 3),
                        round(max(v["cpu"] for v in vals), 3),
                        max(v["mem"] for v in vals),
                    )
                )
        return vm_row, c_rows
