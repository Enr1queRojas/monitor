import threading
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any

DEFAULT_SERVICES = ["dbagg-dbagg-1", "ventasgg-sales-bot", "hcvrp-hcvrp-1"]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MonitorState:
    def __init__(
        self,
        services: list[str] | None = None,
        max_events: int = 250,
        max_alerts: int = 80,
        max_latency_samples: int = 100,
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
            "last_heartbeat": None,
            "counters": defaultdict(int),  
            "resources": {
                "cpu_pct": 0.0,
                "mem_pct": 0.0,
                "mem_used": "—",
                "mem_limit": "—",
            },
            "dbagg": {
                "total_tokens": 0,
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "latency_samples": [],
                "gaps": defaultdict(int),
                "routes": defaultdict(int),
            },
            "hcvrp": {
                "route_counts": defaultdict(int),
                "route_tokens": defaultdict(int),
                "total_tokens": 0,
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

            st["last_seen"] = ev.get("ts") or _now_iso()
            st["counters"][kind] += 1
            st["counters"][severity] += 1

            if kind == "heartbeat":
                st["last_heartbeat"] = st["last_seen"]
                return

            if kind == "static":
                return

            if svc == "dbagg-dbagg-1":
                self._apply_dbagg(st, meta)
            elif svc == "hcvrp-hcvrp-1":
                self._apply_hcvrp(st, meta)

            self.events.append(ev)
            if ev.get("alert"):
                self.alerts.append(ev)

    def _apply_dbagg(self, st: dict[str, Any], meta: dict[str, Any]) -> None:
        metrics = st["dbagg"]
        stage = meta.get("stage")
        if stage:
            st["counters"][f"stage:{stage}"] += 1

        if meta.get("total_tokens"):
            metrics["total_tokens"] += meta["total_tokens"]
        if meta.get("input_tokens"):
            metrics["input_tokens"] += meta["input_tokens"]
        if meta.get("cached_input_tokens"):
            metrics["cached_input_tokens"] += meta["cached_input_tokens"]

        duration = meta.get("duration_ms")
        if duration is not None:
            samples: list[float] = metrics["latency_samples"]
            samples.append(float(duration))
            if len(samples) > self._max_latency_samples:
                samples.pop(0)

        if stage == "gap_logged" and meta.get("category"):
            metrics["gaps"][meta["category"]] += 1
        if stage == "routing_selected" and meta.get("route"):
            metrics["routes"][meta["route"]] += 1

    def _apply_hcvrp(self, st: dict[str, Any], meta: dict[str, Any]) -> None:
        metrics = st["hcvrp"]
        tier = meta.get("route_tier")
        tokens = meta.get("total_tokens")

        if tier and tier != "other":
            metrics["route_counts"][tier] += 1
            if tokens is not None:
                metrics["route_tokens"][tier] += int(tokens)

        if tokens is not None:
            metrics["total_tokens"] += int(tokens)

    def snapshot(self, events_limit: int = 80, alerts_limit: int = 30) -> dict[str, Any]:
        with self._lock:
            services_out: dict[str, Any] = {}
            for name, st in self.by_service.items():
                db = st["dbagg"]
                lat = db["latency_samples"]
                avg_lat = round(sum(lat) / len(lat), 1) if lat else 0.0
                max_lat = round(max(lat), 1) if lat else 0.0
                inp = db["input_tokens"]
                cached = db["cached_input_tokens"]
                cache_pct = round((cached / inp) * 100, 1) if inp > 0 else 0.0

                hc = st["hcvrp"]
                route_counts = dict(hc["route_counts"])
                total_routes = sum(route_counts.values())
                route_pct = {
                    k: round((v / total_routes) * 100, 1) if total_routes > 0 else 0.0
                    for k, v in route_counts.items()
                }

                services_out[name] = {
                    "name": name,
                    "status": st["status"],
                    "last_seen": st["last_seen"],
                    "last_heartbeat": st["last_heartbeat"],
                    "resources": dict(st["resources"]),
                    "counters": dict(st["counters"]),
                    "dbagg": {
                        "total_tokens": db["total_tokens"],
                        "cache_pct": cache_pct,
                        "avg_duration_ms": avg_lat,
                        "max_duration_ms": max_lat,
                        "gaps": dict(db["gaps"]),
                        "routes": dict(db["routes"]),
                    },
                    "hcvrp": {
                        "total_tokens": hc["total_tokens"],
                        "route_counts": route_counts,
                        "route_pct": route_pct,
                        "route_tokens": dict(hc["route_tokens"]),
                    },
                }

            return {
                "ts": _now_iso(),
                "services": services_out,
                "events": list(self.events)[-events_limit:],
                "alerts": list(self.alerts)[-alerts_limit:],
            }


if __name__ == "__main__":
    import pprint
    from parsers import parse_line

    store = MonitorState()
    sample_lines = [
        ("dbagg-dbagg-1", "INFO:     dbagg stage=provider_usage request_id=1 task=routing provider=jev model=jev-1.14.0 status=ok input_tokens=1000 output_tokens=100 cached_input_tokens=500 total_tokens=1100 duration_ms=120.5"),
        ("dbagg-dbagg-1", "INFO:     dbagg stage=gap_logged category=exploratoria"),
        ("ventasgg-sales-bot", 'INFO:     127.0.0.1:32796 - "GET /health HTTP/1.1" 200 OK'),
        ("hcvrp-hcvrp-1", "INFO:     hcvrp route=atajo_deterministico total_tokens=0"),
        ("hcvrp-hcvrp-1", "INFO:     hcvrp route=jev+openai total_tokens=1420"),
        ("hcvrp-hcvrp-1", "INFO:     hcvrp route=solo_openai total_tokens=6800"),
    ]

    for svc, msg in sample_lines:
        store.ingest_event(parse_line(svc, msg, "2026-11-19T22:45:00Z"))

    pprint.pprint(store.snapshot(events_limit=10, alerts_limit=10), sort_dicts=False)