"""
Indicadores de la VM para la vista de detalle "vm" (mismo esquema que app/analytics).

Responde a la pregunta "¿caben más servicios?": cuánto se usa de CPU, RAM y disco, si hay
saturación real (PSI: tiempo que los procesos esperan por un recurso) y una estimación de
cuántos servicios como los actuales caben antes de llegar a los umbrales cómodos.
"""

import math
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from app.analytics.common import kpi, pctl
from app.collectors.host import HostSampler
from app.config import TZ, TZ_NAME
from app.storage import History

# Umbrales "cómodos": por encima, un pico (un build, un lote de mensajes) ya se siente
CPU_LIMIT = 70.0
MEM_LIMIT = 80.0
DISK_LIMIT = 85.0
# Desde aquí se avisa ("ajustada"); el disco crece despacio y suele tener espacio recuperable
CPU_WARN, MEM_WARN, DISK_WARN = 50.0, 65.0, 75.0
SELF = "dashboard-monitor"
DAYS = 14


def _dt(minute: str) -> datetime:
    return datetime.strptime(minute, "%Y-%m-%dT%H:%M").replace(tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%MZ")


def _status(pct: float, warn: float, crit: float) -> str:
    return "critical" if pct >= crit else "warning" if pct >= warn else "good"


def _pct(a: float, b: float) -> float:
    return round(a / b * 100, 1) if b else 0.0


def _gb(v: float) -> str:
    return f"{v / 1e9:.1f} GB"


def _buckets(rows: list[dict], start: datetime, step_min: int, n: int) -> list[list[dict]]:
    out: list[list[dict]] = [[] for _ in range(n)]
    for r in rows:
        i = int((_dt(r["minute"]) - start).total_seconds() // (step_min * 60))
        if 0 <= i < n:
            out[i].append(r)
    return out


def _mem_pct(r: dict) -> float:
    return _pct(r["mem_used"], r["mem_total"])


def _psi(r: dict) -> float:
    return max(r["psi_cpu"], r["psi_mem"], r["psi_io"])


def _series(buckets: list[list[dict]], fn) -> list[float | None]:
    return [round(fn(b), 1) if b else None for b in buckets]


def build_vm(history: History, sampler: HostSampler, now: datetime | None = None) -> dict[str, Any]:
    now = (now or datetime.now(UTC)).replace(second=0, microsecond=0)
    since_7d = now - timedelta(days=7)
    since_24 = now - timedelta(hours=24)
    rows = history.vm_minutes(_iso(now - timedelta(days=DAYS)))
    r7 = [r for r in rows if _dt(r["minute"]) >= since_7d]
    r24 = [r for r in r7 if _dt(r["minute"]) >= since_24]
    live = sampler.current() or {}
    df, df_ts = sampler.docker_df()
    ncpu = live.get("ncpu") or sampler.ncpu

    # --- números base (24 h; si aún no hay historia, lo que haya en vivo) ---
    cpu_now = live.get("cpu", 0.0)
    cpu_avg = sum(r["cpu_avg"] for r in r24) / len(r24) if r24 else cpu_now
    cpu_p95 = pctl([r["cpu_avg"] for r in r24], 0.95) if r24 else cpu_now
    cpu_peak = max([r["cpu_max"] for r in r24] + [cpu_now])
    mem_total = live.get("mem_total") or (r24[-1]["mem_total"] if r24 else 0)
    mem_now = live.get("mem_used", 0)
    mem_peak = max([r["mem_used"] for r in r24] + [mem_now])
    disk_total = live.get("disk_total") or (r24[-1]["disk_total"] if r24 else 0)
    disk_used = live.get("disk_used") or (r24[-1]["disk_used"] if r24 else 0)
    load15 = live.get("load15", 0.0)
    psi = {k: max([r[f"psi_{k}"] for r in r24] + [live.get(f"psi_{k}", 0.0)]) for k in ("cpu", "mem", "io")}
    swap_used = live.get("swap_used", 0)
    swap_total = live.get("swap_total", 0)

    cpu_use = round(cpu_p95, 1)
    mem_use = _pct(mem_peak, mem_total)
    disk_use = _pct(disk_used, disk_total)
    # Cada recurso se compara contra su propio umbral cómodo
    loads = {  # (uso, uso / umbral cómodo, ¿pasa el aviso?)
        "CPU": (cpu_use, cpu_use / CPU_LIMIT, cpu_use >= CPU_WARN),
        "RAM": (mem_use, mem_use / MEM_LIMIT, mem_use >= MEM_WARN),
        "Disco": (disk_use, disk_use / DISK_LIMIT, disk_use >= DISK_WARN),
    }
    limiting = max(loads, key=lambda k: loads[k][1])
    worst = loads[limiting][1]
    psi_max = max(psi.values())
    if worst >= 1 or psi_max >= 25:
        verdict, vstatus = "Saturada: no montar más servicios", "critical"
    elif any(v[2] for v in loads.values()) or psi_max >= 10:
        verdict, vstatus = "Ajustada: montar con cuidado", "warning"
    else:
        verdict, vstatus = "Holgada: caben más servicios", "good"

    # --- contenedores (24 h) ---
    live_c = live.get("containers") or {}
    crow: dict[str, dict[str, list[float]]] = defaultdict(lambda: {"cpu": [], "cpu_max": [], "mem": []})
    for name, _minute, c_avg, c_max, mem in history.container_minutes(_iso(since_24)):
        crow[name]["cpu"].append(c_avg)
        crow[name]["cpu_max"].append(c_max)
        crow[name]["mem"].append(mem)
    for name, v in live_c.items():
        if name not in crow:
            crow[name] = {"cpu": [v["cpu"]], "cpu_max": [v["cpu"]], "mem": [v["mem"]]}
    containers = []
    for name, v in crow.items():
        cur = live_c.get(name)
        containers.append(
            {
                "name": name,
                "cpu_avg": sum(v["cpu"]) / len(v["cpu"]),
                "cpu_p95": pctl(v["cpu"], 0.95),
                "cpu_max": max(v["cpu_max"]),
                "mem_now": cur["mem"] if cur else None,
                "mem_avg": sum(v["mem"]) / len(v["mem"]),
                "mem_max": max(v["mem"]),
            }
        )
    containers.sort(key=lambda c: -(c["mem_now"] if c["mem_now"] is not None else c["mem_avg"]))

    # --- ¿cuántos servicios más caben? (con el perfil promedio de las apps actuales) ---
    apps = [c for c in containers if c["name"] != SELF]
    room_txt, room_sub = "—", "Aún sin datos de contenedores."
    if apps and mem_total:
        avg_mem = sum(c["mem_max"] for c in apps) / len(apps)
        avg_cpu = sum(c["cpu_p95"] for c in apps) / len(apps)
        n_ram = (MEM_LIMIT / 100 * mem_total - mem_peak) / avg_mem if avg_mem else math.inf
        n_cpu = (CPU_LIMIT - cpu_p95) / avg_cpu if avg_cpu >= 0.05 else math.inf
        n = max(0, math.floor(min(n_ram, n_cpu)))
        bound = "RAM" if n_ram <= n_cpu else "CPU"
        room_txt = "30+" if n > 30 else str(n)
        room_sub = (
            f"Servicios como los actuales (pico {avg_mem / 1e6:.0f} MB de RAM, CPU p95 {avg_cpu:.1f} %)"
            f" antes del {MEM_LIMIT:.0f} % de RAM / {CPU_LIMIT:.0f} % de CPU · limita la {bound}."
            f" Disco: {_gb(max(0, DISK_LIMIT / 100 * disk_total - disk_used))} hasta el {DISK_LIMIT:.0f} %."
        )

    kpis = [
        kpi(f"Uso de la VM · recurso más cargado: {limiting}", loads[limiting][0], "pct", verdict, vstatus),
        kpi(
            "CPU (p95 24 h)",
            cpu_use,
            "pct",
            f"ahora {cpu_now:.1f} % · prom {cpu_avg:.1f} % · pico {cpu_peak:.0f} % · {ncpu} vCPU",
            _status(cpu_use, CPU_WARN, CPU_LIMIT),
        ),
        kpi(
            "RAM (pico 24 h)",
            mem_use,
            "pct",
            f"ahora {_gb(mem_now)} de {_gb(mem_total)} · sin contar caché",
            _status(mem_use, MEM_WARN, MEM_LIMIT),
        ),
        kpi(
            "Disco",
            disk_use,
            "pct",
            f"{_gb(disk_used)} de {_gb(disk_total)} · libres {_gb(disk_total - disk_used)}",
            _status(disk_use, DISK_WARN, DISK_LIMIT),
        ),
        kpi(
            "Carga 15 min por vCPU",
            round(load15 / ncpu, 2),
            "num2",
            f"load {load15:.2f} / {ncpu} vCPU · más de 1.0 = hay cola",
            _status(load15 / ncpu, 0.7, 1.0),
        ),
        kpi(
            "Saturación PSI (pico 24 h)",
            round(psi_max, 1),
            "pct",
            f"tiempo esperando · CPU {psi['cpu']:.1f} % · RAM {psi['mem']:.1f} % · disco {psi['io']:.1f} %",
            _status(psi_max, 10, 25),
        ),
        kpi(
            "Swap usada",
            swap_used,
            "bytes",
            f"de {_gb(swap_total)} · si crece, falta RAM",
            _status(_pct(swap_used, swap_total), 10, 40) if swap_total else None,
        ),
        kpi("Espacio para más servicios (estimado)", room_txt, "text", room_sub),
    ]

    # --- series de tiempo ---
    start24 = now - timedelta(hours=24)
    b24 = _buckets(r24, start24, 5, 288)
    x24 = [_iso(start24 + timedelta(minutes=5 * i)) for i in range(288)]
    start7 = (now - timedelta(days=7)).replace(minute=0)
    b7 = _buckets(r7, start7, 60, 7 * 24 + 1)
    x7 = [_iso(start7 + timedelta(hours=i)) for i in range(len(b7))]

    # --- días ---
    by_day: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_day[_dt(r["minute"]).astimezone(TZ).date().isoformat()].append(r)
    day_rows = [
        [
            day,
            round(sum(r["cpu_avg"] for r in rs) / len(rs), 1),
            round(pctl([r["cpu_avg"] for r in rs], 0.95), 1),
            round(max(r["cpu_max"] for r in rs), 1),
            round(max(_mem_pct(r) for r in rs), 1),
            round(max(r["load1"] for r in rs), 2),
            round(max(_psi(r) for r in rs), 1),
            _pct(rs[-1]["disk_used"], rs[-1]["disk_total"]),
        ]
        for day, rs in sorted(by_day.items(), reverse=True)
    ]

    total_mem_c = sum(c["mem_now"] or 0 for c in containers)
    df_names = {
        "Images": "Imágenes",
        "Build Cache": "Caché de builds",
        "Local Volumes": "Volúmenes",
        "Containers": "Contenedores",
    }
    sections = [
        {
            "type": "lines",
            "title": "CPU · últimas 24 h",
            "subtitle": f"Promedio y pico por bloque de 5 min, % de las {ncpu} vCPU",
            "x": x24,
            "x_fmt": "time",
            "fmt": "pct",
            "max": 100,
            "series": [
                {"label": "Promedio", "values": _series(b24, lambda b: sum(r["cpu_avg"] for r in b) / len(b))},
                {"label": "Pico", "values": _series(b24, lambda b: max(r["cpu_max"] for r in b))},
            ],
            "thresholds": [{"value": CPU_LIMIT, "label": f"umbral {CPU_LIMIT:.0f} %"}],
        },
        {
            "type": "lines",
            "title": "RAM · últimas 24 h",
            "subtitle": f"Memoria ocupada por procesos (sin caché), % de {_gb(mem_total)}",
            "x": x24,
            "x_fmt": "time",
            "fmt": "pct",
            "max": 100,
            "series": [{"label": "RAM usada", "values": _series(b24, lambda b: max(_mem_pct(r) for r in b))}],
            "thresholds": [{"value": MEM_LIMIT, "label": f"umbral {MEM_LIMIT:.0f} %"}],
        },
        {
            "type": "lines",
            "title": "Últimos 7 días",
            "subtitle": "Pico por hora: son los momentos que deciden si cabe otro servicio",
            "width": "full",
            "x": x7,
            "x_fmt": "datetime",
            "fmt": "pct",
            "max": 100,
            "series": [
                {"label": "CPU pico", "values": _series(b7, lambda b: max(r["cpu_max"] for r in b))},
                {"label": "RAM pico", "values": _series(b7, lambda b: max(_mem_pct(r) for r in b))},
                {"label": "Saturación PSI", "values": _series(b7, lambda b: max(_psi(r) for r in b))},
            ],
            "thresholds": [{"value": CPU_LIMIT, "label": f"{CPU_LIMIT:.0f} %"}],
        },
        {
            "type": "hbars",
            "title": "RAM por contenedor (ahora)",
            "subtitle": f"Entre todos: {_gb(total_mem_c)} de {_gb(mem_total)}",
            "fmt": "bytes",
            "items": [
                {
                    "label": c["name"],
                    "value": c["mem_now"] if c["mem_now"] is not None else c["mem_avg"],
                    "sub": f"pico 24 h {c['mem_max'] / 1e6:.0f} MB · CPU prom {c['cpu_avg']:.2f} % · pico {c['cpu_max']:.1f} %",
                }
                for c in containers
            ],
        },
        {
            "type": "hbars",
            "title": "Disco: lo que ocupa Docker",
            "subtitle": "Lo recuperable se libera con docker builder prune / docker image prune"
            + (f" · medido {df_ts[11:16]} UTC" if df_ts else ""),
            "fmt": "bytes",
            "items": [
                {
                    "label": df_names.get(d["type"], d["type"]),
                    "value": d["size"],
                    "sub": f"{d['count']} en total, {d['active']} en uso · recuperable {_gb(d['reclaimable'])}",
                }
                for d in sorted(df, key=lambda d: -d["size"])
            ],
        },
        {
            "type": "table",
            "title": "Contenedores · últimas 24 h",
            "subtitle": f"CPU como % de toda la VM (100 % = las {ncpu} vCPU llenas)",
            "width": "full",
            "columns": [
                {"label": "Contenedor", "fmt": "text"},
                {"label": "CPU prom", "fmt": "pct"},
                {"label": "CPU p95", "fmt": "pct"},
                {"label": "CPU pico", "fmt": "pct"},
                {"label": "RAM ahora", "fmt": "bytes"},
                {"label": "RAM pico", "fmt": "bytes"},
                {"label": "% de la RAM", "fmt": "pct"},
            ],
            "rows": [
                [
                    c["name"],
                    round(c["cpu_avg"], 2),
                    round(c["cpu_p95"], 2),
                    round(c["cpu_max"], 1),
                    c["mem_now"],
                    c["mem_max"],
                    _pct(c["mem_max"], mem_total),
                ]
                for c in containers
            ],
            "empty": "Esperando la primera lectura de docker stats.",
        },
        {
            "type": "table",
            "title": "Por día",
            "subtitle": f"Últimos {DAYS} días · hora local",
            "width": "full",
            "columns": [
                {"label": "Día", "fmt": "text"},
                {"label": "CPU prom", "fmt": "pct"},
                {"label": "CPU p95", "fmt": "pct"},
                {"label": "CPU pico", "fmt": "pct"},
                {"label": "RAM pico", "fmt": "pct"},
                {"label": "Carga pico", "fmt": "num2"},
                {"label": "PSI pico", "fmt": "pct"},
                {"label": "Disco", "fmt": "pct"},
            ],
            "rows": day_rows,
            "empty": "La historia empieza a guardarse con este despliegue.",
        },
    ]

    first = rows[0]["minute"] if rows else None
    return {
        "service": "vm",
        "title": "VM · Desempeño del servidor",
        "status": "running",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "tz": TZ_NAME,
        "coverage": {
            "first": first + "Z" if first else None,
            "label": f"{len(rows):,} minutos medidos".replace(",", " "),
        },
        "notes": [
            f"Umbrales cómodos: CPU {CPU_LIMIT:.0f} % (p95), RAM {MEM_LIMIT:.0f} % (pico), disco {DISK_LIMIT:.0f} %. "
            "Por encima, un pico de tráfico o un docker build empieza a frenar a los demás servicios.",
            "La CPU se mide como p95 de los promedios por minuto: ignora ráfagas de segundos, no un pico sostenido.",
            "RAM = total − MemAvailable. Linux usa la RAM libre como caché de disco; esa caché se libera sola y no cuenta.",
            "PSI (Pressure Stall Information) es el % del tiempo en que algún proceso tuvo que esperar CPU, RAM o disco: "
            "es la señal directa de saturación. Por debajo de 5 % no hay contención.",
            "La estimación de espacio supone servicios parecidos a los actuales; uno con modelo local, base de datos "
            "o mucho tráfico ocupa varias veces más.",
            "Un docker build en el servidor ocupa las vCPU por completo mientras dura: es normal ver picos en los despliegues.",
        ],
        "kpis": kpis,
        "sections": sections,
    }
