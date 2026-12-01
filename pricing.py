"""
Precios de modelos, clasificación de requests de dbagg por tier y zona horaria.

Los precios son USD por 1M de tokens y se pueden sobreescribir con la variable
de entorno PRICES_JSON, p. ej.:
  PRICES_JSON='{"gpt-4.1-mini": {"input": 0.4, "cached": 0.1, "output": 1.6}, "jev": {"input": 0, "cached": 0, "output": 0}}'
Las claves se buscan por modelo exacto, luego por proveedor.
"""

import json
import os
from typing import Any
from zoneinfo import ZoneInfo

# Precio público de OpenAI para gpt-4.1-mini. JEV corre como modelo propio: costo 0
# salvo que se configure otra cosa.
DEFAULT_PRICES: dict[str, dict[str, float]] = {
    "gpt-4.1-mini": {"input": 0.40, "cached": 0.10, "output": 1.60},
    # Transcripción de notas de voz (tokens de audio de entrada / texto de salida)
    "gpt-4o-mini-transcribe": {"input": 3.00, "cached": 3.00, "output": 5.00},
    "openai": {"input": 0.40, "cached": 0.10, "output": 1.60},
    "jev": {"input": 0.0, "cached": 0.0, "output": 0.0},
}

# ventasgg no registra el modelo que usa con la API Responses de OpenAI
VENTAS_MODEL = os.getenv("VENTAS_MODEL", "gpt-4.1-mini")

TZ_NAME = os.getenv("MONITOR_TZ", "America/Mexico_City")
TZ = ZoneInfo(TZ_NAME)


def _load_prices() -> dict[str, dict[str, float]]:
    prices = {k: dict(v) for k, v in DEFAULT_PRICES.items()}
    raw = os.getenv("PRICES_JSON")
    if raw:
        try:
            for key, val in json.loads(raw).items():
                prices[key.lower()] = {**prices.get(key.lower(), {}), **val}
        except (ValueError, AttributeError):
            pass
    return prices


PRICES = _load_prices()


def price_for(provider: str | None, model: str | None) -> dict[str, float]:
    for key in ((model or "").lower(), (provider or "").lower()):
        if key and key in PRICES:
            return PRICES[key]
    return {"input": 0.0, "cached": 0.0, "output": 0.0}


def call_cost(
    provider: str | None,
    model: str | None,
    input_tokens: int | None,
    cached_tokens: int | None,
    output_tokens: int | None,
) -> float:
    """Costo en USD de una llamada. Los tokens en caché se cobran a su tarifa reducida."""
    p = price_for(provider, model)
    inp = input_tokens or 0
    cached = min(cached_tokens or 0, inp)
    out = output_tokens or 0
    return ((inp - cached) * p["input"] + cached * p["cached"] + out * p["output"]) / 1_000_000


def cache_savings(provider: str | None, model: str | None, cached_tokens: int | None) -> float:
    p = price_for(provider, model)
    return (cached_tokens or 0) * (p["input"] - p["cached"]) / 1_000_000


# Tier de cada mensaje que procesa dbagg (message_accepted -> send_ok), en orden fijo:
#   atajo      -> respondido sin llamar a ningún modelo (0 tokens)
#   jev        -> solo JEV (modelo propio, sin costo OpenAI)
#   jev_openai -> JEV ruteó y OpenAI hizo extracción / interpretación
#   openai     -> OpenAI tuvo que rutear (fallback por baja confianza de JEV) o trabajó sin JEV
TIERS: list[tuple[str, str]] = [
    ("atajo", "Atajo (sin modelo)"),
    ("jev", "Solo JEV"),
    ("jev_openai", "JEV + OpenAI"),
    ("openai", "OpenAI (fallback)"),
]
TIER_LABELS = dict(TIERS)


def _family(provider: str | None) -> str:
    """'openai_compatible' (transcripción) cuenta como OpenAI para clasificar el camino."""
    p = (provider or "").lower()
    return "openai" if p.startswith("openai") else p


def tier_of(calls: list[dict[str, Any]]) -> str:
    providers = {_family(c.get("provider")) for c in calls}
    if not calls:
        return "atajo"
    if "openai" not in providers:
        return "jev"
    openai_routing = any(
        _family(c.get("provider")) == "openai" and c.get("task") == "routing" for c in calls
    )
    if openai_routing or "jev" not in providers:
        return "openai"
    return "jev_openai"
