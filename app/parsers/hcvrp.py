"""Parser de los logs de hcvrp (planeador de rutas; solo access logs de uvicorn)."""

from typing import Any
from urllib.parse import parse_qs, urlparse

from app.parsers.common import UVICORN_ACCESS_RE, has_error_text


def hcvrp_action(method: str, path: str) -> str:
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
        action = hcvrp_action(method, path)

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

    is_err = has_error_text(line)
    return {
        "ts": ts,
        "service": "hcvrp-hcvrp-1",
        "kind": "log",
        "severity": "error" if is_err else "info",
        "summary": line[:180],
        "alert": "Error en hcvrp-hcvrp-1" if is_err else None,
        "meta": {},
    }
