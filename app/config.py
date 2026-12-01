"""
Configuración del monitor: todas las variables de entorno generales en un solo lugar.

Las de precios (PRICES_JSON, VENTAS_MODEL) viven en app/pricing.py junto a su lógica.
"""

import os
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "static"

# Contenedores cuyos logs se leen y analizan
SERVICES = ["dbagg-dbagg-1", "ventasgg-sales-bot", "hcvrp-hcvrp-1"]

# Prefijo público bajo el que Cloudflare Tunnel publica la app (proadel.app/monitor)
BASE_PATH = os.getenv("BASE_PATH", "/monitor").rstrip("/")
HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "8004"))

# Historia persistente (SQLite) y resumen en vivo
MONITOR_DB = os.getenv("MONITOR_DB", str(ROOT / "data" / "monitor.db"))
LOG_TAIL = int(os.getenv("LOG_TAIL", "200"))
ANALYTICS_TTL = float(os.getenv("ANALYTICS_TTL", "15"))

# Zona horaria para días, mes en curso y hora del día
TZ_NAME = os.getenv("MONITOR_TZ", "America/Mexico_City")
TZ = ZoneInfo(TZ_NAME)

# Docker y medición de la VM
DOCKER_BIN = os.getenv("DOCKER_BIN", "docker")
HOST_PROC = os.getenv("HOST_PROC", "/proc")
HOST_DISK_PATH = os.getenv("HOST_DISK_PATH", "/data")
HOST_INTERVAL = float(os.getenv("HOST_INTERVAL", "10"))
DOCKER_STATS_INTERVAL = float(os.getenv("DOCKER_STATS_INTERVAL", "30"))
