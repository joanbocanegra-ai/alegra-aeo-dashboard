"""Catálogo congelado por periodo + manifest esperado por país/motor.

El catálogo se congela (hash sha256 del contenido canónico) para que una
corrida publicada sea reproducible: si el snapshot cambia, el hash cambia y la
reanudación falla en lugar de mezclar periodos distintos.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Tuple

CATALOG_COLS = [
    "prompt_id", "country_iso", "priority", "is_active", "prompt_text",
    "location_code", "language_code", "device", "n_replicates",
    "run_chatgpt", "run_ai_overview", "product_category", "funnel_stage",
    "source_producto_raw",
]

_TRUE = {"TRUE", "1", "YES", "SI", "SÍ"}


def _truthy(v) -> bool:
    return str(v).strip().upper() in _TRUE


def canonical_rows(rows: Iterable[dict]) -> List[dict]:
    """Orden canónico y claves fijas para un hash determinista."""
    out = []
    for r in rows:
        out.append({k: str(r.get(k, "") or "") for k in CATALOG_COLS})
    out.sort(key=lambda r: (r["prompt_id"], r["country_iso"]))
    return out


def catalog_hash(rows: Iterable[dict]) -> str:
    canon = canonical_rows(rows)
    payload = json.dumps(canon, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def freeze_catalog(rows: Iterable[dict], path: str) -> str:
    """Escribe el snapshot canónico (CSV) y devuelve su hash."""
    canon = canonical_rows(rows)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CATALOG_COLS)
        w.writeheader()
        w.writerows(canon)
    h = catalog_hash(canon)
    with open(path + ".sha256", "w", encoding="utf-8") as f:
        f.write(h + "\n")
    return h


def load_frozen(path: str) -> Tuple[List[dict], str]:
    with open(path, "r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    return rows, catalog_hash(rows)


def verify_catalog(path: str, expected_hash: str) -> bool:
    _, h = load_frozen(path)
    return h == expected_hash


@dataclass
class Manifest:
    period: str
    catalog_hash: str
    countries: Tuple[str, ...]
    engines: Tuple[str, ...]
    units: List[dict] = field(default_factory=list)
    counts: Dict[Tuple[str, str], int] = field(default_factory=dict)

    def expected_rows(self) -> int:
        return len(self.units)


def build_manifest(rows: Iterable[dict], countries: Iterable[str], priority: str,
                   engines: Iterable[str], period: str) -> Manifest:
    """Construye el manifest esperado (réplica × motor × país).

    Filtra: activos, prioridad y países en alcance. Exige que TODOS los países
    requeridos tengan al menos un prompt: sin fallbacks silenciosos.
    """
    countries = tuple(countries)
    engines = tuple(engines)
    rows = list(rows)

    present = {str(r.get("country_iso", "")).strip().upper() for r in rows}
    missing = [c for c in countries if c not in present]
    if missing:
        raise ValueError(f"el catálogo no contiene filas para: {missing} (sin fallbacks)")

    units: List[dict] = []
    counts: Dict[Tuple[str, str], int] = {}

    for r in rows:
        iso = str(r.get("country_iso", "")).strip().upper()
        if iso not in countries:
            continue
        if str(r.get("priority", "")).strip().upper() != priority:
            continue
        if not _truthy(r.get("is_active", "")):
            continue

        n_rep = int(r.get("n_replicates") or 3)
        flags = {
            "chatgpt_search": _truthy(r.get("run_chatgpt", "")),
            "google_aio": _truthy(r.get("run_ai_overview", "")),
        }
        for eng in engines:
            if not flags.get(eng, False):
                continue
            counts[(iso, eng)] = counts.get((iso, eng), 0) + n_rep
            for rep in range(1, n_rep + 1):
                units.append({
                    "period": period,
                    "prompt_id": r.get("prompt_id", ""),
                    "country_iso": iso,
                    "model_source": eng,
                    "replicate_id": rep,
                    "location_code": r.get("location_code", ""),
                    "language_code": r.get("language_code", "es"),
                    "device": r.get("device", "desktop"),
                    "prompt_text": r.get("prompt_text", ""),
                    "product_category": r.get("product_category", ""),
                    "funnel_stage": r.get("funnel_stage", ""),
                    "source_producto_raw": r.get("source_producto_raw", ""),
                })

    units.sort(key=lambda u: (u["country_iso"], u["prompt_id"],
                             u["model_source"], u["replicate_id"]))
    return Manifest(period=period, catalog_hash=catalog_hash(rows),
                    countries=countries, engines=engines,
                    units=units, counts=counts)


def assert_unique_units(units) -> None:
    """Rechaza unidades duplicadas (misma clave de réplica). Sin fallbacks."""
    from .planner import unit_key
    seen, dupes = set(), set()
    for u in units:
        k = unit_key(u)
        if k in seen:
            dupes.add(k)
        seen.add(k)
    if dupes:
        raise ValueError(
            f"manifiesto con unidades duplicadas: {sorted(dupes)[:5]} — se rechaza "
            "(repetiría consultas pagadas)")


def split_manifest(manifest, order) -> dict:
    """Corta el manifiesto del periodo en sub-manifiestos POR PAÍS.

    Reglas fail-closed:
      * Debe existir al menos una unidad P1 para CADA país del orden; un país
        ausente BLOQUEA (no se salta ni se degrada la prioridad).
      * Las unidades deben ser únicas (sin duplicados que repetirían consultas).
      * Ninguna unidad puede estar fuera del orden declarado.

    Devuelve `{pais: [unidades]}` en el orden exacto de `order`.
    """
    order = tuple(order)
    units = list(getattr(manifest, "units", None) or [])
    assert_unique_units(units)

    stray = sorted({u["country_iso"] for u in units} - set(order))
    if stray:
        raise ValueError(
            f"el manifiesto contiene países fuera del orden de ejecución: {stray}")

    parts = {}
    for iso in order:
        part = [u for u in units if u["country_iso"] == iso]
        if not part:
            raise ValueError(
                f"el país {iso} no tiene unidades P1 en el manifiesto — se BLOQUEA "
                "la corrida secuencial (sin saltos de prioridad)")
        parts[iso] = part
    return parts

