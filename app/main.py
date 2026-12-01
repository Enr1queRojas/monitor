import asyncio
import json
import logging
import threading
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)

from app.analytics import AnalyticsCache
from app.analytics.vm import build_vm
from app.collectors.docker_logs import read_history, start_log_readers
from app.collectors.host import HostSampler
from app.config import (
    ANALYTICS_TTL,
    BASE_PATH,
    DOCKER_STATS_INTERVAL,
    HOST,
    HOST_INTERVAL,
    MONITOR_DB,
    PORT,
    SERVICES,
    STATIC_DIR,
)
from app.live_state import MonitorState
from app.parsers import now_iso, parse_line
from app.storage import History

log = logging.getLogger("monitor")

INDEX_HTML = STATIC_DIR / "index.html"
# Prefijo público bajo el que Cloudflare Tunnel publica la app (proadel.app/monitor).
# El túnel no recorta la ruta, así que se quita aquí; en local "/" sigue funcionando.


class StripPrefixMiddleware:
    def __init__(self, app: Any, prefix: str) -> None:
        self.app = app
        self.prefix = prefix

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if self.prefix and scope["type"] == "http":
            path = scope["path"]
            if path == self.prefix:
                # Con "/" final las rutas relativas del front (api/...) resuelven bajo el prefijo
                await RedirectResponse(self.prefix + "/", status_code=307)(scope, receive, send)
                return
            if path.startswith(self.prefix + "/"):
                scope = {**scope, "path": path[len(self.prefix) :]}
        await self.app(scope, receive, send)


store = MonitorState(services=list(SERVICES))
# Historia propia: Docker borra los logs al recrear un contenedor
history = History(MONITOR_DB)
# Desempeño de la VM: /proc del host + docker stats; cada muestra refresca el SSE
host = HostSampler(
    history,
    interval=HOST_INTERVAL,
    docker_interval=DOCKER_STATS_INTERVAL,
    on_sample=lambda: _schedule_broadcast(),
)
analytics = AnalyticsCache(
    history,
    ttl=ANALYTICS_TTL,
    extra={"vm": lambda h: build_vm(h, host)},
)


def _snapshot() -> dict[str, Any]:
    snap = store.snapshot()
    snap["vm"] = host.current()
    return snap


_loop: asyncio.AbstractEventLoop | None = None
_subscribers: set[asyncio.Queue[str]] = set()
_subscribers_lock = threading.Lock()
_broadcast_lock = threading.Lock()
_broadcast_scheduled = False
_ready = threading.Event()


async def _broadcast_snapshot() -> None:
    payload = json.dumps({"type": "snapshot", "data": _snapshot()}, default=str)
    with _subscribers_lock:
        targets = list(_subscribers)

    stale: list[asyncio.Queue[str]] = []
    for queue in targets:
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            stale.append(queue)

    if stale:
        with _subscribers_lock:
            for q in stale:
                _subscribers.discard(q)


def _schedule_broadcast() -> None:
    """Agrupa los envíos SSE: como mucho uno cada 0.5 s aunque lleguen miles de líneas."""
    global _broadcast_scheduled
    if _loop is None or _loop.is_closed():
        return
    with _broadcast_lock:
        if _broadcast_scheduled:
            return
        _broadcast_scheduled = True
    _loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_delayed_broadcast()))


async def _delayed_broadcast() -> None:
    global _broadcast_scheduled
    await asyncio.sleep(0.5)
    with _broadcast_lock:
        _broadcast_scheduled = False
    await _broadcast_snapshot()


def _persist(container: str, docker_ts: str, message: str, ev: dict[str, Any] | None) -> None:
    if ev and ev.get("kind") == "heartbeat":
        history.add_heartbeat(container, docker_ts)
    else:
        history.add_line(container, docker_ts, message)


def _on_log_line(container: str, docker_ts: str, message: str) -> None:
    if message.startswith("[monitor]"):
        store.set_service_status(container, "reconnecting")
        store.ingest_event(
            {
                "ts": docker_ts or now_iso(),
                "service": container,
                "kind": "monitor",
                "severity": "warn",
                "summary": message,
                "alert": message,
                "meta": {},
            }
        )
    else:
        store.set_service_status(container, "running")
        ev = parse_line(container, message, docker_ts)
        _persist(container, docker_ts, message, ev)
        if not ev:
            return
        store.ingest_event(ev)

    _schedule_broadcast()


def _bootstrap() -> None:
    """
    1. Completa la historia con lo que Docker tenga desde el último registro guardado
       (la primera vez, toda la historia del contenedor).
    2. Carga el resumen en vivo con toda la historia guardada.
    3. Sigue los logs desde ese punto.
    """
    since: dict[str, str | None] = {}
    for svc in SERVICES:
        t0, n = time.monotonic(), 0
        try:
            for ts, msg in read_history(svc, history.last_ts(svc)):
                _persist(svc, ts, msg, parse_line(svc, msg, ts))
                n += 1
        except Exception:
            log.exception("no se pudo leer la historia de %s", svc)
        history.flush()
        log.warning("historia %s: %d líneas leídas de Docker en %.1fs", svc, n, time.monotonic() - t0)

        # Resumen en vivo = todo el histórico guardado, no una ventana de las últimas N líneas
        t0, n = time.monotonic(), 0
        for ts, line in history.lines(svc):
            store.ingest_event(parse_line(svc, line, ts))
            n += 1
        log.warning("resumen %s: %d líneas históricas en %.1fs", svc, n, time.monotonic() - t0)
        hb_last, hb_count = history.heartbeat_summary(svc)
        store.prime_heartbeat(svc, hb_last, hb_count)
        since[svc] = history.last_ts(svc)

    start_log_readers(containers=list(SERVICES), on_line=_on_log_line, tail=0, since=since)
    _ready.set()
    _schedule_broadcast()


def _flusher() -> None:
    while True:
        time.sleep(5)
        history.flush()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _loop
    _loop = asyncio.get_running_loop()
    threading.Thread(target=_bootstrap, daemon=True, name="bootstrap").start()
    threading.Thread(target=_flusher, daemon=True, name="history-flush").start()
    host.start()
    yield
    history.flush()


app = FastAPI(title="Docker Services Monitor API", lifespan=lifespan)
app.add_middleware(StripPrefixMiddleware, prefix=BASE_PATH)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(INDEX_HTML)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "ready": _ready.is_set()}


@app.get("/api/analytics/{service}")
def get_analytics(service: str) -> JSONResponse:
    # Función síncrona: FastAPI la corre en el threadpool y no bloquea el SSE
    data = analytics.get(service)
    if data is None:
        return JSONResponse({"error": f"servicio desconocido: {service}"}, status_code=404)
    return JSONResponse(content=data, headers={"Cache-Control": "no-store"})


@app.get("/api/snapshot")
async def get_snapshot() -> JSONResponse:
    return JSONResponse(content=_snapshot(), headers={"Cache-Control": "no-store"})


@app.get("/api/stream")
async def stream_events(request: Request) -> StreamingResponse:
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
    with _subscribers_lock:
        _subscribers.add(queue)

    async def event_generator():
        try:
            initial = json.dumps({"type": "snapshot", "data": _snapshot()}, default=str)
            yield f"data: {initial}\n\n"

            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {msg}\n\n"
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with _subscribers_lock:
                _subscribers.discard(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=HOST, port=PORT)
