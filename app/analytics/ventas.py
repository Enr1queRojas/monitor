"""Indicadores de ventasgg-sales-bot: mensajes, disponibilidad, webhooks, costo estimado."""

import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from app.analytics.common import (
    DAYS,
    Window,
    coverage,
    kpi,
    local,
    parse_ts,
    pctl,
    ratio,
)
from app.config import TZ, TZ_NAME
from app.parsers.common import UVICORN_ACCESS_RE
from app.pricing import VENTAS_MODEL, call_cost
from app.storage import History

V_RE = {
    "rejected": re.compile(r"Evento rechazado: firma"),
    "received": re.compile(r"Mensajes recibidos: (\d+) \(nuevos: (\d+)"),
    "sent": re.compile(r"Mensaje (\d+) enviado"),
    "status": re.compile(r"Mensaje (\d+): (sent|delivered|read|failed)"),
    "agent": re.compile(r"Agente: intent=(\S+).*tokens=(\d+)/(\d+)"),
    "quality": re.compile(r"WhatsApp conectado:.*calidad (\w+)"),
    "restart": re.compile(r"Servicio iniciado"),
    "graph": re.compile(r"graph\.facebook\.com\S*\s.*\"HTTP/[\d.]+ (\d{3})"),
}
INCIDENT_MIN = 3  # minutos sin health check que cuentan como caída


def build_ventas(history: History, now: datetime | None = None) -> dict[str, Any]:
    svc = "ventasgg-sales-bot"
    w = Window(now)
    rows = history.lines(svc)
    hb = history.heartbeat_minutes(svc)

    wh_ok = [0] * DAYS
    wh_rej = [0] * DAYS
    msgs_daily = [0] * DAYS
    rej_total = rej_30 = 0
    last_rej: str | None = None
    received_30 = sent_30 = 0
    delivered: set[str] = set()
    read: set[str] = set()
    sent_ids_30: set[str] = set()
    intents: Counter = Counter()
    tok_in = tok_out = 0
    agent_cost_total = 0.0
    agent_calls_total = 0
    graph_30 = graph_ok_30 = 0
    quality: str | None = None
    restarts: list[str] = []
    errors_30 = 0
    pending_in: str | None = None
    resp_times: list[float] = []

    for ts, line in rows:
        dt = local(ts)
        in30 = w.in_30(dt)
        i = w.day_index(dt)
        m_access = UVICORN_ACCESS_RE.search(line)
        if m_access and m_access.group("path").startswith("/webhook/whatsapp"):
            if int(m_access.group("status")) < 400 and i is not None:
                wh_ok[i] += 1
            continue
        if V_RE["rejected"].search(line):
            rej_total += 1
            last_rej = ts
            if in30:
                rej_30 += 1
            if i is not None:
                wh_rej[i] += 1
            continue
        if m := V_RE["received"].search(line):
            n_new = int(m.group(2))
            if in30:
                received_30 += n_new
            if i is not None:
                msgs_daily[i] += n_new
            if n_new:
                pending_in = ts
            continue
        if m := V_RE["sent"].search(line):
            if in30:
                sent_30 += 1
                sent_ids_30.add(m.group(1))
            if pending_in:
                resp_times.append((parse_ts(ts) - parse_ts(pending_in)).total_seconds())
                pending_in = None
            continue
        if m := V_RE["status"].search(line):
            if m.group(2) == "delivered":
                delivered.add(m.group(1))
            elif m.group(2) == "read":
                read.add(m.group(1))
            continue
        if m := V_RE["agent"].search(line):
            tin, tout = int(m.group(2)), int(m.group(3))
            agent_calls_total += 1
            agent_cost_total += call_cost("openai", VENTAS_MODEL, tin, 0, tout)
            if in30:
                intents[m.group(1)] += 1
                tok_in += tin
                tok_out += tout
            continue
        if m := V_RE["quality"].search(line):
            quality = m.group(1)
            continue
        if V_RE["restart"].search(line):
            restarts.append(ts)
            continue
        if m := V_RE["graph"].search(line):
            if in30:
                graph_30 += 1
                graph_ok_30 += m.group(1) == "200"
            continue
        if in30 and any(t in line.lower() for t in ("error", "traceback", "exception", "critical")):
            errors_30 += 1

    # Disponibilidad a partir de los minutos con health check
    start = max(w.start_30, local(hb[0][2])) if hb else w.start_30
    minutes = sorted(
        datetime.fromisoformat(m + ":00+00:00").astimezone(TZ)
        for m, _, _ in hb
        if datetime.fromisoformat(m + ":00+00:00") >= start.astimezone(UTC) - timedelta(minutes=1)
    )
    incidents: list[tuple[datetime, datetime]] = []
    prev = start
    for mdt in (minutes + [w.now]) if hb else []:
        gap = (mdt - prev).total_seconds() / 60
        if gap > INCIDENT_MIN:
            incidents.append((prev, mdt))
        prev = max(prev, mdt)
    window_min = max(1.0, (w.now - start).total_seconds() / 60)
    down_min = sum((b - a).total_seconds() / 60 - 1 for a, b in incidents)
    availability = max(0.0, 100 - down_min / window_min * 100) if hb else None

    hb_daily = [0] * DAYS
    for mdt in minutes:
        i = w.day_index(mdt)
        if i is not None:
            hb_daily[i] += 1
    avail_daily: list[float | None] = []
    for i, d in enumerate(w.days):
        day_start = datetime.combine(d, datetime.min.time(), TZ)
        day_end = min(day_start + timedelta(days=1), w.now)
        lo = max(day_start, start)
        expected = (day_end - lo).total_seconds() / 60
        # None = día sin historia (antes del primer health check registrado)
        avail_daily.append(round(min(100.0, hb_daily[i] / expected * 100), 1) if expected > 0 else None)

    last_hb = hb[-1][2] if hb else None
    hb_age_min = (w.now - local(last_hb)).total_seconds() / 60 if last_hb else None

    kpis = [
        kpi(
            "Disponibilidad (30 d)",
            round(availability, 2) if availability is not None else "sin datos",
            "pct" if availability is not None else "text",
            f"{len(incidents)} caídas de más de {INCIDENT_MIN} min sin health check",
            None
            if availability is None
            else ("good" if availability >= 99.5 else ("warning" if availability >= 98 else "critical")),
        ),
        kpi(
            "Último health check",
            last_hb,
            "ts",
            "health de Docker y /webhook/health",
            None if hb_age_min is None else ("good" if hb_age_min < 3 else "critical"),
        ),
        kpi(
            "Webhooks rechazados (30 d)",
            rej_30,
            "int",
            f"firma X-Hub-Signature inválida · último {local(last_rej).strftime('%d %b %H:%M')}"
            if last_rej
            else "firma X-Hub-Signature inválida",
            "warning" if last_rej and (w.now - local(last_rej)).days < 7 else ("good" if not last_rej else None),
        ),
        kpi("Mensajes de clientes (30 d)", received_30, "int", f"{sent_30} respuestas enviadas"),
        kpi(
            "Entregados / leídos",
            f"{ratio(len(sent_ids_30 & delivered), len(sent_ids_30)):.0f}% / {ratio(len(sent_ids_30 & read), len(sent_ids_30)):.0f}%",
            "text",
            "de las respuestas enviadas en 30 d",
        ),
        kpi(
            "Costo OpenAI del agente",
            agent_cost_total,
            "usd",
            f"{agent_calls_total} respuestas · precio supuesto {VENTAS_MODEL}",
        ),
        kpi(
            "Calidad del número WhatsApp",
            quality or "—",
            "text",
            "según el último arranque del worker",
            None if not quality else ("good" if quality.upper() in ("GREEN", "HIGH") else "warning"),
        ),
        kpi(
            "Chequeos Meta Graph OK",
            ratio(graph_ok_30, graph_30),
            "pct",
            f"{graph_30} llamadas en 30 d · errores en logs: {errors_30}",
            "good" if graph_30 and graph_ok_30 == graph_30 else ("warning" if graph_30 else None),
        ),
    ]

    sections = [
        {
            "type": "stacked_daily",
            "width": "half",
            "title": "Webhooks de WhatsApp por día",
            "subtitle": "Aceptados vs rechazados por firma inválida",
            "fmt": "int",
            "days": w.day_keys(),
            "series": [
                {"key": "aceptados", "label": "Aceptados", "values": wh_ok},
                {"key": "rechazados", "label": "Rechazados (firma)", "values": wh_rej},
            ],
        },
        {
            "type": "stacked_daily",
            "width": "half",
            "title": "Disponibilidad diaria",
            "subtitle": "% de minutos del día con health check",
            "fmt": "pct",
            "max": 100,
            "days": w.day_keys(),
            "series": [{"key": "disp", "label": "Disponibilidad", "values": avail_daily}],
        },
        {
            "type": "hbars",
            "width": "half",
            "title": "Embudo de mensajes",
            "subtitle": "Últimos 30 días",
            "fmt": "int",
            "items": [
                {"label": "Mensajes de clientes (nuevos)", "value": received_30},
                {"label": "Respuestas enviadas", "value": sent_30},
                {"label": "Entregadas", "value": len(sent_ids_30 & delivered)},
                {"label": "Leídas", "value": len(sent_ids_30 & read)},
            ],
        },
        {
            "type": "hbars",
            "width": "half",
            "title": "Intención detectada por el agente",
            "subtitle": f"Últimos 30 días · {tok_in:,} tok entrada / {tok_out:,} tok salida",
            "fmt": "int",
            "items": [{"label": k, "value": v} for k, v in intents.most_common()],
        },
        {
            "type": "stacked_daily",
            "width": "half",
            "title": "Mensajes de clientes por día",
            "subtitle": "Mensajes nuevos recibidos por el webhook",
            "fmt": "int",
            "days": w.day_keys(),
            "series": [{"key": "msgs", "label": "Mensajes", "values": msgs_daily}],
        },
        {
            "type": "table",
            "width": "half",
            "title": "Caídas recientes",
            "subtitle": f"Periodos de más de {INCIDENT_MIN} min sin health check (30 d)",
            "columns": [
                {"label": "Desde", "fmt": "ts"},
                {"label": "Hasta", "fmt": "ts"},
                {"label": "Duración", "fmt": "min"},
            ],
            "rows": [
                [a.isoformat(), b.isoformat(), round((b - a).total_seconds() / 60)]
                for a, b in sorted(incidents, key=lambda x: x[0], reverse=True)[:10]
            ],
            "empty": "Sin caídas en los últimos 30 días.",
        },
        {
            "type": "table",
            "width": "half",
            "title": "Reinicios del servicio",
            "subtitle": "Historia completa",
            "columns": [{"label": "Fecha", "fmt": "ts"}],
            "rows": [[t] for t in reversed(restarts[-10:])],
            "empty": "Sin reinicios registrados.",
        },
        {
            "type": "table",
            "width": "half",
            "title": "Tiempo de respuesta",
            "subtitle": "De mensaje recibido a respuesta enviada",
            "columns": [{"label": "Métrica", "fmt": "text"}, {"label": "Valor", "fmt": "text"}],
            "rows": [
                ["Respuestas medidas", f"{len(resp_times)}"],
                ["p50", f"{pctl(resp_times, 0.5):.1f} s"],
                ["p95", f"{pctl(resp_times, 0.95):.1f} s"],
                ["Máximo", f"{max(resp_times) if resp_times else 0:.1f} s"],
            ],
        },
    ]

    return {
        "service": svc,
        "title": "ventasgg · Bot de ventas por WhatsApp",
        "generated_at": w.now.isoformat(timespec="seconds"),
        "tz": TZ_NAME,
        "coverage": coverage(rows, last_hb),
        "notes": [
            "La disponibilidad se mide con los health checks que el contenedor registra cada minuto; "
            f"un hueco de más de {INCIDENT_MIN} min cuenta como caída.",
            f"ventasgg no registra el modelo de OpenAI: el costo usa el precio de {VENTAS_MODEL} "
            "(ajustable con VENTAS_MODEL / PRICES_JSON).",
        ],
        "kpis": kpis,
        "sections": sections,
    }
