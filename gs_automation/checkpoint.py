"""Checkpoint durable por periodo.

Diseño:
  * Append-only JSONL (una línea por resultado) → cada resultado queda en
    disco inmediatamente; una interrupción no pierde lo ya obtenido.
  * Índice JSON reescrito de forma ATÓMICA (temp + os.replace) para lecturas
    rápidas y consistentes.
  * Guarda de idempotencia: un 'success' NUNCA se degrada a 'error'
    ("no sobrescribir éxitos previos").
  * El flag de publicación vive en un documento separado, y sólo se escribe
    tras verificar la carga en la DB.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections import Counter
from datetime import datetime, timezone
from typing import Dict, Optional

# Estados terminales válidos (no se vuelven a ejecutar en una reanudación).
TERMINAL_OK = {"success", "no_aio"}
# Estados NO terminales (se reintentan en la reanudación).
NON_TERMINAL = {"error", "retryable_exhausted"}


class ManifestMismatch(RuntimeError):
    """El periodo se inició con OTRO manifiesto (hash de catálogo) — reanudación rechazada."""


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


class CheckpointStore:
    def __init__(self, directory: str):
        self.dir = directory
        os.makedirs(self.dir, exist_ok=True)

    # ── rutas ────────────────────────────────────────────────────────────
    def _jsonl(self, period: str) -> str:
        return os.path.join(self.dir, f"checkpoint-{period}.jsonl")

    def _index(self, period: str) -> str:
        return os.path.join(self.dir, f"checkpoint-{period}.index.json")

    def _pub(self, period: str) -> str:
        return os.path.join(self.dir, f"published-{period}.json")

    def _notified_path(self, period: str) -> str:
        return os.path.join(self.dir, f"notified-{period}.json")

    def _pub_country_path(self, period: str, country: str) -> str:
        return os.path.join(self.dir, f"published-{period}-{(country or '').upper()}.json")

    def _run_path(self, period: str) -> str:
        return os.path.join(self.dir, f"checkpoint-{period}.run.json")

    def _manifest_path(self, period: str) -> str:
        return os.path.join(self.dir, f"checkpoint-{period}.manifest.json")

    # ── lectura ──────────────────────────────────────────────────────────
    def load(self, period: str) -> Dict[str, dict]:
        idx = self._index(period)
        if os.path.isfile(idx):
            try:
                with open(idx, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return self._rebuild(period)

    def _rebuild(self, period: str) -> Dict[str, dict]:
        state: Dict[str, dict] = {}
        path = self._jsonl(period)
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    self._apply(state, rec)
        return state

    @staticmethod
    def _apply(state: Dict[str, dict], rec: dict) -> None:
        key = rec.get("unit_key")
        if not key:
            return
        prev = state.get(key)
        # Guarda: no degradar un éxito previo.
        if prev and prev.get("status") in TERMINAL_OK and rec.get("status") not in TERMINAL_OK:
            return
        state[key] = rec

    def get_state(self, period: str, unit_key: str) -> Optional[dict]:
        return self.load(period).get(unit_key)

    def successes(self, period: str) -> set:
        return {k for k, v in self.load(period).items() if v.get("status") == "success"}

    def terminal(self, period: str) -> set:
        return {k for k, v in self.load(period).items() if v.get("status") in TERMINAL_OK}

    def counts(self, period: str) -> Dict[str, int]:
        return dict(Counter(v.get("status") for v in self.load(period).values()))

    # ── escritura ────────────────────────────────────────────────────────
    def record(self, period: str, unit_key: str, status: str, payload: dict,
               *, country: str = None, run_ts: str = None,
               cycle: str = None) -> None:
        """Registra un resultado de forma durable e idempotente.

        `country`/`run_ts`/`cycle` aportan identidad de PAÍS y de CICLO real
        (instante de medición), para auditar recuperaciones y no confundir el
        periodo mensual con el instante muestreado.
        """
        state = self.load(period)
        rec = {
            "unit_key": unit_key,
            "period": period,
            "status": status,
            "payload": payload or {},
            "ts": datetime.now(timezone.utc).isoformat(),
            "country": country,
            "run_ts": run_ts,
            "cycle": cycle,
        }
        prev = state.get(unit_key)
        if prev and prev.get("status") in TERMINAL_OK and status not in TERMINAL_OK:
            # Éxito previo: no se degrada. Se registra el intento pero no pisa.
            rec["skipped_downgrade"] = True
            rec["status"] = prev.get("status")
            rec["payload"] = prev.get("payload", {})
        # 1) append durable al log
        with open(self._jsonl(period), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        # 2) índice atómico
        state[unit_key] = rec
        _atomic_write(self._index(period), json.dumps(state, ensure_ascii=False))

    # ── publicación ──────────────────────────────────────────────────────
    def is_published(self, period: str) -> bool:
        return os.path.isfile(self._pub(period))

    def get_publication(self, period: str) -> Optional[dict]:
        p = self._pub(period)
        if not os.path.isfile(p):
            return None
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)

    def mark_published(self, period: str, batch_id: str, verification: dict) -> None:
        doc = {
            "period": period,
            "batch_id": batch_id,
            "verification": verification,
            "published_at": datetime.now(timezone.utc).isoformat(),
        }
        _atomic_write(self._pub(period), json.dumps(doc, ensure_ascii=False, indent=2))

    # ── estado de NOTIFICACIÓN (separado del de datos publicados) ─────────
    def is_notified(self, period: str) -> bool:
        return os.path.isfile(self._notified_path(period))

    def get_notified(self, period: str) -> Optional[dict]:
        p = self._notified_path(period)
        if not os.path.isfile(p):
            return None
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)

    def mark_notified(self, period: str, batch_id: str, meta: dict = None) -> None:
        doc = {
            "period": period,
            "batch_id": batch_id,
            "meta": meta or {},
            "notified_at": datetime.now(timezone.utc).isoformat(),
        }
        _atomic_write(self._notified_path(period), json.dumps(doc, ensure_ascii=False, indent=2))

    # ── estado de PUBLICACIÓN por PAÍS (aislado del resto del periodo) ────
    def is_country_published(self, period: str, country: str) -> bool:
        return os.path.isfile(self._pub_country_path(period, country))

    def get_country_publication(self, period: str, country: str) -> Optional[dict]:
        p = self._pub_country_path(period, country)
        if not os.path.isfile(p):
            return None
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)

    def mark_country_published(self, period: str, country: str, batch_id: str,
                               verification: dict, run_ts: str = None) -> None:
        """Marca UN país como publicado con su batch y el instante real muestreado."""
        doc = {
            "period": period,
            "country": (country or "").upper(),
            "batch_id": batch_id,
            "verification": verification,
            "run_ts": run_ts,
            "published_at": datetime.now(timezone.utc).isoformat(),
        }
        _atomic_write(self._pub_country_path(period, country),
                      json.dumps(doc, ensure_ascii=False, indent=2))

    def published_countries(self, period: str) -> list:
        out = []
        prefix = f"published-{period}-"
        if os.path.isdir(self.dir):
            for name in os.listdir(self.dir):
                if name.startswith(prefix) and name.endswith(".json"):
                    country = name[len(prefix):-len(".json")]
                    if country:
                        out.append(country)
        return sorted(out)

    # ── identidad de corrida REAL (instante + ciclo), separada del periodo ─
    def get_run_identity(self, period: str) -> Optional[dict]:
        p = self._run_path(period)
        if not os.path.isfile(p):
            return None
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)

    def set_run_identity(self, period: str, run_ts: str, cycle: str) -> dict:
        """Fija (una sola vez) el instante real de la corrida mensual del periodo.

        El periodo `YYYY-MM` es la identidad MENSUAL; `run_ts`/`cycle` son el
        instante muestreado real. En una recuperación tardía NO se retro-fecha:
        si ya existe, se conserva.
        """
        existing = self.get_run_identity(period)
        if existing:
            return existing
        doc = {"period": period, "run_ts": run_ts, "cycle": cycle,
               "bound_at": datetime.now(timezone.utc).isoformat()}
        _atomic_write(self._run_path(period), json.dumps(doc, ensure_ascii=False, indent=2))
        return doc

    # ── vínculo al manifiesto EXACTO del periodo ──────────────────────────
    def get_manifest(self, period: str) -> Optional[dict]:
        p = self._manifest_path(period)
        if not os.path.isfile(p):
            return None
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)

    def bind_manifest(self, period: str, catalog_hash: str, meta: dict = None) -> dict:
        """Fija (una sola vez) el manifiesto de un periodo; idempotente por hash."""
        existing = self.get_manifest(period)
        if existing and existing.get("catalog_hash") == catalog_hash:
            return existing
        doc = {
            "period": period,
            "catalog_hash": catalog_hash,
            "meta": meta or {},
            "bound_at": datetime.now(timezone.utc).isoformat(),
        }
        _atomic_write(self._manifest_path(period), json.dumps(doc, ensure_ascii=False, indent=2))
        return doc

    def assert_manifest(self, period: str, catalog_hash: str, meta: dict = None) -> dict:
        """Verifica el manifiesto del periodo; lo fija si aún no existe.

        Rechaza la reanudación si el hash guardado difiere del actual — incluso
        si `config.catalog_hash` se actualizó a un catálogo nuevo.
        """
        existing = self.get_manifest(period)
        if existing is None:
            return self.bind_manifest(period, catalog_hash, meta)
        if existing.get("catalog_hash") != catalog_hash:
            raise ManifestMismatch(
                f"manifiesto del periodo {period} cambió: guardado="
                f"{existing.get('catalog_hash')} actual={catalog_hash} — reanudación "
                f"rechazada (no se mezclan catálogos en un mismo periodo)")
        return existing
