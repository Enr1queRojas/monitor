import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

KV_RE = re.compile(r"([a-zA-Z0-9_]+)=([^\s]+)")
UVICORN_ACCESS_RE = re.compile(
    r'(?P<client>[\d.:]+)\s+-\s+"(?P<method>[A-Z]+)\s+(?P<path>\S+)\s+HTTP/[\d.]+"\s+(?P<status>\d{3})'
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_ts(docker_ts: str) -> str:
    return docker_ts.strip() if docker_ts and docker_ts.strip() else now_iso()


def _to_float(val: str | None) -> float | None:
    if val is None or val == "None":
        return None
    try:
        return float(val)
    except ValueError:
        return None


def _to_int(val: str | None) -> int | None:
    if val is None or val == "None":
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _has_error_text(text: str) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in ("error", "traceback", "exception", "critical", "fatal"))


def classify_hcvrp_route_tier(line: str, kv: dict[str, str]) -> str:
    """
    Clasifica la ruta/estrategia en hcvrp-hcvrp-1:
    - shortcut_0tok: atajo sin consumo de tokens
    - jev_plus_openai: flujo combinado jev + openai
    - openai_only: flujo solo openai (mayor costo)
    - other: no aplica o no identificado
    """
    route_val = (kv.get("route") or kv.get("strategy") or kv.get("mode") or kv.get("path_tier") or "").lower()
    combined = f"{line.lower()} {route_val}"

    shortcut_markers = (
        "shortcut",
        "atajo",
        "bypass",
        "zero_token",
        "0_tokens",
        "0 tokens",
        "deterministic",
        "cache_hit",
    )
    if any(m in combined for m in shortcut_markers):
        return "shortcut_0tok"

    has_jev = "jev" in combined
    has_openai = "openai" in combined or "gpt" in combined

    if "jev+openai" in combined or "hybrid" in combined or (has_jev and has_openai):
        return "jev_plus_openai"

    if "openai_only" in combined or "solo_openai" in combined or has_openai:
        return "openai_only"

    return "other"


def parse_line(container: str, message: str, docker_ts: str = "") -> dict[str, Any] | None:
    line = message.strip()
    if not line:
        return None

    ts = _normalize_ts(docker_ts)

    if container == "dbagg-dbagg-1":
        return parse_dbagg(line, ts)
    if container == "ventasgg-sales-bot":
        return parse_ventasgg(line, ts)
    if container == "hcvrp-hcvrp-1":
        return parse_hcvrp(line, ts)

    is_err = _has_error_text(line)
    return {
        "ts": ts,
        "service": container,
        "kind": "log",
        "severity": "error" if is_err else "info",
        "summary": line[:200],
        "alert": f"Error en {container}" if is_err else None,
        "meta": {},
    }


def parse_dbagg(line: str, ts: str) -> dict[str, Any]:
    kv = dict(KV_RE.findall(line))
    stage = kv.get("stage", "")
    severity = "info"
    alert: str | None = None

    if _has_error_text(line) or kv.get("status") == "error":
        severity = "error"
        alert = f"dbagg error en stage={stage or 'unknown'}"

    duration_ms = _to_float(kv.get("duration_ms"))
    confidence = _to_float(kv.get("confidence"))
    total_tokens = _to_int(kv.get("total_tokens"))
    input_tokens = _to_int(kv.get("input_tokens"))
    output_tokens = _to_int(kv.get("output_tokens"))
    cached_tokens = _to_int(kv.get("cached_input_tokens"))

    if duration_ms is not None and duration_ms > 2000:
        severity = "warn"
        alert = f"Latencia alta ({duration_ms:.0f} ms) en {kv.get('task') or stage or 'dbagg'}"

    if stage == "routing_selected" and confidence is not None and confidence < 0.75:
        severity = "warn"
        alert = f"Baja confianza de ruteo ({confidence:.2f}) -> {kv.get('route')}"

    if stage == "gap_logged":
        severity = "warn"
        alert = f"Gap detectado: {kv.get('category', 'sin_categoria')}"

    if stage == "provider_usage":
        summary = (
            f"{kv.get('provider')}/{kv.get('model')} "
            f"[{kv.get('task')}] {total_tokens or 0} tok · {duration_ms or 0:.0f} ms"
        )
    elif stage == "routing_selected":
        summary = f"route={kv.get('route')} conf={kv.get('confidence')} shadow={kv.get('shadow')}"
    elif stage == "gap_logged":
        summary = f"gap category={kv.get('category')}"
    else:
        summary = stage or line[:160]

    return {
        "ts": ts,
        "service": "dbagg-dbagg-1",
        "kind": "dbagg_event",
        "severity": severity,
        "summary": summary,
        "alert": alert,
        "meta": {
            "stage": stage,
            "request_id": kv.get("request_id"),
            "task": kv.get("task"),
            "provider": kv.get("provider"),
            "model": kv.get("model"),
            "route": kv.get("route"),
            "category": kv.get("category"),
            "duration_ms": duration_ms,
            "total_tokens": total_tokens,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_input_tokens": cached_tokens,
            "confidence": confidence,
        },
    }


def parse_ventasgg(line: str, ts: str) -> dict[str, Any]:
    m = UVICORN_ACCESS_RE.search(line)
    if m:
        path = m.group("path")
        status = int(m.group("status"))

        if path in ("/health", "/webhook/health") and status == 200:
            return {
                "ts": ts,
                "service": "ventasgg-sales-bot",
                "kind": "heartbeat",
                "severity": "debug",
                "summary": f"{m.group('method')} {path} -> {status}",
                "alert": None,
                "meta": {"path": path, "status": status},
            }

        severity = "error" if status >= 500 else ("warn" if status >= 400 else "info")
        alert = f"ventasgg HTTP {status} en {path}" if status >= 400 else None
        return {
            "ts": ts,
            "service": "ventasgg-sales-bot",
            "kind": "http",
            "severity": severity,
            "summary": f"{m.group('method')} {path} -> {status}",
            "alert": alert,
            "meta": {"path": path, "status": status},
        }

    if "graph.facebook.com" in line:
        ok = ("HTTP/1.1 200" in line or "200 OK" in line) and not _has_error_text(line)
        return {
            "ts": ts,
            "service": "ventasgg-sales-bot",
            "kind": "meta_api",
            "severity": "info" if ok else "error",
            "summary": "Meta Graph API -> 200 OK" if ok else "Meta Graph API (revisar respuesta)",
            "alert": None if ok else "Fallo o respuesta no-200 en Meta Graph API",
            "meta": {"raw": line},
        }

    is_err = _has_error_text(line)
    return {
        "ts": ts,
        "service": "ventasgg-sales-bot",
        "kind": "log",
        "severity": "error" if is_err else "info",
        "summary": line[:180],
        "alert": "Error en ventasgg-sales-bot" if is_err else None,
        "meta": {},
    }


def parse_hcvrp(line: str, ts: str) -> dict[str, Any]:
    kv = dict(KV_RE.findall(line))
    route_tier = classify_hcvrp_route_tier(line, kv)
    total_tokens = _to_int(kv.get("total_tokens"))
    if route_tier == "shortcut_0tok" and total_tokens is None:
        total_tokens = 0

    m = UVICORN_ACCESS_RE.search(line)
    if m:
        full_path = m.group("path")
        parsed_url = urlparse(full_path)
        query_params = parse_qs(parsed_url.query)
        plan_date = query_params.get("date", [None])[0]
        status = int(m.group("status"))

        if parsed_url.path.startswith("/rutas/assets/") and status == 200:
            return {
                "ts": ts,
                "service": "hcvrp-hcvrp-1",
                "kind": "static",
                "severity": "debug",
                "summary": f"{m.group('method')} {parsed_url.path} -> {status}",
                "alert": None,
                "meta": {"path": parsed_url.path, "status": status},
            }

        severity = "error" if status >= 500 else ("warn" if status in (401, 403, 404) else "info")
        alert = (
            f"hcvrp {status} en {parsed_url.path}"
            if status >= 500 or (status == 401 and "/login" in parsed_url.path)
            else None
        )
        summary = f"{m.group('method')} {full_path} -> {status}"
        return {
            "ts": ts,
            "service": "hcvrp-hcvrp-1",
            "kind": "api",
            "severity": severity,
            "summary": summary,
            "alert": alert,
            "meta": {
                "path": parsed_url.path,
                "date": plan_date,
                "status": status,
                "route_tier": route_tier,
                "total_tokens": total_tokens,
            },
        }

    is_err = _has_error_text(line)
    severity = "error" if is_err else ("warn" if route_tier == "openai_only" else "info")
    alert = (
        f"Error en hcvrp-hcvrp-1"
        if is_err
        else ("hcvrp ejecutó ruta solo OpenAI (mayor costo)" if route_tier == "openai_only" else None)
    )

    if route_tier != "other":
        summary = f"route_tier={route_tier}" + (f" tok={total_tokens}" if total_tokens is not None else "")
    else:
        summary = line[:180]

    return {
        "ts": ts,
        "service": "hcvrp-hcvrp-1",
        "kind": "route_exec" if route_tier != "other" else "log",
        "severity": severity,
        "summary": summary,
        "alert": alert,
        "meta": {
            "route_tier": route_tier,
            "total_tokens": total_tokens,
            "raw_kv": kv if kv else None,
        },
    }

if __name__ == "__main__":
    import pprint

    samples = [
        (
            "dbagg-dbagg-1",
            "INFO:     dbagg stage=provider_usage request_id=abc task=extraction provider=openai model=gpt-4.1-mini status=ok input_tokens=13698 output_tokens=21 cached_input_tokens=13312 total_tokens=13719 duration_ms=926.986",
        ),
        (
            "dbagg-dbagg-1",
            "INFO:     dbagg stage=gap_logged category=fuera_alcance",
        ),
        (
            "ventasgg-sales-bot",
            'INFO:     127.0.0.1:32796 - "GET /health HTTP/1.1" 200 OK',
        ),
        (
            "ventasgg-sales-bot",
            '2026-11-19 16:14:41,889 INFO httpx: HTTP Request: GET https://graph.facebook.com/v25.0/1445710541939466 "HTTP/1.1 200 OK"',
        ),
        (
            "hcvrp-hcvrp-1",
            'INFO:     172.19.0.1:52510 - "POST /rutas/api/login HTTP/1.1" 401 Unauthorized',
        ),
        (
            "hcvrp-hcvrp-1",
            "INFO:     hcvrp route=atajo_deterministico total_tokens=0",
        ),
        (
            "hcvrp-hcvrp-1",
            "INFO:     hcvrp route=jev+openai total_tokens=1420",
        ),
        (
            "hcvrp-hcvrp-1",
            "INFO:     hcvrp route=solo_openai total_tokens=6800",
        ),
    ]

    for container, msg in samples:
        ev = parse_line(container, msg, "2026-11-19T22:40:00Z")
        print(f"--- {container} ---")
        pprint.pprint(ev, sort_dicts=False)