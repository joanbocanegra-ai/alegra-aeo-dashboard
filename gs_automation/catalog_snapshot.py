#!/usr/bin/env python3
"""Congelación AUTOMÁTICA y mensual del catálogo Golden Stack desde Google Sheets.

Objetivo: que una corrida mensual desatendida no dependa de que alguien descargue
el Sheet a mano. Por cada NUEVO período `YYYY-MM` (resuelto en hora de Colombia,
UTC-05, y FIJADO al inicio) se hace **un único GET gratuito** del CSV público de
Google, se valida TODO el alcance y se escribe un snapshot LOCAL INMUTABLE.

Principios (fail-closed, sin gasto, sin escrituras externas):
  * Un snapshot por período bajo la raíz configurable; NUNCA se sobrescribe.
  * Si ya existe el snapshot del MISMO período → se REUTILIZA sin red, aunque
    editen el Sheet o no haya red. La reutilización es SÓLO LECTURA.
  * Período NUEVO → sí se lee el Sheet nuevo (GET gratuito).
  * Atomicidad en Windows: se escribe en un directorio de staging y se renombra
    (os.rename) al directorio final SÓLO al completar. Un fallo de captura no
    deja snapshot activo ni parcial.
  * Sin fallback silencioso al mes anterior. Un snapshot corrupto/incompleto se
    RECHAZA sin refetch silencioso.
  * Si hay checkpoints/ledger/resultados del período pero FALTA el snapshot
    original, NO se captura uno nuevo: se BLOQUEA (original faltante).
  * Un solo proceso puede crear el snapshot (lock por período): dos procesos no
    hacen doble fetch ni dejan snapshots distintos.

El transporte usa la stdlib (urllib) sobre el endpoint CSV público (gviz). No es
una API paga. `source_url` es público; nunca se piden ni imprimen contraseñas.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from .catalog import CATALOG_COLS, catalog_hash, freeze_catalog, load_frozen
from .lock import LockBusy, SingleInstanceLock

# ── Fuente canónica EXACTA (misma URL que run_batch.py; no se inventa gid) ────
SHEET_ID = "1nkxU-gHNJbY7SKbBrv4huxePlAT4CZ5KJX4Z3F7pUSE"
SHEET_CSV_URL = (
    f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq?tqx=out:csv"
)

# Colombia no aplica horario de verano: offset fijo UTC-05.
COLOMBIA_OFFSET_HOURS = -5

REQUIRED_HEADERS = (
    "prompt_id", "country_iso", "priority", "is_active", "prompt_text",
    "location_code", "language_code", "device", "n_replicates",
    "run_chatgpt", "run_ai_overview",
)

# Location code EXACTO por país (de la metodología del proyecto).
LOCATION_BY_COUNTRY = {"CO": "2170", "MX": "2484", "DO": "2214", "CR": "2188"}

_BOOL_TRUE = {"TRUE", "1", "YES", "SI", "SÍ"}
_BOOL_FALSE = {"FALSE", "0", "NO"}

_CATALOG_FILENAME = "catalog.csv"
_META_FILENAME = "catalog.meta.json"


# ── Errores explícitos (fail-closed) ─────────────────────────────────────────
class CatalogSnapshotError(RuntimeError):
    """Base de errores de snapshot de catálogo."""


class CatalogFetchError(CatalogSnapshotError):
    """Fallo al obtener el CSV del Sheet (red, HTTP o contenido no-CSV)."""


class CatalogValidationError(CatalogSnapshotError):
    """El CSV no cumple el alcance/estructura exigidos (sin fallbacks)."""


class SnapshotCorruptError(CatalogSnapshotError):
    """El snapshot del período existe pero su integridad no se sostiene."""


class SnapshotSourceChanged(CatalogSnapshotError):
    """La fuente configurada difiere de la registrada en el snapshot — se bloquea."""


class MissingOriginalSnapshot(CatalogSnapshotError):
    """Hay estado del período pero falta el snapshot original — no se captura otro."""


class SnapshotExistsError(CatalogSnapshotError):
    """Ya existe un snapshot final para el período (no se sobrescribe)."""


# ── Resolución de período (hora Colombia fija) ───────────────────────────────
def current_period(now: Optional[datetime] = None, *, offset_hours: int = COLOMBIA_OFFSET_HOURS) -> str:
    """`YYYY-MM` en hora local (Colombia UTC-05 por defecto), fijado al inicio."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local = now.astimezone(timezone(timedelta(hours=offset_hours)))
    return local.strftime("%Y-%m")


# ── Transporte (stdlib urllib; CSV GET público, no API paga) ─────────────────
def urllib_fetch_csv(url: str, *, timeout: float = 60.0) -> Tuple[int, str]:
    """GET del CSV público. Devuelve (status, texto). Sólo stdlib."""
    req = urllib.request.Request(url, headers={"User-Agent": "gs-automation/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200) or 200
            raw = resp.read()
    except urllib.error.HTTPError as e:          # pragma: no cover - red real
        return int(e.code), ""
    except urllib.error.URLError as e:           # pragma: no cover - red real
        raise CatalogFetchError(f"no se pudo conectar con el Sheet: {e.reason}") from e
    text = raw.decode("utf-8-sig", errors="replace")
    return status, text


def _looks_like_non_csv(text: str) -> Optional[str]:
    """Detecta HTML/XML/JSON de login/consentimiento en lugar del CSV."""
    head = (text or "").lstrip()[:400].lower()
    if not head:
        return "respuesta vacía"
    if head.startswith("<!doctype") or head.startswith("<html") or head.startswith("<?xml") or head.startswith("<"):
        return "HTML/XML (probable página de login/consentimiento) en vez de CSV"
    if head.startswith("{") or head.startswith("["):
        return "JSON (probable error/login) en vez de CSV"
    if "<html" in head or "<form" in head or "signin" in head:
        return "HTML de login en vez de CSV"
    return None


def parse_csv_rows(text: str) -> List[dict]:
    """Parsea el CSV a filas (claves normalizadas). Rechaza contenido no-CSV."""
    bad = _looks_like_non_csv(text)
    if bad:
        raise CatalogFetchError(f"el Sheet no devolvió CSV: {bad}")
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise CatalogFetchError("el CSV no tiene encabezados")
    rows = []
    for r in reader:
        rows.append({(k or "").strip(): ("" if v is None else v) for k, v in r.items()})
    if not rows:
        raise CatalogValidationError("el CSV del Sheet está vacío (sin filas)")
    return rows


# ── Validación del alcance completo (sin fallbacks) ──────────────────────────
@dataclass
class ValidationReport:
    rows_total: int
    in_scope_rows: int
    units_by_country_engine: Dict[str, Dict[str, int]] = field(default_factory=dict)
    units_total: int = 0
    countries_present: Tuple[str, ...] = ()
    priority: str = ""

    def as_counts(self) -> dict:
        return {
            "rows_total": self.rows_total,
            "in_scope_rows": self.in_scope_rows,
            "units_by_country_engine": self.units_by_country_engine,
            "units_total": self.units_total,
        }


def _num_int(value, where: str) -> int:
    raw = str(value).strip()
    if not re.fullmatch(r"[+-]?\d+", raw):
        raise CatalogValidationError(f"n_replicates no entero en {where}: {raw!r}")
    return int(raw)


def validate_sheet_rows(rows: List[dict], *, countries, priority: str,
                        engines=("chatgpt_search", "google_aio")) -> ValidationReport:
    """Valida encabezados, unicidad, locations, flags, réplicas y cobertura país.

    Reglas duras (cualquier desviación ⇒ CatalogValidationError, sin fallback):
      * encabezados obligatorios presentes;
      * `prompt_id` único y no vacío; no se cambian identificadores;
      * `prompt_text` no vacío en filas P1 activas dentro de alcance;
      * `n_replicates` entero > 0;
      * flags booleanos válidos (is_active/run_chatgpt/run_ai_overview);
      * `location_code` EXACTO por país del alcance;
      * cada país del alcance con ≥1 unidad activa P1 y ≥1 motor conocido;
      * sin motor desconocido ni fallback.
    """
    if not rows:
        raise CatalogValidationError("catálogo vacío (sin filas)")

    headers = set(rows[0].keys())
    missing = [h for h in REQUIRED_HEADERS if h not in headers]
    if missing:
        raise CatalogValidationError(f"faltan encabezados obligatorios: {missing}")

    countries = tuple(str(c).strip().upper() for c in countries)
    priority = str(priority).strip().upper()
    flag_cols = ("is_active", "run_chatgpt", "run_ai_overview")

    seen_ids = set()
    counts: Dict[str, Dict[str, int]] = {c: {e: 0 for e in engines} for c in countries}
    active_p1_by_country = {c: 0 for c in countries}
    in_scope = 0

    for idx, r in enumerate(rows, start=2):        # fila 1 = encabezados
        where = f"fila {idx}"
        pid = str(r.get("prompt_id", "")).strip()
        if not pid:
            raise CatalogValidationError(f"prompt_id vacío en {where}")
        if pid in seen_ids:
            raise CatalogValidationError(
                f"prompt_id duplicado: {pid!r} en {where} (identificadores únicos)")
        seen_ids.add(pid)

        iso = str(r.get("country_iso", "")).strip().upper()
        for col in flag_cols:
            val = str(r.get(col, "")).strip().upper()
            if val not in _BOOL_TRUE and val not in _BOOL_FALSE:
                raise CatalogValidationError(
                    f"{col} booleano inválido en {where} ({pid}): {val!r}")

        n = _num_int(r.get("n_replicates", ""), where)
        if n <= 0:
            raise CatalogValidationError(
                f"n_replicates debe ser > 0 en {where} ({pid}): {n}")

        if iso not in countries:
            continue                                # fuera de alcance (se ignora)
        in_scope += 1

        exp_loc = LOCATION_BY_COUNTRY.get(iso)
        loc = str(r.get("location_code", "")).strip()
        if exp_loc is not None and loc != exp_loc:
            raise CatalogValidationError(
                f"location_code inválido para {iso} en {where} ({pid}): "
                f"{loc!r} (esperado {exp_loc!r})")

        active = str(r.get("is_active", "")).strip().upper() in _BOOL_TRUE
        is_p1 = str(r.get("priority", "")).strip().upper() == priority
        if active and is_p1:
            if not str(r.get("prompt_text", "")).strip():
                raise CatalogValidationError(
                    f"prompt_text vacío en fila P1 activa {where} ({pid})")
            active_p1_by_country[iso] += 1
            flags = {
                "chatgpt_search": str(r.get("run_chatgpt", "")).strip().upper() in _BOOL_TRUE,
                "google_aio": str(r.get("run_ai_overview", "")).strip().upper() in _BOOL_TRUE,
            }
            unknown = [k for k in flags if k not in engines]
            if unknown:                              # pragma: no cover - defensivo
                raise CatalogValidationError(f"motor desconocido: {unknown}")
            for eng in engines:
                if flags.get(eng):
                    counts[iso][eng] += n

    zeros = [c for c in countries if active_p1_by_country[c] == 0]
    if zeros:
        raise CatalogValidationError(
            f"países del alcance sin unidades activas P1: {zeros} (sin fallbacks)")

    # Ningún país puede quedar con un motor en 0 si el alcance exige los 2 motores.
    for c in countries:
        for eng in engines:
            if counts[c][eng] == 0:
                raise CatalogValidationError(
                    f"el país {c} no tiene unidades del motor {eng} (sin fallback)")

    units_total = sum(counts[c][e] for c in countries for e in engines)
    return ValidationReport(
        rows_total=len(rows), in_scope_rows=in_scope,
        units_by_country_engine=counts, units_total=units_total,
        countries_present=countries, priority=priority)


# ── Store de snapshots por período (inmutable, atómico) ──────────────────────
def _sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class CatalogSnapshotStore:
    """Snapshots inmutables por período bajo una raíz configurable."""

    def __init__(self, root: str, *, url: str = SHEET_CSV_URL,
                 transport=None, now=None, timeout: float = 60.0):
        self.root = root
        self.url = url
        self.transport = transport or urllib_fetch_csv
        self._now = now
        self.timeout = timeout

    # ── rutas ────────────────────────────────────────────────────────────
    def period_dir(self, period: str) -> str:
        return os.path.join(self.root, period)

    def catalog_path(self, period: str) -> str:
        return os.path.join(self.period_dir(period), _CATALOG_FILENAME)

    def meta_path(self, period: str) -> str:
        return os.path.join(self.period_dir(period), _META_FILENAME)

    def _lock_path(self, period: str) -> str:
        return os.path.join(self.root, f".lock-{period}")

    def _now_iso(self) -> str:
        return (self._now or datetime.now(timezone.utc)).isoformat()

    # ── presencia / lectura (SÓLO LECTURA) ───────────────────────────────
    def is_complete(self, period: str) -> bool:
        """¿Existe un snapshot del período? (no verifica integridad profunda)."""
        return os.path.isfile(self.meta_path(period)) and os.path.isfile(self.catalog_path(period))

    def _read_meta(self, period: str) -> dict:
        try:
            with open(self.meta_path(period), "r", encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError) as e:
            raise SnapshotCorruptError(
                f"snapshot {period}: metadata ilegible ({e})") from e
        if not isinstance(meta, dict):
            raise SnapshotCorruptError(f"snapshot {period}: metadata no es objeto")
        return meta

    def reuse(self, period: str) -> dict:
        """Verifica integridad del snapshot y lo devuelve SIN red ni escritura.

        Comprueba: metadata del período, hash del catálogo (recalculado y contra
        el archivo .sha256), archivos listados presentes y conteos coherentes.
        Un snapshot corrupto/incompleto se RECHAZA (no se refetchea en silencio).
        """
        d = self.period_dir(period)
        if not self.is_complete(period):
            raise SnapshotCorruptError(
                f"snapshot {period} incompleto: faltan archivos en {d}")

        meta = self._read_meta(period)
        if str(meta.get("period")) != str(period):
            raise SnapshotCorruptError(
                f"snapshot {period}: metadata declara período {meta.get('period')!r}")
        if meta.get("source_url") != self.url:
            raise SnapshotSourceChanged(
                "la fuente configurada difiere de la registrada en el snapshot "
                f"({period}): se BLOQUEA la reutilización (sin refetch silencioso)")

        # archivos declarados presentes
        for rel in meta.get("files", []) or []:
            if not os.path.isfile(os.path.join(d, rel)):
                raise SnapshotCorruptError(
                    f"snapshot {period}: falta el archivo declarado {rel!r}")

        # hash del catálogo: recalculado == declarado == .sha256 en disco
        try:
            rows, recomputed = load_frozen(self.catalog_path(period))
        except (OSError, ValueError) as e:
            raise SnapshotCorruptError(f"snapshot {period}: catálogo ilegible ({e})") from e
        if recomputed != meta.get("catalog_hash"):
            raise SnapshotCorruptError(
                f"snapshot {period}: hash del catálogo no coincide "
                f"(meta={meta.get('catalog_hash')} real={recomputed})")
        sha_file = self.catalog_path(period) + ".sha256"
        try:
            with open(sha_file, "r", encoding="utf-8") as f:
                on_disk = f.read().strip()
        except OSError as e:
            raise SnapshotCorruptError(f"snapshot {period}: falta .sha256 ({e})") from e
        if on_disk != recomputed:
            raise SnapshotCorruptError(
                f"snapshot {period}: .sha256 no coincide con el catálogo")

        # conteos coherentes: revalidar el catálogo congelado y recomputar
        rep = validate_sheet_rows(rows, countries=meta.get("countries") or [],
                                  priority=str(meta.get("priority") or "P1"))
        counts = meta.get("counts") or {}
        if counts.get("units_total") != rep.units_total:
            raise SnapshotCorruptError(
                f"snapshot {period}: units_total no coincide "
                f"(meta={counts.get('units_total')} real={rep.units_total})")
        if counts.get("rows_total") != rep.rows_total:
            raise SnapshotCorruptError(
                f"snapshot {period}: rows_total no coincide")

        return {
            "status": "reused", "period": period, "snapshot_created": False,
            "snapshot_reused": True, "path": self.catalog_path(period),
            "catalog_hash": recomputed, "counts": counts,
            "units_total": rep.units_total, "source_url": meta.get("source_url"),
            "source_hash": meta.get("source_hash"), "fetched_at": meta.get("fetched_at"),
            "metadata": meta,
        }

    # ── captura (GET gratuito) + congelación atómica ─────────────────────
    def fetch_and_freeze(self, period: str, *, countries, priority: str,
                         engines=("chatgpt_search", "google_aio")) -> dict:
        """NUEVO período: un GET gratuito, validación y congelación ATÓMICA.

        Escribe en staging y renombra al directorio final SÓLO al completar.
        Nunca sobrescribe un snapshot existente. Un fallo no deja parcial.
        """
        os.makedirs(self.root, exist_ok=True)
        final = self.period_dir(period)

        # Lock por período: un solo proceso captura (sin doble fetch).
        with SingleInstanceLock(self._lock_path(period)):
            if self.is_complete(period):
                raise SnapshotExistsError(
                    f"ya existe snapshot del período {period}; no se sobrescribe")

            status, text = self.transport(self.url, timeout=self.timeout)
            if int(status) != 200:
                raise CatalogFetchError(f"el Sheet devolvió HTTP {status}")
            rows = parse_csv_rows(text)
            report = validate_sheet_rows(rows, countries=countries,
                                         priority=priority, engines=engines)

            staging = os.path.join(
                self.root, f".staging-{period}-{os.getpid()}-{os.urandom(4).hex()}")
            try:
                os.makedirs(staging, exist_ok=False)
                cat_path = os.path.join(staging, _CATALOG_FILENAME)
                h = freeze_catalog(rows, cat_path)          # escribe CSV + .sha256
                meta = {
                    "period": period,
                    "catalog_hash": h,
                    "source_url": self.url,
                    "source_hash": _sha256_text(text),
                    "fetched_at": self._now_iso(),
                    "counts": report.as_counts(),
                    "units_total": report.units_total,
                    "countries": list(countries),
                    "engines": list(engines),
                    "priority": priority,
                    "files": [_CATALOG_FILENAME, _CATALOG_FILENAME + ".sha256"],
                }
                with open(os.path.join(staging, _META_FILENAME), "w", encoding="utf-8") as f:
                    json.dump(meta, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())

                if os.path.exists(self.meta_path(period)) or os.path.exists(self.catalog_path(period)):
                    raise SnapshotExistsError(
                        f"apareció un snapshot del período {period} durante la captura; "
                        "no se sobrescribe")
                try:
                    os.rename(staging, final)               # atómico; falla si final existe
                except FileExistsError as e:
                    raise SnapshotExistsError(
                        f"otro proceso creó el snapshot {period}; no se sobrescribe") from e
                staging = None                              # renombrado: no borrar
            finally:
                if staging and os.path.isdir(staging):
                    shutil.rmtree(staging, ignore_errors=True)

            return {
                "status": "created", "period": period,
                "snapshot_created": True, "snapshot_reused": False,
                "path": self.catalog_path(period), "catalog_hash": h,
                "counts": report.as_counts(), "units_total": report.units_total,
                "source_url": self.url, "source_hash": meta["source_hash"],
                "fetched_at": meta["fetched_at"],
            }

    # ── resolución: reutilizar o capturar ────────────────────────────────
    def ensure(self, period: str, *, countries, priority: str,
               engines=("chatgpt_search", "google_aio")) -> dict:
        """Reutiliza el snapshot del período si existe; si no, lo captura.

        Un snapshot CORRUPTO se rechaza (no se refetchea). Reutilización = sólo
        lectura.
        """
        if os.path.isdir(self.period_dir(period)):
            return self.reuse(period)          # verifica integridad; puede lanzar
        return self.fetch_and_freeze(period, countries=countries, priority=priority,
                                     engines=engines)


def state_artifacts_for_period(state_dir: str, period: str) -> List[str]:
    """Archivos de estado del período (checkpoints/ledger/resultados)."""
    if not os.path.isdir(state_dir):
        return []
    out = []
    for name in os.listdir(state_dir):
        if period in name:
            out.append(name)
    return sorted(out)
