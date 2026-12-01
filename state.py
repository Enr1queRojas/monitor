import re
import threading
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any

from pricing import TIERS, call_cost, tier_of

DEFAULT_SERVICES = ["dbagg-dbagg-1", "ventasgg-sales-bot", "hcvrp-hcvrp-1"]

_FRACTION_RE = re.compile(r"(\.\d{6})\d+")
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_ts(ts: str | None) -> datetime | None:
    """Docker usa RFC3339 con nanosegundos ('...53.007615566Z'); Python acepta hasta microsegundos."""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(_FRACTION_RE.sub(r"\1", ts.replace("Z", "+00:00")))
    except ValueError:
        return None


def _sort_key(ev: dict[str, Any]) -> datetime:
    return _parse_ts(ev.get("ts")) or _EPOCH


def _push_sample(samples: list[float], value: float, limit: int) -> None:
    samples.append(value)
    if len(samples) > limit:
        samples.pop(0)


def _avg_max(samples: list[float], digits: int = 1) -> tuple[float, float]:
    if not samples:
        return 0.0, 0.0
    return round(sum(samples) / len(samples), digits), round(max(samples), digits)


class MonitorState:
    def __init__(
        self,
        services: list[str] | None = None,
        max_events: int = 500,
        max_alerts: int = 80,
        max_latency_samples: int = 200,
    ) -> None:
        self._lock = threading.Lock()
        self._services = services or list(DEFAULT_SERVICES)
        self._max_latency_samples = max_latency_samples
        self.events: deque[dict[str, Any]] = deque(maxlen=max_events)
        self.alerts: deque[dict[str, Any]] = deque(maxlen=max_alerts)
        self.by_service: dict[str, dict[str, Any]] = {
            name: self._empty_service_state(name) for name in self._services
        }

    @staticmethod
    def _empty_service_state(name: str) -> dict[str, Any]:
        return {
            "name": name,
            "status": "running",
            "last_seen": None,
            "last_activity": None,  # último evento que no es heartbeat/estático/polling
            "last_heartbeat": None,
            "counters": defaultdict(int),
            "resources": {
                "cpu_pct": 0.0,
                "mem_pct": 0.0,
                "mem_used": "—",
                "mem_limit": "—",
            },
            "dbagg": {
                "tokens": defaultdict(int),  # por proveedor: openai, jev
                "openai_input_tokens": 0,
                "openai_cached_tokens": 0,
                "openai_latency": [],
                "jev_latency": [],
                "e2e_latency": [],  # message_accepted -> send_ok, en segundos
                "pending_accept": None,
                "current_calls": None,  # llamadas del mensaje en curso (message_accepted -> send_ok)
                "tiers": {k: {"count": 0, "cost": 0.0} for k, _ in TIERS},
                "cost": 0.0,
                "gaps": defaultdict(int),
                "routes": defaultdict(int),
            },
            "hcvrp": {
                "actions": defaultdict(int),
                "last_plan_date": None,
                "last_recalc": None,
            },
        }

    def update_resources(self, stats_map: dict[str, dict[str, Any]]) -> None:
        with self._lock:
            for name, st in self.by_service.items():
                info = stats_map.get(name)
                if not info:
                    continue
                st["resources"] = {
                    "cpu_pct": info.get("cpu_pct", 0.0),
                    "mem_pct": info.get("mem_pct", 0.0),
                    "mem_used": info.get("mem_used", "—"),
                    "mem_limit": info.get("mem_limit", "—"),
                }

    def prime_heartbeat(self, service: str, last_ts: str | None, count: int) -> None:
        """Al arrancar desde la historia: último health check y cuántos hubo en 24 h."""
        with self._lock:
            st = self.by_service.setdefault(service, self._empty_service_state(service))
            if last_ts:
                st["last_heartbeat"] = last_ts
                st["last_seen"] = max(st["last_seen"] or "", last_ts)
            st["counters"]["heartbeat"] += count

    def set_service_status(self, service: str, status: str) -> None:
        with self._lock:
            st = self.by_service.setdefault(service, self._empty_service_state(service))
            st["status"] = status

    def ingest_event(self, ev: dict[str, Any] | None) -> None:
        if not ev:
            return

        with self._lock:
            svc = ev["service"]
            st = self.by_service.setdefault(svc, self._empty_service_state(svc))
            kind = ev.get("kind", "log")
            severity = ev.get("severity", "info")
            meta = ev.get("meta") or {}
            ts = ev.get("ts") or _now_iso()

            st["last_seen"] = ts
            st["counters"][kind] += 1
            st["counters"][severity] += 1

            if kind == "heartbeat":
                st["last_heartbeat"] = ts
                return

            if svc == "dbagg-dbagg-1":
                self._apply_dbagg(st, meta, ts)
            elif svc == "hcvrp-hcvrp-1":
                self._apply_hcvrp(st, meta, ts)

            # Estáticos y polling se cuentan, pero no ensucian el feed
            if kind == "static" or severity == "debug":
                return

            st["last_activity"] = ts
            self.events.append(ev)
            if ev.get("alert"):
                self.alerts.append(ev)

    def _apply_dbagg(self, st: dict[str, Any], meta: dict[str, Any], ts: str) -> None:
        metrics = st["dbagg"]
        stage = meta.get("stage")
        if stage:
            st["counters"][f"stage:{stage}"] += 1

        if stage == "voice_accepted":
            # Las notas de voz abren el flujo sin message_accepted
            metrics["pending_accept"] = ts
            metrics["current_calls"] = []
            metrics["voice_open"] = True
        elif stage == "message_accepted":
            if not (metrics.get("voice_open") and metrics["current_calls"] is not None):
                metrics["pending_accept"] = ts
                metrics["current_calls"] = []
            metrics["voice_open"] = False
        elif stage == "send_ok":
            metrics["voice_open"] = False
            if metrics["pending_accept"]:
                start, end = _parse_ts(metrics["pending_accept"]), _parse_ts(ts)
                if start and end and end >= start:
                    _push_sample(
                        metrics["e2e_latency"], (end - start).total_seconds(), self._max_latency_samples
                    )
            calls = metrics["current_calls"]
            if calls is not None:
                tier = metrics["tiers"][tier_of(calls)]
                tier["count"] += 1
                tier["cost"] += sum(c["cost"] for c in calls)
            metrics["pending_accept"] = None
            metrics["current_calls"] = None

        if stage == "provider_usage":
            provider = (meta.get("provider") or "otro").lower()
            tokens = meta.get("total_tokens") or 0
            metrics["tokens"][provider] += tokens

            duration = meta.get("duration_ms")
            if duration is not None:
                key = "openai_latency" if provider == "openai" else "jev_latency"
                _push_sample(metrics[key], float(duration), self._max_latency_samples)

            if provider == "openai":
                metrics["openai_input_tokens"] += meta.get("input_tokens") or 0
                metrics["openai_cached_tokens"] += meta.get("cached_input_tokens") or 0

            cost = call_cost(
                provider,
                meta.get("model"),
                meta.get("input_tokens"),
                meta.get("cached_input_tokens"),
                meta.get("output_tokens"),
            )
            metrics["cost"] += cost
            if metrics["current_calls"] is not None:
                metrics["current_calls"].append(
                    {"provider": provider, "task": meta.get("task"), "cost": cost}
                )

        if stage == "gap_logged" and meta.get("category"):
            metrics["gaps"][meta["category"]] += 1
        if stage == "routing_selected" and meta.get("route"):
            metrics["routes"][meta["route"]] += 1
        if stage == "business_answer" and meta.get("status"):
            st["counters"][f"answer:{meta['status']}"] += 1

    @staticmethod
    def _apply_hcvrp(st: dict[str, Any], meta: dict[str, Any], ts: str) -> None:
        action = meta.get("action")
        if not action:
            return
        metrics = st["hcvrp"]
        metrics["actions"][action] += 1
        if meta.get("status", 0) >= 500:
            metrics["actions"]["http_5xx"] += 1
        if action in ("plan_view", "plan_recalc") and meta.get("date"):
            metrics["last_plan_date"] = meta["date"]
        if action == "plan_recalc":
            metrics["last_recalc"] = ts

    def _dbagg_snapshot(self, db: dict[str, Any]) -> dict[str, Any]:
        tiers = {k: dict(v) for k, v in db["tiers"].items()}
        total_req = sum(t["count"] for t in tiers.values())
        for t in tiers.values():
            t["pct"] = round(t["count"] / total_req * 100, 1) if total_req else 0.0
            t["cost"] = round(t["cost"], 6)

        inp, cached = db["openai_input_tokens"], db["openai_cached_tokens"]
        oai_avg, oai_max = _avg_max(db["openai_latency"])
        jev_avg, _ = _avg_max(db["jev_latency"])
        e2e_avg, e2e_max = _avg_max(db["e2e_latency"])
        tokens = dict(db["tokens"])
        return {
            "total_tokens": sum(tokens.values()),
            "cost": round(db["cost"], 6),
            "tokens_by_provider": tokens,
            "openai_cache_pct": round(cached / inp * 100, 1) if inp else 0.0,
            "openai_avg_ms": oai_avg,
            "openai_max_ms": oai_max,
            "jev_avg_ms": jev_avg,
            "e2e_avg_s": e2e_avg,
            "e2e_max_s": e2e_max,
            "requests": total_req,
            "tiers": tiers,
            "gaps": dict(db["gaps"]),
            "routes": dict(sorted(db["routes"].items(), key=lambda kv: -kv[1])),
        }

    def snapshot(self, events_limit: int = 80, alerts_limit: int = 30) -> dict[str, Any]:
        with self._lock:
            services_out: dict[str, Any] = {}
            for name, st in self.by_service.items():
                hc = st["hcvrp"]
                services_out[name] = {
                    "name": name,
                    "status": st["status"],
                    "last_seen": st["last_seen"],
                    "last_activity": st["last_activity"],
                    "last_heartbeat": st["last_heartbeat"],
                    "resources": dict(st["resources"]),
                    "counters": dict(st["counters"]),
                    "dbagg": self._dbagg_snapshot(st["dbagg"]),
                    "hcvrp": {
                        "actions": dict(hc["actions"]),
                        "last_plan_date": hc["last_plan_date"],
                        "last_recalc": hc["last_recalc"],
                    },
                }

            # Al arrancar, los hilos de cada contenedor llegan intercalados: ordenar por timestamp real
            events = sorted(self.events, key=_sort_key)
            alerts = sorted(self.alerts, key=_sort_key)
            return {
                "ts": _now_iso(),
                "services": services_out,
                "events": events[-events_limit:],
                "alerts": alerts[-alerts_limit:],
            }


if __name__ == "__main__":
    import pprint
    from parsers import parse_line

    store = MonitorState()
    sample_lines = [
        ("dbagg-dbagg-1", "2026-11-25T15:11:19.011444761Z", "INFO:     dbagg stage=message_accepted"),
        ("dbagg-dbagg-1", "2026-11-25T15:11:19.091254105Z", "INFO:     dbagg stage=provider_usage request_id=r1 task=routing provider=jev model=jev-1.14.0 status=ok input_tokens=1141 output_tokens=153 cached_input_tokens=None total_tokens=1294 duration_ms=76.34"),
        ("dbagg-dbagg-1", "2026-11-25T15:11:19.091292905Z", "INFO:     dbagg stage=routing_selected provider=jev route=clientes.estado_cuenta confidence=0.64 shadow=False"),
        ("dbagg-dbagg-1", "2026-11-25T15:11:20.195112662Z", "INFO:     dbagg stage=provider_usage request_id=r1 task=routing provider=openai model=gpt-4.1-mini status=ok input_tokens=859 output_tokens=17 cached_input_tokens=0 total_tokens=876 duration_ms=1103.133"),
        ("dbagg-dbagg-1", "2026-11-25T15:11:29.324703758Z", "INFO:     dbagg stage=send_ok"),
        ("ventasgg-sales-bot", "2026-12-01T02:20:26.681705338Z", 'INFO:     127.0.0.1:32796 - "GET /health HTTP/1.1" 200 OK'),
        ("hcvrp-hcvrp-1", "2026-12-01T02:21:02.448384167Z", 'INFO:     172.19.0.1:52510 - "GET /rutas/api/plan?date=2026-12-01 HTTP/1.1" 200 OK'),
        ("hcvrp-hcvrp-1", "2026-12-01T02:21:03.000000000Z", 'INFO:     172.19.0.1:52510 - "POST /rutas/api/plan/recalcular?date=2026-12-01 HTTP/1.1" 202 Accepted'),
    ]

    for svc, ts, msg in sample_lines:
        store.ingest_event(parse_line(svc, msg, ts))

    pprint.pprint(store.snapshot(events_limit=10, alerts_limit=10), sort_dicts=False)
