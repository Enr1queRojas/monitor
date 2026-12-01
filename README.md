# AI Ops Monitor

Dashboard en vivo de los contenedores `dbagg-dbagg-1`, `ventasgg-sales-bot` y `hcvrp-hcvrp-1`.
Lee sus logs con `docker logs -f`, los parsea a métricas (tokens, latencia, gaps, rutas) y los
transmite al navegador por SSE. Cada app tiene además una vista de detalle a pantalla completa
(botón del servicio o clic en su tarjeta) con indicadores calculados sobre toda la historia:
costo total / 30 días / mes en curso, reparto por camino (atajo, solo JEV, JEV + OpenAI,
fallback OpenAI), disponibilidad, webhooks rechazados, uso del planeador, etc.

La vista **VM · servidor** (tira arriba de las tarjetas o `#vm`) mide la VM para decidir si caben
más servicios: CPU (p95 y picos), RAM sin caché, disco, carga por vCPU, saturación PSI (tiempo que
los procesos esperan CPU/RAM/disco), CPU y RAM por contenedor, lo que ocupa Docker en disco y una
estimación de cuántos servicios como los actuales caben antes de los umbrales cómodos
(CPU 70 %, RAM 80 %, disco 85 %).

Se publica en **https://proadel.app/monitor**, protegido con Cloudflare Access.

## Arquitectura

```
navegador ──▶ Cloudflare Access ──▶ Cloudflare Tunnel (cloudflared en el host)
          ──▶ 127.0.0.1:8004 ──▶ contenedor dashboard-monitor ──▶ /var/run/docker.sock
```

```
monitor/
├── app/
│   ├── main.py              FastAPI: index, /api/snapshot, /api/stream (SSE), /api/analytics/{vista}, /health
│   ├── config.py            Variables de entorno generales (servicios, rutas, intervalos, zona horaria)
│   ├── live_state.py        Resumen en vivo por servicio (últimas LOG_TAIL líneas + lo nuevo)
│   ├── storage.py           Historia persistente en SQLite: logs, health checks por minuto, métricas de la VM
│   ├── pricing.py           Precios por modelo, costo por llamada y caminos de dbagg
│   ├── collectors/
│   │   ├── docker_logs.py   Lee la historia de Docker y sigue `docker logs -f` sin duplicar
│   │   └── host.py          Muestrea la VM (/proc, disco, `docker stats`, `docker system df`)
│   ├── parsers/             Línea de log → evento con severidad y alerta
│   │   ├── __init__.py      `parse_line`: elige el parser según el contenedor
│   │   ├── common.py        Expresiones y conversiones compartidas
│   │   └── dbagg.py · ventas.py · hcvrp.py
│   └── analytics/           Indicadores de la vista de detalle (30 días, mes en curso, histórico)
│       ├── __init__.py      `AnalyticsCache` y registro de vistas
│       ├── common.py        Ventanas de tiempo, percentiles, KPIs
│       └── dbagg.py · ventas.py · hcvrp.py · vm.py
├── static/index.html        Front (sin build): tarjetas, vista de detalle y gráficas SVG
├── Dockerfile · docker-compose.yml
└── pyproject.toml           Metadatos y configuración de ruff
```

## Despliegue en el servidor

```bash
cd /home/enrique
git clone <url-del-repo> dashboard
cd dashboard
docker compose up -d --build
docker compose logs -f        # verificar que lee los 3 contenedores
curl -s http://127.0.0.1:8004/health
```

Actualizar:

```bash
cd /home/enrique/dashboard && git pull && docker compose up -d --build
```

En Cloudflare Zero Trust, la ruta del túnel del servidor es
`proadel.app` + path `monitor` → `http://127.0.0.1:8004`.

## Variables de entorno

| Variable | Default | Uso |
|---|---|---|
| `BASE_PATH` | `/monitor` | Prefijo público; el túnel no lo recorta, el servidor sí |
| `LOG_TAIL` | `200` | Líneas guardadas con que arranca el resumen en vivo |
| `MONITOR_DB` | `data/monitor.db` | SQLite con la historia (en el contenedor: volumen `monitor-data` en `/data`) |
| `MONITOR_TZ` | `America/Mexico_City` | Zona horaria para días, mes en curso y hora del día |
| `PRICES_JSON` | precios públicos | USD por 1M tokens por modelo/proveedor, p. ej. `{"jev": {"input": 0.05, "output": 0.1}}` |
| `VENTAS_MODEL` | `gpt-4.1-mini` | Modelo supuesto para el costo del agente de ventasgg (no lo registra) |
| `HOST_INTERVAL` | `10` | Segundos entre muestras de CPU/RAM/disco de la VM |
| `DOCKER_STATS_INTERVAL` | `30` | Segundos entre lecturas de `docker stats` por contenedor |
| `ANALYTICS_TTL` | `15` | Segundos que se cachea cada cálculo de indicadores |
| `DOCKER_GID` | `1003` | GID del grupo dueño de `/var/run/docker.sock` (en `docker-compose.yml`) |
| `HOST` / `PORT` | `127.0.0.1` / `8004` | Solo para `python -m app.main` |

## Desarrollo local

No hace falta código especial: el CLI de Docker puede hablar con el servidor por SSH.

```bash
pip install -r requirements.txt
export DOCKER_HOST=ssh://usuario@servidor   # PowerShell: $env:DOCKER_HOST="ssh://usuario@servidor"
python -m app.main                          # http://127.0.0.1:8004/
```

## Historia y costos

Docker borra los logs de un contenedor cuando se recrea, así que el monitor guarda su propia copia.
Al arrancar completa la historia con lo que Docker tenga desde el último registro (la primera vez,
todo) y luego sigue en vivo; releer no duplica nada. Para borrar la historia:
`docker compose down && docker volume rm dashboard_monitor-data`.

Los costos son **estimados** con precios públicos (gpt-4.1-mini $0.40 / $0.10 / $1.60 por 1M tokens
de entrada / caché / salida; gpt-4o-mini-transcribe $3 / $5). JEV cuesta $0 por ser modelo propio;
si tiene costo de infraestructura, ajústalo con `PRICES_JSON`.

## Seguridad

Montar `/var/run/docker.sock` da al contenedor control total de Docker en el host (equivale a
root). Por eso el puerto solo escucha en `127.0.0.1` y el acceso público pasa por Cloudflare Access.

## Medición de la VM

No requiere montajes extra: dentro del contenedor `/proc/stat`, `/proc/meminfo`, `/proc/loadavg` y
`/proc/pressure/*` son los del host, y el volumen `/data` vive en el disco raíz, así que `statvfs`
reporta ese disco. La historia (un registro por minuto, 30 días) va en las tablas `vm_minutes` y
`container_minutes` de la misma SQLite. En Windows/macOS no hay `/proc` y la vista VM queda vacía.
