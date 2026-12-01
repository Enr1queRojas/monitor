# AI Ops Monitor

Dashboard en vivo de los contenedores `dbagg-dbagg-1`, `ventasgg-sales-bot` y `hcvrp-hcvrp-1`.
Lee sus logs con `docker logs -f`, los parsea a métricas (tokens, latencia, gaps, rutas) y los
transmite al navegador por SSE.

Se publica en **https://proadel.app/monitor**, protegido con Cloudflare Access.

## Arquitectura

```
navegador ──▶ Cloudflare Access ──▶ Cloudflare Tunnel (cloudflared en el host)
          ──▶ 127.0.0.1:8004 ──▶ contenedor dashboard-monitor ──▶ /var/run/docker.sock
```

| Archivo | Qué hace |
|---|---|
| `server.py` | FastAPI: sirve `index.html`, `/api/snapshot`, `/api/stream` (SSE) y `/health` |
| `local_log_reader.py` | Un hilo por contenedor con `docker logs -f`; reconecta sin duplicar eventos |
| `parsers.py` | Convierte cada línea de log en un evento con severidad y alerta |
| `state.py` | Acumula métricas por servicio y arma el snapshot |
| `docker_stats.py` | CPU/RAM con `docker stats` (aún no conectado al servidor) |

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
| `LOG_TAIL` | `200` | Líneas históricas que se leen al arrancar |
| `DOCKER_GID` | `1003` | GID del grupo dueño de `/var/run/docker.sock` (en `docker-compose.yml`) |
| `HOST` / `PORT` | `127.0.0.1` / `8004` | Solo para `python server.py` |

## Desarrollo local

No hace falta código especial: el CLI de Docker puede hablar con el servidor por SSH.

```bash
pip install -r requirements.txt
export DOCKER_HOST=ssh://usuario@servidor   # PowerShell: $env:DOCKER_HOST="ssh://usuario@servidor"
python server.py                            # http://127.0.0.1:8004/
```

## Seguridad

Montar `/var/run/docker.sock` da al contenedor control total de Docker en el host (equivale a
root). Por eso el puerto solo escucha en `127.0.0.1` y el acceso público pasa por Cloudflare Access.
