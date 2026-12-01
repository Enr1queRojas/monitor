import asyncio
import json
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse

from local_log_reader import start_log_readers
from parsers import now_iso, parse_line
from state import DEFAULT_SERVICES, MonitorState

INDEX_HTML = Path(__file__).parent / "index.html"
# Prefijo público bajo el que Cloudflare Tunnel publica la app (proadel.app/monitor).
# El túnel no recorta la ruta, así que se quita aquí; en local "/" sigue funcionando.
BASE_PATH = os.getenv("BASE_PATH", "/monitor").rstrip("/")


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
                scope = {**scope, "path": path[len(self.prefix):]}
        await self.app(scope, receive, send)


store = MonitorState(services=list(DEFAULT_SERVICES))

_loop: asyncio.AbstractEventLoop | None = None
_subscribers: set[asyncio.Queue[str]] = set()
_subscribers_lock = threading.Lock()


async def _broadcast_snapshot() -> None:
    payload = json.dumps({"type": "snapshot", "data": store.snapshot()}, default=str)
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
        if not ev:
            return
        store.ingest_event(ev)

    if _loop is not None and not _loop.is_closed():
        _loop.call_soon_threadsafe(asyncio.create_task, _broadcast_snapshot())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _loop
    _loop = asyncio.get_running_loop()
    start_log_readers(
        containers=list(DEFAULT_SERVICES),
        on_line=_on_log_line,
        tail=int(os.getenv("LOG_TAIL", "200")),
    )
    yield


app = FastAPI(title="Docker Services Monitor API", lifespan=lifespan)
app.add_middleware(StripPrefixMiddleware, prefix=BASE_PATH)



@app.get("/")
async def index() -> FileResponse:
    return FileResponse(INDEX_HTML)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/snapshot")
async def get_snapshot() -> JSONResponse:
    return JSONResponse(content=store.snapshot())


@app.get("/api/stream")
async def stream_events(request: Request) -> StreamingResponse:
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
    with _subscribers_lock:
        _subscribers.add(queue)

    async def event_generator():
        try:
            initial = json.dumps({"type": "snapshot", "data": store.snapshot()}, default=str)
            yield f"data: {initial}\n\n"

            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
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

    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8004")))
