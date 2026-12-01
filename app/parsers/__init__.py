"""Convierte cada línea de log en un evento con severidad y alerta, según el contenedor que la emitió."""

from typing import Any

from app.parsers.common import has_error_text, normalize_ts, now_iso
from app.parsers.dbagg import parse_dbagg
from app.parsers.hcvrp import parse_hcvrp
from app.parsers.ventas import parse_ventasgg


def parse_line(container: str, message: str, docker_ts: str = "") -> dict[str, Any] | None:
    line = message.strip()
    if not line:
        return None

    ts = normalize_ts(docker_ts)

    if container == "dbagg-dbagg-1":
        return parse_dbagg(line, ts)
    if container == "ventasgg-sales-bot":
        return parse_ventasgg(line, ts)
    if container == "hcvrp-hcvrp-1":
        return parse_hcvrp(line, ts)

    is_err = has_error_text(line)
    return {
        "ts": ts,
        "service": container,
        "kind": "log",
        "severity": "error" if is_err else "info",
        "summary": line[:200],
        "alert": f"Error en {container}" if is_err else None,
        "meta": {},
    }


__all__ = ["now_iso", "parse_line"]
