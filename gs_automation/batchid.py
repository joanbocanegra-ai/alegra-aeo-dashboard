"""IDs de batch ESTRICTOS y asignación persistente por periodo+país.

Por qué existe este módulo
--------------------------
El id de batch es la clave de publicación en Supabase. `update_db.upsert_table`
hace delete-then-load por `batch_id` y `update_db.parse_batch_date` interpreta
los primeros 15 caracteres como `%Y%m%dT%H%M%S`. Un id sin día (p.ej.
`202611T120000Z`, que producía el antiguo `default_batch_id(period)`) NO falla:
`parse_batch_date` cae a la fecha de HOY. Publicar con ese id fecharía mal los
datos en silencio.

Reglas (fail-closed):
  * Válido == EXACTAMENTE ``YYYYMMDDTHHMMSSZ`` en UTC (misma forma que
    ``run_batch.py``).
  * El id se deriva de un INSTANTE real de medición, nunca del periodo
    ``YYYY-MM`` (que no tiene día). No se retro-fecha.
  * Los ids se asignan y PERSISTEN ANTES de gastar créditos: un país conserva
    su id entre reanudaciones y dos países nunca reciben el mismo id.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple

# Forma canónica producida por run_batch.py: 20260319T171934Z
BATCH_ID_RE = re.compile(r"^\d{8}T\d{6}Z$")
_FMT = "%Y%m%dT%H%M%SZ"


class BatchIdError(RuntimeError):
    """Batch id inválido/ambiguo o asignación imposible. Fail-closed."""


def is_valid_batch_id(value) -> bool:
    """True sólo si `value` es estrictamente ``YYYYMMDDTHHMMSSZ`` (UTC)."""
    return bool(isinstance(value, str) and BATCH_ID_RE.match(value))


def parse_batch_id(value: str) -> datetime:
    """Convierte un id canónico en datetime UTC; lanza si no es válido.

    A diferencia de `update_db.parse_batch_date` (que degrada silenciosamente),
    aquí un id inválido es un error explícito.
    """
    if not is_valid_batch_id(value):
        raise BatchIdError(
            f"batch_id inválido: {value!r} (se exige YYYYMMDDTHHMMSSZ; "
            "un id derivado del periodo YYYY-MM carece de día y no se acepta)")
    return datetime.strptime(value, _FMT).replace(tzinfo=timezone.utc)


def make_batch_id(run_ts) -> str:
    """Construye un id canónico desde un instante REAL de medición.

    Exige un ``datetime`` (no un periodo): así no se puede fabricar un id sin
    día a partir de ``YYYY-MM``. Un ``datetime`` con offset se normaliza a UTC.
    """
    if not isinstance(run_ts, datetime):
        raise BatchIdError(
            f"make_batch_id exige un datetime real de medición, recibió "
            f"{type(run_ts).__name__} ({run_ts!r}); el periodo YYYY-MM no basta")
    if run_ts.tzinfo is None:
        run_ts = run_ts.replace(tzinfo=timezone.utc)
    return run_ts.astimezone(timezone.utc).strftime(_FMT)


def _atomic_write(path: str, data: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".swp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


class BatchIdAllocator:
    """Almacén durable de ids asignados, indexado por ``periodo|país``.

    Persistir la asignación ANTES de llamar a la API garantiza que:
      * una reanudación reutiliza el MISMO id (no se fragmenta el batch);
      * dos países distintos nunca comparten id (sin sobrescritura);
      * el id existe para el guardia de colisión contra la DB.
    """

    def __init__(self, path: str):
        self.path = path

    # ── E/S ──────────────────────────────────────────────────────────────
    def _load(self) -> dict:
        if not os.path.isfile(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        _atomic_write(self.path, json.dumps(data, ensure_ascii=False, indent=2))

    @staticmethod
    def _key(period: str, country: str) -> str:
        return f"{period}|{country}"

    # ── asignación ───────────────────────────────────────────────────────
    def allocate(self, period: str, country: str,
                 run_ts: Optional[datetime] = None) -> str:
        """Devuelve el id del (periodo, país), creándolo y persistiéndolo.

        Idempotente: repetir la llamada devuelve el mismo id. Si el instante
        propuesto ya está usado por OTRA unidad, avanza segundo a segundo hasta
        obtener uno libre (sigue siendo válido y no retro-fecha el instante
        más que lo mínimo indispensable).
        """
        country = (country or "").strip().upper()
        if not country:
            raise BatchIdError("país vacío en allocate()")
        if not period:
            raise BatchIdError("periodo vacío en allocate()")

        data = self._load()
        key = self._key(period, country)
        if key in data:
            existing = data[key]
            if not is_valid_batch_id(existing):
                raise BatchIdError(
                    f"asignación previa inválida para {key}: {existing!r}")
            return existing

        ts = run_ts or datetime.now(timezone.utc)
        candidate = make_batch_id(ts)
        used = {v for v in data.values() if isinstance(v, str)}
        # Guardia de colisión: como máximo 24 h de avance, y sólo por segundos.
        guard = 0
        while candidate in used:
            guard += 1
            if guard > 86400:
                raise BatchIdError("no se pudo hallar un batch_id libre")
            candidate = make_batch_id(ts.astimezone(timezone.utc) + timedelta(seconds=guard))

        data[key] = candidate
        self._save(data)
        return candidate

    def get(self, period: str, country: str) -> Optional[str]:
        return self._load().get(self._key(period, (country or "").strip().upper()))

    def period_ids(self, period: str) -> Dict[str, str]:
        prefix = f"{period}|"
        return {k.split("|", 1)[1]: v for k, v in self._load().items()
                if k.startswith(prefix)}

    def owns(self, batch_id: str) -> bool:
        return batch_id in {v for v in self._load().values() if isinstance(v, str)}

    def owner_of(self, batch_id: str) -> Optional[Tuple[str, str]]:
        for k, v in self._load().items():
            if v == batch_id and "|" in k:
                period, country = k.split("|", 1)
                return (period, country)
        return None
