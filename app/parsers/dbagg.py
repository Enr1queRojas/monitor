"""Parser de los logs de dbagg (pipeline agéntico: ruteo JEV + OpenAI)."""

from typing import Any

from app.parsers.common import KV_RE, has_error_text, to_float, to_int


def parse_dbagg(line: str, ts: str) -> dict[str, Any]:
    kv = dict(KV_RE.findall(line))
    stage = kv.get("stage", "")
    severity = "info"
    alert: str | None = None

    if has_error_text(line) or kv.get("status") == "error":
        severity = "error"
        alert = f"dbagg error en stage={stage or 'unknown'}"

    duration_ms = to_float(kv.get("duration_ms"))
    confidence = to_float(kv.get("confidence"))
    total_tokens = to_int(kv.get("total_tokens"))
    input_tokens = to_int(kv.get("input_tokens"))
    output_tokens = to_int(kv.get("output_tokens"))
    cached_tokens = to_int(kv.get("cached_input_tokens"))

    if duration_ms is not None and duration_ms > 2000 and stage == "provider_usage":
        severity = "warn"
        alert = f"Latencia alta ({duration_ms:.0f} ms) en {kv.get('task') or stage or 'dbagg'}"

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
    elif stage == "business_answer":
        summary = f"business_answer status={kv.get('status')}"
    elif stage == "statement_ready":
        summary = f"statement_ready rows={kv.get('rows')}"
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
            "status": kv.get("status"),
        },
    }
