"""
Indicadores por aplicación calculados sobre la historia persistente (history.py).

Cada `build_*` devuelve el mismo esquema, que el front pinta de forma genérica:
  {service, generated_at, tz, coverage, notes, kpis: [...], sections: [...]}

Tipos de sección: segbar, stacked_daily, columns, hbars, table, lines (vm_analytics.py).
Formatos (fmt): usd, int, pct, ms, s, tok, ts, date, text, bytes, num2.
"""

import re
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from history import History
from parsers import KV_RE, UVICORN_ACCESS_RE, _hcvrp_action
from pricing import (
    PRICES,
    TIER_LABELS,
    TIERS,
    TZ,
    TZ_NAME,
    VENTAS_MODEL,
    cache_savings,
    call_cost,
    price_for,
    tier_of,
)

DAYS = 30
_FRACTION_RE = re.compile(r"(\.\d{6})\d+")


# --- utilidades -------------------------------------------------------------
def parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(_FRACTION_RE.sub(r"\1", ts.replace("Z", "+00:00")))


def local(ts: str) -> datetime:
    return parse_ts(ts).astimezone(TZ)


def pctl(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def money(v: float) -> str:
    return f"${v:,.2f}" if abs(v) >= 1 else f"${v:,.4f}"


def ratio(a: float, b: float) -> float:
    return round(a / b * 100, 1) if b else 0.0


class Window:
    """Ventanas de tiempo en hora local: últimos 30 días y mes en curso."""

    def __init__(self, now: datetime | None = None) -> None:
        self.now = (now or datetime.now(timezone.utc)).astimezone(TZ)
        self.today = self.now.date()
        self.days: list[date] = [self.today - timedelta(days=i) for i in range(DAYS - 1, -1, -1)]
        self.start_30 = datetime.combine(self.days[0], datetime.min.time(), TZ)
        self.month_start = datetime.combine(self.today.replace(day=1), datetime.min.time(), TZ)
        nxt = (self.today.replace(day=28) + timedelta(days=4)).replace(day=1)
        self.days_in_month = (nxt - self.today.replace(day=1)).days

    def in_30(self, dt: datetime) -> bool:
        return dt >= self.start_30

    def in_month(self, dt: datetime) -> bool:
        return dt >= self.month_start

    def day_index(self, dt: datetime) -> int | None:
        i = (dt.date() - self.days[0]).days
        return i if 0 <= i < DAYS else None

    def month_projection(self, mtd: float) -> float:
        elapsed = (self.now - self.month_start).total_seconds() / 86400
        return mtd / elapsed * self.days_in_month if elapsed > 0.5 else mtd

    def day_keys(self) -> list[str]:
        return [d.isoformat() for d in self.days]


def kpi(label: str, value: Any, fmt: str, sub: str | None = None, status: str | None = None) -> dict:
    out: dict[str, Any] = {"label": label, "value": value, "fmt": fmt}
    if sub:
        out["sub"] = sub
    if status:
        out["status"] = status
    return out


def coverage(rows: list[tuple[str, str]], extra_last: str | None = None) -> dict:
    first = rows[0][0] if rows else None
    last = rows[-1][0] if rows else None
    if extra_last and (not last or extra_last > last):
        last = extra_last
    return {"first": first, "last": last, "lines": len(rows)}


# --- dbagg -------------------------------------------------------------------
def _new_request(ts: str) -> dict[str, Any]:
    return {
        "start": ts,
        "end": None,
        "calls": [],
        "route": None,
        "confidence": None,
        "answer": None,
        "flags": set(),
    }


def build_dbagg(history: History, now: datetime | None = None) -> dict[str, Any]:
    svc = "dbagg-dbagg-1"
    w = Window(now)
    rows = history.lines(svc)

    requests: list[dict[str, Any]] = []
    orphan_calls: list[dict[str, Any]] = []
    stage_counts_30: Counter = Counter()
    gaps_30: Counter = Counter()
    cur: dict[str, Any] | None = None

    for ts, line in rows:
        kv = dict(KV_RE.findall(line))
        stage = kv.get("stage")
        if not stage:
            continue
        dt = local(ts)
        if w.in_30(dt):
            stage_counts_30[stage] += 1
            if stage == "gap_logged":
                gaps_30[kv.get("category", "sin_categoria")] += 1

        if stage in ("message_accepted", "voice_accepted"):
            # Una nota de voz abre con voice_accepted (sin message_accepted); si después
            # llegara un message_accepted del mismo flujo, no se parte en dos mensajes.
            continuing_voice = (
                stage == "message_accepted" and cur is not None and "voice" in cur["flags"]
                and all(c["task"] == "transcription" for c in cur["calls"])
            )
            if not continuing_voice:
                if cur:
                    requests.append(cur)  # quedó sin send_ok
                cur = _new_request(ts)
                if stage == "voice_accepted":
                    cur["flags"].add("voice")
        elif stage == "provider_usage":
            inp = int(kv["input_tokens"]) if kv.get("input_tokens", "None").isdigit() else 0
            cached = int(kv["cached_input_tokens"]) if kv.get("cached_input_tokens", "None").isdigit() else 0
            out = int(kv["output_tokens"]) if kv.get("output_tokens", "None").isdigit() else 0
            try:
                dur = float(kv.get("duration_ms", ""))
            except ValueError:
                dur = None
            call = {
                "ts": ts,
                "provider": (kv.get("provider") or "").lower(),
                "model": kv.get("model"),
                "task": kv.get("task") or "otro",
                "status": kv.get("status"),
                "input": inp,
                "cached": cached,
                "output": out,
                "total": inp + out,
                "duration_ms": dur,
            }
            call["cost"] = call_cost(call["provider"], call["model"], inp, cached, out)
            call["savings"] = cache_savings(call["provider"], call["model"], cached)
            (cur["calls"] if cur else orphan_calls).append(call)
        elif cur is not None:
            if stage == "routing_selected":
                cur["route"] = kv.get("route")
                try:
                    cur["confidence"] = float(kv.get("confidence", ""))
                except ValueError:
                    pass
            elif stage == "business_answer":
                cur["answer"] = kv.get("status")
            elif stage == "send_ok":
                cur["end"] = ts
                requests.append(cur)
                cur = None
            else:
                cur["flags"].add(stage)
    if cur:
        requests.append(cur)

    for r in requests:
        r["tier"] = tier_of(r["calls"])
        r["cost"] = sum(c["cost"] for c in r["calls"])
        r["openai_tokens"] = sum(c["total"] for c in r["calls"] if c["provider"].startswith("openai"))
        r["dt"] = local(r["start"])
        r["resp_s"] = (
            (parse_ts(r["end"]) - parse_ts(r["start"])).total_seconds() if r["end"] else None
        )

    all_calls = [c for r in requests for c in r["calls"]] + orphan_calls
    r30 = [r for r in requests if w.in_30(r["dt"])]
    c30 = [c for c in all_calls if w.in_30(local(c["ts"]))]

    cost_total = sum(c["cost"] for c in all_calls)
    cost_30 = sum(c["cost"] for c in c30)
    cost_mtd = sum(c["cost"] for c in all_calls if w.in_month(local(c["ts"])))
    savings_total = sum(c["savings"] for c in all_calls)
    oai_in = sum(c["input"] for c in all_calls if c["provider"] == "openai")
    oai_cached = sum(c["cached"] for c in all_calls if c["provider"] == "openai")
    delivered_30 = [r for r in r30 if r["end"]]
    resp_30 = [r["resp_s"] for r in delivered_30 if r["resp_s"] is not None]
    paid_30 = [r for r in r30 if r["cost"] > 0]
    free_30 = [r for r in r30 if r["tier"] in ("atajo", "jev")]

    tier_keys = [k for k, _ in TIERS]
    by_tier = {k: [r for r in r30 if r["tier"] == k] for k in tier_keys}

    kpis = [
        kpi("Costo total", cost_total, "usd", f"desde {local(rows[0][0]).strftime('%d %b %Y')}" if rows else None),
        kpi("Costo últimos 30 días", cost_30, "usd", f"{len(r30)} mensajes"),
        kpi(
            "Mes en curso",
            cost_mtd,
            "usd",
            f"proyección al cierre {money(w.month_projection(cost_mtd))}",
        ),
        kpi(
            "Costo por mensaje (30 d)",
            cost_30 / len(r30) if r30 else 0,
            "usd",
            f"{money(sum(r['cost'] for r in paid_30) / len(paid_30))} en los que usaron OpenAI" if paid_30 else None,
        ),
        kpi("Mensajes sin costo OpenAI", ratio(len(free_30), len(r30)), "pct", "atajo + solo JEV (30 d)"),
        kpi(
            "Ahorro por caché",
            savings_total,
            "usd",
            f"cache hit OpenAI {ratio(oai_cached, oai_in)}%",
        ),
        kpi(
            "Respuesta p50 / p95",
            f"{pctl(resp_30, .5):.1f} s / {pctl(resp_30, .95):.1f} s",
            "text",
            "de mensaje aceptado a enviado (30 d)",
        ),
        kpi(
            "Tasa de respuesta",
            ratio(len(delivered_30), len(r30)),
            "pct",
            f"{len(delivered_30)} de {len(r30)} con send_ok",
            "good" if not r30 or len(delivered_30) / len(r30) >= 0.98 else "warning",
        ),
    ]

    # Distribución por tier
    segbar = {
        "type": "segbar",
        "width": "half",
        "title": "Cuánto va por cada camino",
        "subtitle": "Últimos 30 días · % de mensajes y % del costo",
        "keys": tier_keys,
        "bars": [
            {
                "label": "Mensajes",
                "fmt": "int",
                "parts": [{"key": k, "label": TIER_LABELS[k], "value": len(by_tier[k])} for k in tier_keys],
            },
            {
                "label": "Costo",
                "fmt": "usd",
                "parts": [
                    {"key": k, "label": TIER_LABELS[k], "value": sum(r["cost"] for r in by_tier[k])}
                    for k in tier_keys
                ],
            },
        ],
    }
    tier_table = {
        "type": "table",
        "width": "half",
        "title": "Detalle por camino",
        "subtitle": "Últimos 30 días",
        "columns": [
            {"label": "Camino", "fmt": "key"},
            {"label": "Mensajes", "fmt": "int"},
            {"label": "% msgs", "fmt": "pct"},
            {"label": "Costo", "fmt": "usd"},
            {"label": "% costo", "fmt": "pct"},
            {"label": "$/msg", "fmt": "usd"},
            {"label": "Resp. p50", "fmt": "s"},
        ],
        "rows": [
            [
                {"key": k, "label": TIER_LABELS[k]},
                len(by_tier[k]),
                ratio(len(by_tier[k]), len(r30)),
                sum(r["cost"] for r in by_tier[k]),
                ratio(sum(r["cost"] for r in by_tier[k]), cost_30),
                sum(r["cost"] for r in by_tier[k]) / len(by_tier[k]) if by_tier[k] else 0,
                pctl([r["resp_s"] for r in by_tier[k] if r["resp_s"] is not None], .5),
            ]
            for k in tier_keys
        ],
    }

    cost_daily = {k: [0.0] * DAYS for k in tier_keys}
    msgs_daily = {k: [0] * DAYS for k in tier_keys}
    for r in requests:
        i = w.day_index(r["dt"])
        if i is not None:
            cost_daily[r["tier"]][i] += r["cost"]
            msgs_daily[r["tier"]][i] += 1
    daily_cost = {
        "type": "stacked_daily",
        "width": "half",
        "title": "Costo diario",
        "subtitle": "USD por día, por camino",
        "fmt": "usd",
        "days": w.day_keys(),
        "series": [{"key": k, "label": TIER_LABELS[k], "values": [round(v, 6) for v in cost_daily[k]]} for k in tier_keys],
    }
    daily_msgs = {
        "type": "stacked_daily",
        "width": "half",
        "title": "Mensajes diarios",
        "subtitle": "Mensajes atendidos por día, por camino",
        "fmt": "int",
        "days": w.day_keys(),
        "series": [{"key": k, "label": TIER_LABELS[k], "values": msgs_daily[k]} for k in tier_keys],
    }

    by_task: dict[str, list[dict]] = defaultdict(list)
    for c in c30:
        by_task[f"{c['provider']} · {c['task']}"].append(c)
    task_bars = {
        "type": "hbars",
        "width": "half",
        "title": "Costo por tarea de modelo",
        "subtitle": "Últimos 30 días",
        "fmt": "usd",
        "items": sorted(
            (
                {
                    "label": k,
                    "value": sum(c["cost"] for c in v),
                    "sub": f"{len(v)} llamadas · {sum(c['total'] for c in v):,} tok",
                }
                for k, v in by_task.items()
            ),
            key=lambda it: -it["value"],
        ),
    }
    latency_table = {
        "type": "table",
        "width": "half",
        "title": "Latencia por modelo y tarea",
        "subtitle": "Últimos 30 días",
        "columns": [
            {"label": "Modelo · tarea", "fmt": "text"},
            {"label": "Llamadas", "fmt": "int"},
            {"label": "p50", "fmt": "ms"},
            {"label": "p95", "fmt": "ms"},
            {"label": "Máx", "fmt": "ms"},
        ],
        "rows": sorted(
            (
                [
                    k,
                    len(v),
                    pctl([c["duration_ms"] for c in v if c["duration_ms"] is not None], .5),
                    pctl([c["duration_ms"] for c in v if c["duration_ms"] is not None], .95),
                    max((c["duration_ms"] or 0) for c in v),
                ]
                for k, v in by_task.items()
            ),
            key=lambda row: -row[1],
        ),
    }

    by_route: dict[str, list[dict]] = defaultdict(list)
    for r in r30:
        by_route[r["route"] or "(sin ruteo)"].append(r)
    route_table = {
        "type": "table",
        "width": "half",
        "title": "Rutas de negocio",
        "subtitle": "Últimos 30 días · confianza que dio JEV y cuántas veces hubo que caer a OpenAI",
        "columns": [
            {"label": "Ruta", "fmt": "text"},
            {"label": "Mensajes", "fmt": "int"},
            {"label": "% fallback", "fmt": "pct"},
            {"label": "Conf. JEV", "fmt": "num2"},
            {"label": "Costo", "fmt": "usd"},
            {"label": "$/msg", "fmt": "usd"},
        ],
        "rows": sorted(
            (
                [
                    k,
                    len(v),
                    ratio(sum(1 for r in v if r["tier"] == "openai"), len(v)),
                    (
                        sum(r["confidence"] for r in v if r["confidence"] is not None)
                        / max(1, sum(1 for r in v if r["confidence"] is not None))
                    ),
                    sum(r["cost"] for r in v),
                    sum(r["cost"] for r in v) / len(v),
                ]
                for k, v in by_route.items()
            ),
            key=lambda row: -row[1],
        ),
    }

    hours = [0] * 24
    for r in r30:
        hours[r["dt"].hour] += 1
    hours_chart = {
        "type": "columns",
        "width": "half",
        "title": "Mensajes por hora del día",
        "subtitle": f"Últimos 30 días · hora local ({TZ_NAME})",
        "fmt": "int",
        "categories": [f"{h:02d}" for h in range(24)],
        "values": hours,
    }

    answered = sum(1 for r in r30 if r["answer"] == "answered")
    clar = sum(1 for r in r30 if r["answer"] == "needs_clarification")
    quality = {
        "type": "hbars",
        "width": "half",
        "title": "Resultado de las respuestas",
        "subtitle": "Últimos 30 días",
        "fmt": "int",
        "items": [
            {"label": "Respondidos (send_ok)", "value": len(delivered_30)},
            {"label": "Respuesta de negocio completa", "value": answered},
            {"label": "Pidió aclaración al cliente", "value": clar},
            {"label": "Cliente no encontrado (reintento)", "value": stage_counts_30["customer_not_found_retry"]},
            {"label": "Pidió fechas del estado de cuenta", "value": stage_counts_30["statement_needs_dates"]},
            {"label": "Documentos enviados", "value": stage_counts_30["document_ok"]},
            {"label": "Notas de voz transcritas", "value": stage_counts_30["voice_transcribed"]},
            {"label": "Duplicados / rate limit ignorados", "value": stage_counts_30["ignored_duplicate_rate_or_length"]},
            *[{"label": f"Gap: {k}", "value": v} for k, v in gaps_30.most_common()],
        ],
    }

    top = sorted(r30, key=lambda r: -r["cost"])[:8]
    top_table = {
        "type": "table",
        "width": "full",
        "title": "Mensajes más caros",
        "subtitle": "Últimos 30 días",
        "columns": [
            {"label": "Fecha", "fmt": "ts"},
            {"label": "Ruta", "fmt": "text"},
            {"label": "Camino", "fmt": "key"},
            {"label": "Llamadas", "fmt": "int"},
            {"label": "Tokens OpenAI", "fmt": "tok"},
            {"label": "Costo", "fmt": "usd"},
            {"label": "Respuesta", "fmt": "s"},
        ],
        "rows": [
            [
                r["start"],
                r["route"] or "—",
                {"key": r["tier"], "label": TIER_LABELS[r["tier"]]},
                len(r["calls"]),
                r["openai_tokens"],
                r["cost"],
                r["resp_s"],
            ]
            for r in top
        ],
    }

    p = price_for("openai", "gpt-4.1-mini")
    j = price_for("jev", "jev")
    return {
        "service": svc,
        "title": "dbagg · Agente de cobranza y estados de cuenta",
        "generated_at": w.now.isoformat(timespec="seconds"),
        "tz": TZ_NAME,
        "coverage": coverage(rows),
        "notes": [
            f"Costos estimados con precio público de gpt-4.1-mini: ${p['input']}/${p['cached']}/${p['output']} "
            f"por 1M tokens (entrada / caché / salida). JEV: ${j['input']}/${j['output']} (modelo propio). "
            "Ajustable con PRICES_JSON.",
            "Un mensaje va de message_accepted a send_ok. Camino: atajo = sin modelo; solo JEV; "
            "JEV + OpenAI = JEV rutea y OpenAI extrae; OpenAI (fallback) = OpenAI tuvo que rutear.",
        ],
        "kpis": kpis,
        "sections": [
            segbar,
            tier_table,
            daily_cost,
            daily_msgs,
            task_bars,
            latency_table,
            route_table,
            hours_chart,
            quality,
            top_table,
        ],
    }


# --- ventasgg ----------------------------------------------------------------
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
        datetime.fromisoformat(m + ":00+00:00").astimezone(TZ) for m, _, _ in hb
        if datetime.fromisoformat(m + ":00+00:00") >= start.astimezone(timezone.utc) - timedelta(minutes=1)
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
            None if availability is None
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
            f"firma X-Hub-Signature inválida · último {local(last_rej).strftime('%d %b %H:%M')}" if last_rej else "firma X-Hub-Signature inválida",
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
                ["p50", f"{pctl(resp_times, .5):.1f} s"],
                ["p95", f"{pctl(resp_times, .95):.1f} s"],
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


# --- hcvrp -------------------------------------------------------------------
ID_RE = re.compile(r"/[0-9]+(/|$)")
WRITE_LABELS = {
    "plan_recalc": "Recálculo de plan",
    "order_change": "Cambio en pedidos",
    "write": "Otro cambio",
}


def _lead_bucket(days: int) -> int:
    if days < 0:
        return 0
    if days == 0:
        return 1
    if days == 1:
        return 2
    if days == 2:
        return 3
    if days <= 7:
        return 4
    return 5


def build_hcvrp(history: History, now: datetime | None = None) -> dict[str, Any]:
    svc = "hcvrp-hcvrp-1"
    w = Window(now)
    rows = history.lines(svc)

    cats = ("lecturas", "cambios", "sesion")
    cat_labels = {"lecturas": "Lecturas", "cambios": "Cambios", "sesion": "Sesión / login"}
    daily = {c: [0] * DAYS for c in cats}
    hours = [0] * 24
    active_days: set[date] = set()
    counts_30: Counter = Counter()
    endpoints_30: Counter = Counter()
    plan_dates: dict[str, list[datetime]] = defaultdict(list)
    lead = [0] * 6
    writes: list[list[Any]] = []
    logins: list[list[Any]] = []
    err5_30 = err4_30 = api_30 = 0
    last_activity: str | None = None

    for ts, line in rows:
        m = UVICORN_ACCESS_RE.search(line)
        if not m:
            continue
        method, full_path, status = m.group("method"), m.group("path"), int(m.group("status"))
        url = urlparse(full_path)
        path = url.path
        action = _hcvrp_action(method, path)
        if action in ("static", "redirect"):
            continue
        dt = local(ts)
        in30 = w.in_30(dt)
        i = w.day_index(dt)
        last_activity = ts

        if action in ("login", "session_check") or path.endswith("/logout"):
            cat = "sesion"
        elif method == "GET":
            cat = "lecturas"
        else:
            cat = "cambios"

        if action == "login":
            logins.append([ts, "Correcto" if status < 400 else f"Fallido ({status})"])
        if cat == "cambios":
            label = WRITE_LABELS.get(action, "Otro cambio")
            writes.append([ts, f"{label}: {method} {path.removeprefix('/rutas')}", status])

        if i is not None:
            daily[cat][i] += 1
        if not in30:
            continue

        active_days.add(dt.date())
        hours[dt.hour] += 1
        api_30 += 1
        if action == "app_load":
            endpoint = "/rutas/ (abrir app)"
        else:
            endpoint = ID_RE.sub(r"/:id\1", path.removeprefix("/rutas"))
        endpoints_30[f"{method} {endpoint}"] += 1
        if status >= 500:
            err5_30 += 1
        elif status >= 400 and action != "session_check":
            err4_30 += 1
        if action == "login":
            counts_30["login_ok" if status < 400 else "login_fail"] += 1
        else:
            counts_30[action] += 1
        if cat == "cambios":
            counts_30["cambios"] += 1

        plan_date = parse_qs(url.query).get("date", [None])[0]
        if action == "plan_view" and plan_date:
            plan_dates[plan_date].append(dt)
            try:
                lead[_lead_bucket((date.fromisoformat(plan_date) - dt.date()).days)] += 1
            except ValueError:
                pass

    changes_30 = counts_30["cambios"]
    logins_30 = counts_30["login_ok"] + counts_30["login_fail"]
    kpis = [
        kpi("Días con uso (30 d)", len(active_days), "int", f"de {DAYS} días"),
        kpi("Aperturas de la app", counts_30["app_load"], "int", "cargas de /rutas/ en 30 d"),
        kpi(
            "Consultas de plan",
            counts_30["plan_view"],
            "int",
            f"{counts_30['plan_view'] / len(active_days):.0f} por día con uso (incluye refresco automático)" if active_days else None,
        ),
        kpi("Recálculos de plan", counts_30["plan_recalc"], "int", "POST plan/recalcular en 30 d"),
        kpi("Cambios operativos", changes_30, "int", "pedidos, secuencias, escenarios, ubicaciones"),
        kpi(
            "Logins correctos / fallidos",
            f"{counts_30['login_ok']} / {counts_30['login_fail']}",
            "text",
            f"{ratio(counts_30['login_fail'], logins_30)}% de intentos fallidos" if logins_30 else "sin intentos en 30 d",
            "warning" if logins_30 and counts_30["login_fail"] / logins_30 > 0.5 else None,
        ),
        kpi(
            "Errores del servidor (5xx)",
            err5_30,
            "int",
            f"{ratio(err5_30, api_30)}% de {api_30} peticiones · 4xx: {err4_30}",
            "good" if err5_30 == 0 else "critical",
        ),
        kpi("Última actividad", last_activity, "ts", "última petición de un usuario"),
    ]

    lead_labels = ["Fecha pasada", "Mismo día", "1 día antes", "2 días antes", "3–7 días antes", "8+ días antes"]
    sections = [
        {
            "type": "stacked_daily",
            "width": "half",
            "title": "Peticiones a la API por día",
            "subtitle": "Lecturas, cambios y sesión (sin assets)",
            "fmt": "int",
            "days": w.day_keys(),
            "series": [{"key": c, "label": cat_labels[c], "values": daily[c]} for c in cats],
        },
        {
            "type": "columns",
            "width": "half",
            "title": "Actividad por hora del día",
            "subtitle": f"Últimos 30 días · hora local ({TZ_NAME})",
            "fmt": "int",
            "categories": [f"{h:02d}" for h in range(24)],
            "values": hours,
        },
        {
            "type": "columns",
            "width": "half",
            "title": "Con cuánta anticipación se consulta el plan",
            "subtitle": "Fecha del plan vs. día de la consulta (30 d)",
            "fmt": "int",
            "categories": lead_labels,
            "values": lead,
        },
        {
            "type": "table",
            "width": "half",
            "title": "Fechas de plan más consultadas",
            "subtitle": "Últimos 30 días",
            "columns": [
                {"label": "Fecha del plan", "fmt": "text"},
                {"label": "Consultas", "fmt": "int"},
                {"label": "Primera", "fmt": "ts"},
                {"label": "Última", "fmt": "ts"},
            ],
            "rows": [
                [d, len(v), min(v).isoformat(), max(v).isoformat()]
                for d, v in sorted(plan_dates.items(), key=lambda kv: -len(kv[1]))[:8]
            ],
            "empty": "Sin consultas de plan en 30 días.",
        },
        {
            "type": "hbars",
            "width": "half",
            "title": "Endpoints más usados",
            "subtitle": "Últimos 30 días",
            "fmt": "int",
            "items": [{"label": k, "value": v} for k, v in endpoints_30.most_common(10)],
        },
        {
            "type": "table",
            "width": "half",
            "title": "Cambios recientes",
            "subtitle": "Escrituras sobre plan, pedidos y clientes",
            "columns": [
                {"label": "Fecha", "fmt": "ts"},
                {"label": "Operación", "fmt": "text"},
                {"label": "HTTP", "fmt": "int"},
            ],
            "rows": list(reversed(writes[-10:])),
            "empty": "Sin cambios registrados.",
        },
        {
            "type": "table",
            "width": "half",
            "title": "Intentos de acceso",
            "subtitle": "Historia completa",
            "columns": [{"label": "Fecha", "fmt": "ts"}, {"label": "Resultado", "fmt": "text"}],
            "rows": list(reversed(logins[-10:])),
            "empty": "Sin intentos de login registrados.",
        },
    ]

    return {
        "service": svc,
        "title": "hcvrp · Planeador de rutas",
        "generated_at": w.now.isoformat(timespec="seconds"),
        "tz": TZ_NAME,
        "coverage": coverage(rows),
        "notes": [
            "hcvrp solo registra peticiones HTTP: no expone tokens ni costo de modelos.",
            "Las consultas de plan incluyen el refresco automático de la pantalla abierta.",
        ],
        "kpis": kpis,
        "sections": sections,
    }


BUILDERS: dict[str, Callable[[History], dict[str, Any]]] = {
    "dbagg-dbagg-1": build_dbagg,
    "ventasgg-sales-bot": build_ventas,
    "hcvrp-hcvrp-1": build_hcvrp,
}


class AnalyticsCache:
    def __init__(
        self,
        history: History,
        ttl: float = 15.0,
        extra: dict[str, Callable[[History], dict[str, Any]]] | None = None,
    ) -> None:
        self._history = history
        self._ttl = ttl
        self._builders = {**BUILDERS, **(extra or {})}
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def get(self, service: str) -> dict[str, Any] | None:
        builder = self._builders.get(service)
        if not builder:
            return None
        with self._lock:
            hit = self._cache.get(service)
            if hit and time.monotonic() - hit[0] < self._ttl:
                return hit[1]
            data = builder(self._history)
            self._cache[service] = (time.monotonic(), data)
            return data
