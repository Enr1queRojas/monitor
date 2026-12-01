"""Expresiones y utilidades compartidas por los parsers de cada servicio."""

import re
from datetime import UTC, datetime

KV_RE = re.compile(r"([a-zA-Z0-9_]+)=([^\s]+)")
UVICORN_ACCESS_RE = re.compile(
    r'(?P<client>[\d.:]+)\s+-\s+"(?P<method>[A-Z]+)\s+(?P<path>\S+)\s+HTTP/[\d.]+"\s+(?P<status>\d{3})'
)


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def normalize_ts(docker_ts: str) -> str:
    return docker_ts.strip() if docker_ts and docker_ts.strip() else now_iso()


def to_float(val: str | None) -> float | None:
    if val is None or val == "None":
        return None
    try:
        return float(val)
    except ValueError:
        return None


def to_int(val: str | None) -> int | None:
    if val is None or val == "None":
        return None
    try:
        return int(val)
    except ValueError:
        return None


def has_error_text(text: str) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in ("error", "traceback", "exception", "critical", "fatal"))
