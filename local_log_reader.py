"""
Lectura en vivo de logs de contenedores con `docker logs -f`.

Corre en el mismo host que los contenedores (el CLI usa el socket de Docker).
Para desarrollo desde otra máquina basta con apuntar el CLI al servidor,
sin cambiar código: DOCKER_HOST=ssh://usuario@servidor
"""

import os
import re
import subprocess
import threading
import time
from typing import Callable, Iterator

from history import norm_ts

LineCallback = Callable[[str, str, str], None]

DOCKER_BIN = os.getenv("DOCKER_BIN", "docker")

# Con --timestamps cada línea del contenedor empieza con un RFC3339 de Docker.
# Lo que no lo tenga viene del propio CLI (p. ej. "Error response from daemon").
TS_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\S+)(?: (.*))?$")


def stream_container_logs(
    container_name: str,
    on_line: LineCallback,
    tail: int = 20,
    reconnect_delay: float = 3.0,
    since: str | None = None,
) -> None:
    """
    Sigue los logs de `container_name` y llama a
    `on_line(container_name, docker_ts, message)` por cada línea.
    Con `since` arranca después de ese timestamp (sin repetirlo); si no, con las últimas `tail`.
    Los problemas del stream se reportan como mensajes que empiezan con "[monitor]".
    """
    last_ts = norm_ts(since) if since else ""
    down_announced = False

    def announce_down(msg: str) -> None:
        # Un contenedor detenido hace que `docker logs -f` termine al instante;
        # se avisa una sola vez por caída para no inundar las alertas.
        nonlocal down_announced
        if not down_announced:
            on_line(container_name, "", f"[monitor] {msg}")
            down_announced = True

    while True:
        # Al reconectar se retoma desde la última línea vista para no
        # volver a contar eventos (tokens, gaps, rutas) ya procesados.
        window = ["--since", last_ts] if last_ts else ["--tail", str(tail)]
        cmd = [DOCKER_BIN, "logs", "--timestamps", "--follow", *window, container_name]

        proc: subprocess.Popen[str] | None = None
        try:
            # stderr va junto a stdout: `docker logs` reenvía el stderr del
            # contenedor por ahí, y ahí escribe uvicorn sus logs.
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                encoding="utf-8",
                errors="replace",
            )
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                if not line:
                    continue

                m = TS_LINE_RE.match(line)
                if not m:
                    announce_down(f"docker: {line[:200]}")
                    continue

                docker_ts, message = norm_ts(m.group(1)), m.group(2) or ""
                if last_ts and docker_ts <= last_ts:
                    continue  # --since es inclusivo: esta línea ya se procesó
                last_ts = docker_ts
                down_announced = False

                if message:
                    on_line(container_name, docker_ts, message)

            rc = proc.wait()
            announce_down(f"stream de logs cerrado (rc={rc}), reintentando...")
        except Exception as exc:
            announce_down(f"error leyendo logs: {exc}")
        finally:
            if proc and proc.poll() is None:
                proc.terminate()

        time.sleep(reconnect_delay)


def read_history(container_name: str, since: str | None = None) -> Iterator[tuple[str, str]]:
    """
    Lectura única (sin --follow) de los logs guardados por Docker: todos, o los
    posteriores a `since`. Devuelve (timestamp_normalizado, mensaje).
    """
    cmd = [DOCKER_BIN, "logs", "--timestamps"]
    if since:
        cmd += ["--since", since]
    cmd.append(container_name)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.stdout is not None
    try:
        for raw_line in proc.stdout:
            m = TS_LINE_RE.match(raw_line.rstrip("\r\n"))
            if m and m.group(2):
                yield norm_ts(m.group(1)), m.group(2)
    finally:
        proc.wait()


def start_log_readers(
    containers: list[str],
    on_line: LineCallback,
    tail: int = 20,
    since: dict[str, str | None] | None = None,
) -> list[threading.Thread]:
    """Lanza un hilo daemon por contenedor."""
    threads: list[threading.Thread] = []
    for name in containers:
        t = threading.Thread(
            target=stream_container_logs,
            kwargs={
                "container_name": name,
                "on_line": on_line,
                "tail": tail,
                "since": (since or {}).get(name),
            },
            daemon=True,
            name=f"logs-{name}",
        )
        t.start()
        threads.append(t)
    return threads


if __name__ == "__main__":
    from parsers import parse_line
    from state import DEFAULT_SERVICES

    def handle_log(container: str, ts: str, msg: str) -> None:
        if msg.startswith("[monitor]"):
            print(f"[--:--:--] [{container}] {msg}")
            return
        ev = parse_line(container, msg, ts)
        # Oculta heartbeats y assets estáticos para validar señales útiles en consola
        if not ev or ev["kind"] in ("heartbeat", "static"):
            return
        short_ts = ev["ts"][11:19] if len(ev["ts"]) >= 19 else "--:--:--"
        alert_txt = f" | ALERT: {ev['alert']}" if ev.get("alert") else ""
        print(f"[{short_ts}] [{ev['service']}] [{ev['severity'].upper()}] {ev['summary']}{alert_txt}")

    print("Leyendo logs en vivo... (Ctrl+C para salir)")
    start_log_readers(list(DEFAULT_SERVICES), handle_log, tail=25)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nDetenido por el usuario.")
