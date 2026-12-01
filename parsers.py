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


VENTAS_PATTERNS: list[tuple[re.Pattern[str], str, str]] = [
    # (patrón, kind, severidad)
    (re.compile(r"Evento rechazado: firma"), "webhook_rejected", "warn"),
    (re.compile(r"Evento de Meta recibido"), "meta_event", "debug"),
    (re.compile(r"Mensajes recibidos: (?P<n>\d+)"), "msg_in", "info"),
    (re.compile(r"Mensaje (?P<id>\d+) enviado"), "msg_out", "info"),
    (re.compile(r"Mensaje (?P<id>\d+): (?P<st>sent|delivered|read|failed)"), "msg_status", "debug"),
    (re.compile(r"Agente: intent=(?P<intent>\S+).*tokens=(?P<tin>\d+)/(?P<tout>\d+)"), "agent", "info"),
    (re.compile(r"api\.openai\.com"), "openai_api", "debug"),
    (re.compile(r"WhatsApp conectado:.*calidad (?P<q>\w+)"), "wa_connected", "info"),
    (re.compile(r"Servicio iniciado"), "restart", "info"),
]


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

        is_webhook = path.startswith("/webhook/whatsapp")
        severity = "error" if status >= 500 else ("warn" if status >= 400 else "info")
        # El 401 del webhook ya se alerta con su línea "firma inválida"; aquí no se duplica
        alert = f"ventasgg HTTP {status} en {path}" if status >= 500 or (status >= 400 and not is_webhook) else None
        if is_webhook and (status < 400 or status == 401):
            severity = "debug"  # el 401 se reporta con su línea "firma inválida"
        return {
            "ts": ts,
            "service": "ventasgg-sales-bot",
            "kind": "webhook" if is_webhook else "http",
            "severity": severity,
            "summary": f"{m.group('method')} {path} -> {status}",
            "alert": alert,
            "meta": {"path": path, "status": status},
        }

    if "graph.facebook.com" in line:
        ok = ("HTTP/1.1 200" in line or "200 OK" in line) and not _has_error_text(line)
        sending = "/messages" in line
        what = "envío de mensaje" if sending else "chequeo del número"
        return {
            "ts": ts,
            "service": "ventasgg-sales-bot",
            "kind": "meta_api",
            "severity": "info" if ok else "error",
            "summary": f"Meta Graph API ({what}) -> 200 OK" if ok else f"Meta Graph API ({what}) sin 200",
            "alert": None if ok else "Fallo o respuesta no-200 en Meta Graph API",
            "meta": {"sending": sending},
        }

    for pattern, kind, severity in VENTAS_PATTERNS:
        pm = pattern.search(line)
        if not pm:
            continue
        g = pm.groupdict()
        alert = None
        if kind == "webhook_rejected":
            summary = "Webhook de WhatsApp rechazado: firma X-Hub-Signature inválida"
            alert = summary
        elif kind == "agent":
            summary = f"Agente intent={g['intent']} · {g['tin']}/{g['tout']} tok"
        elif kind == "wa_connected":
            summary = f"WhatsApp conectado · calidad {g['q']}"
            if g["q"].upper() not in ("GREEN", "HIGH"):
                severity, alert = "warn", f"Calidad del número WhatsApp: {g['q']}"
        else:
            summary = line.split(": ", 1)[-1][:180] if ": " in line else line[:180]
        return {
            "ts": ts,
            "service": "ventasgg-sales-bot",
            "kind": kind,
            "severity": severity,
            "summary": summary,
            "alert": alert,
            "meta": {k: v for k, v in g.items() if v is not None},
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


def _hcvrp_action(method: str, path: str) -> str:
    """Clasifica una petición HTTP de hcvrp (planeador de rutas) por lo que hace el usuario."""
    if path.startswith("/rutas/assets/"):
        return "static"
    if path == "/rutas":
        return "redirect"  # 307 -> /rutas/, la carga real es la siguiente petición
    if path == "/rutas/":
        return "app_load"
    if path == "/rutas/api/login":
        return "login"
    if path == "/rutas/api/me":
        return "session_check"
    if path.startswith("/rutas/api/plan/recalcular"):
        return "plan_recalc"
    if path == "/rutas/api/plan":
        return "plan_view" if method == "GET" else "write"
    if path.startswith("/rutas/api/orders") and method != "GET":
        return "order_change"
    return "read" if method == "GET" else "write"


def parse_hcvrp(line: str, ts: str) -> dict[str, Any]:
    # hcvrp solo registra access logs de uvicorn: no expone tokens ni proveedores LLM.
    m = UVICORN_ACCESS_RE.search(line)
    if m:
        method = m.group("method")
        full_path = m.group("path")
        parsed_url = urlparse(full_path)
        path = parsed_url.path
        plan_date = parse_qs(parsed_url.query).get("date", [None])[0]
        status = int(m.group("status"))
        action = _hcvrp_action(method, path)

        if action == "login" and status >= 400:
            action = "login_fail"
        elif action == "login":
            action = "login_ok"

        if status >= 500:
            severity, alert = "error", f"hcvrp HTTP {status} en {path}"
        elif action == "login_fail":
            severity, alert = "warn", f"Login fallido en hcvrp ({status})"
        elif status >= 400 and action != "session_check":
            severity, alert = "warn", None
        elif action == "static":
            severity, alert = "debug", None
        elif method == "GET" and not (action == "app_load" and status < 300):
            # Lecturas y polling del front (plan, flota, pedidos, sesión): se cuentan, no van al feed
            severity, alert = "debug", None
        else:
            severity, alert = "info", None

        summaries = {
            "plan_recalc": f"Recálculo de plan {plan_date or ''} -> {status}",
            "order_change": f"{method} {path.removeprefix('/rutas')} -> {status}",
            "login_ok": "Login correcto",
            "login_fail": f"Login fallido -> {status}",
            "app_load": "Carga de la app /rutas",
        }
        summary = summaries.get(action) or f"{method} {full_path} -> {status}"

        return {
            "ts": ts,
            "service": "hcvrp-hcvrp-1",
            "kind": "static" if action == "static" else "api",
            "severity": severity,
            "summary": summary,
            "alert": alert,
            "meta": {
                "action": action,
                "method": method,
                "path": path,
                "date": plan_date,
                "status": status,
            },
        }

    is_err = _has_error_text(line)
    return {
        "ts": ts,
        "service": "hcvrp-hcvrp-1",
        "kind": "log",
        "severity": "error" if is_err else "info",
        "summary": line[:180],
        "alert": "Error en hcvrp-hcvrp-1" if is_err else None,
        "meta": {},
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
            'INFO:     172.19.0.1:52510 - "POST /rutas/api/plan/recalcular?date=2026-12-01 HTTP/1.1" 202 Accepted',
        ),
        (
            "hcvrp-hcvrp-1",
            'INFO:     172.19.0.1:52510 - "GET /rutas/api/plan?date=2026-12-01 HTTP/1.1" 200 OK',
        ),
    ]

    for container, msg in samples:
        ev = parse_line(container, msg, "2026-11-19T22:40:00Z")
        print(f"--- {container} ---")
        pprint.pprint(ev, sort_dicts=False)