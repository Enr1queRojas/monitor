"""Indicadores de hcvrp: uso del planeador, recálculos, cambios en pedidos, logins."""

import re
from collections import Counter, defaultdict
from datetime import date, datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.analytics.common import DAYS, Window, coverage, kpi, local, ratio
from app.config import TZ_NAME
from app.parsers.common import UVICORN_ACCESS_RE
from app.parsers.hcvrp import hcvrp_action
from app.storage import History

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
        action = hcvrp_action(method, path)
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
            f"{counts_30['plan_view'] / len(active_days):.0f} por día con uso (incluye refresco automático)"
            if active_days
            else None,
        ),
        kpi("Recálculos de plan", counts_30["plan_recalc"], "int", "POST plan/recalcular en 30 d"),
        kpi("Cambios operativos", changes_30, "int", "pedidos, secuencias, escenarios, ubicaciones"),
        kpi(
            "Logins correctos / fallidos",
            f"{counts_30['login_ok']} / {counts_30['login_fail']}",
            "text",
            f"{ratio(counts_30['login_fail'], logins_30)}% de intentos fallidos"
            if logins_30
            else "sin intentos en 30 d",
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
