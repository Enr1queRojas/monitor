"""Parser de los logs de ventasgg-sales-bot (bot de WhatsApp + Graph API)."""

import re
from typing import Any

from app.parsers.common import UVICORN_ACCESS_RE, has_error_text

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
        ok = ("HTTP/1.1 200" in line or "200 OK" in line) and not has_error_text(line)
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

    is_err = has_error_text(line)
    return {
        "ts": ts,
        "service": "ventasgg-sales-bot",
        "kind": "log",
        "severity": "error" if is_err else "info",
        "summary": line[:180],
        "alert": "Error en ventasgg-sales-bot" if is_err else None,
        "meta": {},
    }
