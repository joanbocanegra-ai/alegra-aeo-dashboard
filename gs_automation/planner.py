"""Planificador: dedupe por periodo y reanudación sólo de pendientes."""

from __future__ import annotations

from typing import Iterable, List

from .checkpoint import CheckpointStore


def unit_key(unit: dict) -> str:
    """Clave estable de una réplica (periodo × prompt × país × motor × rep)."""
    return (f"{unit['period']}|{unit['prompt_id']}|{unit['country_iso']}|"
            f"{unit['model_source']}|r{int(unit['replicate_id']):02d}")


def plan_units(manifest) -> List[dict]:
    units = getattr(manifest, "units", None)
    if units is None and isinstance(manifest, dict):
        units = manifest.get("units", [])
    return list(units or [])


def pending_units(units: Iterable[dict], checkpoint: CheckpointStore,
                  period: str) -> List[dict]:
    """Unidades que aún no tienen un estado terminal (success / no_aio).

    Los 'error'/'retryable_exhausted' vuelven a la lista; los éxitos y los
    'no_aio' legítimos nunca se repiten.
    """
    done = checkpoint.terminal(period)
    return [u for u in units if unit_key(u) not in done]
