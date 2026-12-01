"""
CPU/RAM de los contenedores con `docker stats --no-stream`.

Igual que el lector de logs, usa el CLI de Docker del host (o DOCKER_HOST).
Aún no está conectado al servidor: el frontend no muestra `resources` todavía.
"""

import json
import os
import subprocess
import threading
import time
from typing import Callable

DOCKER_BIN = os.getenv("DOCKER_BIN", "docker")


def _parse_percent(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        return round(float(val.replace("%", "").strip()), 1)
    except ValueError:
        return 0.0


def fetch_stats(containers: list[str], timeout: float = 8.0) -> dict[str, dict]:
    """Devuelve CPU/RAM indexado por nombre de contenedor."""
    cmd = [DOCKER_BIN, "stats", "--no-stream", "--format", "{{json .}}", *containers]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"docker stats rc={proc.returncode}")

    result: dict[str, dict] = {}
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        item = json.loads(line)
        mem_parts = [p.strip() for p in str(item.get("MemUsage", "")).split("/")]
        result[item.get("Name", "")] = {
            "cpu_pct": _parse_percent(item.get("CPUPerc")),
            "mem_pct": _parse_percent(item.get("MemPerc")),
            "mem_used": mem_parts[0] if mem_parts and mem_parts[0] else "0B",
            "mem_limit": mem_parts[1] if len(mem_parts) >= 2 and mem_parts[1] else "0B",
        }
    return result


def start_stats_poller(
    containers: list[str],
    on_stats: Callable[[dict[str, dict]], None],
    interval_sec: float = 5.0,
) -> threading.Thread:
    """Lanza un hilo daemon que actualiza CPU/RAM cada `interval_sec` segundos."""

    def _loop() -> None:
        while True:
            try:
                on_stats(fetch_stats(containers))
            except Exception:
                # Si falla puntualmente, reintenta en el siguiente ciclo
                pass
            time.sleep(interval_sec)

    t = threading.Thread(target=_loop, daemon=True, name="docker-stats-poller")
    t.start()
    return t
