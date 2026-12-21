"""Backend HTTPS (Supabase PostgREST) equivalente a ``PostgresDbClient``.

Se usa cuando la máquina NO alcanza Postgres directo (p. ej. el box): todo va
por HTTPS a ``<SUPABASE_URL>/rest/v1``. Selección: ``GS_DB_BACKEND=rest``
(ver ``gs_automation.db_factory``). El backend psycopg2 queda intacto.

Credenciales (NUNCA se imprimen ni se registran):
  * ``SUPABASE_URL``          p. ej. https://<ref>.supabase.co   (solo https)
  * ``SUPABASE_SERVICE_KEY``  llave secreta ``sb_secret_...`` (o service_role
    legacy). Se envía en los headers ``apikey`` y ``Authorization: Bearer``.

Diferencias con el backend Postgres (documentadas):
  * PostgREST no ofrece transacción multi-tabla. ``upsert_batch`` usa
    **upsert-then-prune**: (1) upsert por lotes con ``on_conflict`` +
    ``Prefer: resolution=merge-duplicates`` en las 4 tablas, (2) borra SOLO
    las filas del batch cuya clave natural ya no está en el conjunto esperado
    (filas stale de marcas/dominios). Nunca deja el batch vacío a medio camino
    y es idempotente: re-ejecutarlo tras un fallo converge al mismo estado.
    El gate de publicación (conteos + verify_batch_content) sigue siendo la
    garantía de que no se marca publicado un estado parcial.
  * ``readiness_precheck`` es solo GET (OpenAPI de la Data API): verifica que
    la llave funciona, que las 4 tablas están expuestas y que tienen las
    columnas requeridas. No escribe.
"""

from __future__ import annotations

import json
import os
import random
import time
from typing import Dict, Iterable, List, Optional
from urllib.parse import urlparse

from .db import PostgresDbClient

TABLES = ("metricas", "marcas", "dominios", "respuestas")
KEY_COLS = {
    "metricas": ["batch_id", "prompt_id", "model_source"],
    "marcas": ["batch_id", "prompt_id", "model_source", "brand_name"],
    "dominios": ["batch_id", "prompt_id", "model_source", "domain"],
    "respuestas": ["batch_id", "prompt_id", "model_source", "replicate_id"],
}
REQUIRED_COLS = {
    "metricas": ["batch_id", "prompt_id", "model_source", "top_brand"],
    "marcas": ["batch_id", "prompt_id", "model_source", "brand_name", "is_top_brand"],
    "dominios": ["batch_id", "prompt_id", "model_source", "domain"],
    "respuestas": ["batch_id", "prompt_id", "model_source", "replicate_id",
                   "raw_response_text"],
}
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504, 520, 522, 524}


class RestError(RuntimeError):
    """Error HTTP de PostgREST. El mensaje NUNCA contiene la llave."""


def _json_default(v):
    from datetime import date, datetime
    from decimal import Decimal
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    if hasattr(v, "item"):          # numpy scalar
        return v.item()
    raise TypeError(f"no serializable: {type(v).__name__}")


def _quote(v) -> str:
    """Valor para filtros PostgREST in.(...) con comillas dobles escapadas."""
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def _jwt_role(key: str):
    """Claim ``role`` de una llave JWT heredada (sin validar firma); None si no es JWT."""
    import base64
    parts = key.split(".")
    if len(parts) != 3:
        return None
    try:
        pad = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(pad.encode("ascii"))).get("role")
    except Exception:
        return None


def _require_service_key(key: str) -> None:
    """Falla EXPLÍCITO si la llave no es de servicio (anon/publishable).

    Con una llave anon/publishable las escrituras y la RPC de refresco
    (EXECUTE solo para service_role) darían permission denied. Nunca incluye la
    llave en el mensaje.
    """
    if key.startswith("sb_publishable_"):
        raise ValueError("SUPABASE_SERVICE_KEY es una llave publishable (anon); se requiere sb_secret_… o service_role")
    role = _jwt_role(key)
    if role is not None and role != "service_role":
        raise ValueError(f"SUPABASE_SERVICE_KEY es un JWT con role={role!r}; se requiere service_role")


class RestTransport:
    """HTTP mínimo con reintentos + backoff exponencial con jitter."""

    def __init__(self, base_url: str, key: str, timeout=(10, 60),
                 max_attempts: int = 5, backoff_base: float = 1.0,
                 session=None, sleep=time.sleep):
        u = urlparse(base_url.rstrip("/"))
        if u.scheme != "https" or not u.hostname:
            raise ValueError("SUPABASE_URL debe ser https://<ref>.supabase.co")
        host = u.hostname.lower()
        if host in ("localhost",) or host.startswith(("127.", "10.", "192.168.", "169.254.")):
            raise ValueError("SUPABASE_URL no puede ser localhost ni una IP privada")
        if not key:
            raise ValueError("falta SUPABASE_SERVICE_KEY")
        _require_service_key(key)
        path = u.path.rstrip("/")
        if not path.endswith("/rest/v1"):
            path = path + "/rest/v1"
        self.base = f"https://{u.netloc}{path}"
        self._key = key
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self._sleep = sleep
        if session is None:
            import requests
            session = requests.Session()
        self.session = session
        self.calls = 0

    def __repr__(self):                      # nunca exponer la llave
        return f"RestTransport(base={self.base!r}, key=«redactada»)"

    def _headers(self, extra: Optional[dict] = None) -> dict:
        h = {"apikey": self._key, "Authorization": f"Bearer {self._key}",
             "Accept": "application/json"}
        if extra:
            h.update(extra)
        return h

    def request(self, method: str, path: str, params=None, body=None,
                headers: Optional[dict] = None):
        url = f"{self.base}/{path.lstrip('/')}" if path else self.base + "/"
        data = None
        hdrs = self._headers(headers)
        if body is not None:
            data = json.dumps(body, default=_json_default, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        last = None
        for attempt in range(1, self.max_attempts + 1):
            self.calls += 1
            try:
                r = self.session.request(method, url, params=params, data=data,
                                         headers=hdrs, timeout=self.timeout)
            except Exception as exc:          # red / TLS / timeout
                last = f"{type(exc).__name__}"
                r = None
            if r is not None:
                if r.status_code < 400:
                    return r
                if r.status_code not in RETRY_STATUS:
                    raise RestError(f"{method} {path} -> HTTP {r.status_code}: "
                                    f"{_safe_body(r, self._key)}")
                last = f"HTTP {r.status_code}"
            if attempt < self.max_attempts:
                delay = self.backoff_base * (2 ** (attempt - 1))
                self._sleep(delay + random.uniform(0, delay / 4))
        raise RestError(f"{method} {path} falló tras {self.max_attempts} intentos ({last})")


def _safe_body(r, key: str) -> str:
    try:
        txt = r.text[:400]
    except Exception:
        return "<sin cuerpo>"
    return txt.replace(key, "«redactada»") if key else txt


class RestDbClient(PostgresDbClient):
    """Misma interfaz que PostgresDbClient pero vía PostgREST (HTTPS)."""

    def __init__(self, supabase_url: str, service_key: str, project_dir: str = None,
                 dashboard_verifier=None, chunk_size: int = 500,
                 page_size: int = 1000, transport: RestTransport = None,
                 dry_run: bool = False):
        super().__init__(db_url=None, project_dir=project_dir,
                         dashboard_verifier=dashboard_verifier)
        self.rest = transport or RestTransport(supabase_url, service_key)
        self.chunk_size = chunk_size
        self.page_size = page_size
        self.dry_run = dry_run
        self.last_plan: Dict[str, object] = {}

    def __repr__(self):
        return f"RestDbClient({self.rest!r}, dry_run={self.dry_run})"

    # ── lectura ───────────────────────────────────────────────────────────
    def _count(self, table: str, filters: dict) -> int:
        r = self.rest.request("GET", table, params={"select": KEY_COLS[table][0], **filters},
                              headers={"Prefer": "count=exact", "Range-Unit": "items",
                                       "Range": "0-0"})
        cr = r.headers.get("content-range", "*/0")
        total = cr.split("/")[-1]
        return int(total) if total.isdigit() else 0

    def fetch_rows(self, table: str, select: Iterable[str], batch_id: str) -> List[dict]:
        cols = list(select)
        if "id" not in cols:
            cols = ["id"] + cols
        out: List[dict] = []
        offset = 0
        while True:
            r = self.rest.request("GET", table, params={
                "select": ",".join(cols), "batch_id": f"eq.{batch_id}",
                "order": "id.asc", "limit": self.page_size, "offset": offset})
            page = r.json()
            out.extend(page)
            if len(page) < self.page_size:
                return out
            offset += self.page_size

    def count_batch(self, batch_id: str) -> Dict[str, int]:
        return {t: self._count(t, {"batch_id": f"eq.{batch_id}"}) for t in TABLES}

    def batches_in_range(self, country: str, start, end) -> List[str]:
        """batch_id distintos del país con batch_date en [start, end] (solo GET)."""
        out, offset = set(), 0
        while True:
            r = self.rest.request("GET", "metricas", params=[
                ("select", "batch_id"), ("country_id", f"eq.{country}"),
                ("batch_date", f"gte.{start.isoformat()}"),
                ("batch_date", f"lte.{end.isoformat()}"),
                ("order", "id.asc"), ("limit", str(self.page_size)), ("offset", str(offset))])
            page = r.json()
            out.update(p["batch_id"] for p in page)
            if len(page) < self.page_size:
                return sorted(out)
            offset += self.page_size

    def batch_exists(self, batch_id: str) -> bool:
        for t in ("metricas", "respuestas"):
            r = self.rest.request("GET", t, params={"select": "batch_id",
                                                     "batch_id": f"eq.{batch_id}", "limit": 1})
            if r.json():
                return True
        return False

    # ── escritura ─────────────────────────────────────────────────────────
    @staticmethod
    def _split(results):
        return {
            "metricas": [r["metrica"] for r in results],
            "marcas": [m for r in results for m in r["marcas"]],
            "dominios": [d for r in results for d in r["dominios"]],
            "respuestas": [x for r in results for x in r["respuestas"]],
        }

    def upsert_rows(self, table: str, rows: List[dict], conflict_cols: List[str]) -> int:
        """Equivalente a update_db.upsert_table(..., do_update=True) por HTTPS."""
        if not rows:
            return 0
        cols = list(rows[0].keys())
        for r in rows:
            if list(r.keys()) != cols:
                raise ValueError(f"{table}: filas con columnas heterogéneas")
        if self.dry_run:
            return len(rows)
        params = {"on_conflict": ",".join(conflict_cols), "columns": ",".join(cols)}
        hdrs = {"Prefer": "resolution=merge-duplicates,return=minimal"}
        for i in range(0, len(rows), self.chunk_size):
            self.rest.request("POST", table, params=params, body=rows[i:i + self.chunk_size],
                              headers=hdrs)
        return len(rows)

    def _delete_ids(self, table: str, ids: List[int]) -> int:
        if self.dry_run or not ids:
            return len(ids)
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            self.rest.request("DELETE", table,
                              params={"id": "in.(" + ",".join(str(int(x)) for x in chunk) + ")"},
                              headers={"Prefer": "return=minimal"})
        return len(ids)

    def plan_batch(self, batch_id: str, rows: List[dict]) -> Dict[str, object]:
        """Payloads + filas stale a borrar, sin escribir (base del dry-run)."""
        expected = self._split(list(self._groups(rows)))
        plan = {}
        for t in TABLES:
            kc = KEY_COLS[t]
            exp_keys = {tuple(str(r[c]) for c in kc) for r in expected[t]}
            for r in expected[t]:
                if r.get("batch_id") != batch_id:
                    raise ValueError(f"{t}: fila con batch_id distinto al publicado")
            db_rows = self.fetch_rows(t, kc, batch_id)
            stale = [d["id"] for d in db_rows
                     if tuple(str(d[c]) for c in kc) not in exp_keys]
            plan[t] = {"payload": expected[t], "stale_ids": stale,
                       "db_rows": len(db_rows)}
        return plan

    def upsert_batch(self, batch_id: str, rows: List[dict]) -> Dict[str, int]:
        plan = self.plan_batch(batch_id, rows)
        counts = {}
        for t in TABLES:                       # 1) upsert (merge) completo
            counts[t] = self.upsert_rows(t, plan[t]["payload"], KEY_COLS[t])
        pruned = {}
        for t in TABLES:                       # 2) prune de claves stale del batch
            pruned[t] = self._delete_ids(t, plan[t]["stale_ids"])
        self.last_plan = {"batch_id": batch_id, "dry_run": self.dry_run,
                          "upserted": counts, "pruned_stale": pruned}
        return counts

    # ── verificación ──────────────────────────────────────────────────────
    def verify_batch_content(self, batch_id: str, rows: List[dict]) -> Dict[str, object]:
        from datetime import date, datetime
        from decimal import Decimal

        def normalized(value):
            if isinstance(value, bool) or value is None:
                return value
            if isinstance(value, (int, float, Decimal)):
                return Decimal(str(value))
            if isinstance(value, (date, datetime)):
                return value.isoformat()
            return value

        expected = self._split(list(self._groups(rows)))
        keys_match = content_match = True
        details = {}
        for table, key_cols in KEY_COLS.items():
            content_cols = sorted(set().union(*(set(r) for r in expected[table])) - set(key_cols)) \
                if expected[table] else []
            db_rows = self.fetch_rows(table, key_cols + content_cols, batch_id)
            db_index = {tuple(normalized(d[c]) for c in key_cols):
                        tuple(normalized(d[c]) for c in content_cols) for d in db_rows}
            exp_index = {tuple(normalized(r.get(c)) for c in key_cols):
                         tuple(normalized(r.get(c)) for c in content_cols) for r in expected[table]}
            unique = len(db_index) == len(db_rows) and len(exp_index) == len(expected[table])
            diff_keys = [k for k in exp_index if k in db_index and exp_index[k] != db_index[k]]
            keys_match = keys_match and unique and set(db_index) == set(exp_index)
            ok = unique and db_index == exp_index
            content_match = content_match and ok
            details[table] = {"expected": len(exp_index), "actual": len(db_index),
                              "content_match": ok,
                              "missing_in_db": len(set(exp_index) - set(db_index)),
                              "extra_in_db": len(set(db_index) - set(exp_index)),
                              "value_diffs": len(diff_keys),
                              "diff_examples": [list(map(str, k)) for k in diff_keys[:3]]}
        return {"keys_match": keys_match, "content_match": content_match, "details": details}

    def readiness_precheck(self, rows: List[dict]) -> Dict[str, object]:
        """Solo GET: llave válida, tablas expuestas, columnas requeridas."""
        try:
            spec = self.rest.request("GET", "").json()
        except RestError as e:
            return {"read_only": True, "method": "GET-only (PostgREST)", "ready": False,
                    "error": str(e), "missing_columns": {}}
        defs = spec.get("definitions", {})
        missing_cols = {}
        for t, cols in REQUIRED_COLS.items():
            props = (defs.get(t) or {}).get("properties")
            if not props:
                missing_cols[t] = ["<tabla no expuesta en la Data API>"]
                continue
            miss = [c for c in cols if c not in props]
            if miss:
                missing_cols[t] = miss
        expected = self.expected_counts("", rows) if rows else {}
        return {"read_only": True, "method": "GET-only (PostgREST)",
                "transaction_read_only": "n/a (REST GET)",
                "missing_columns": missing_cols, "expected_counts": expected,
                "ready": not missing_cols}

    # ── RPC ───────────────────────────────────────────────────────────────
    def rpc(self, name: str, args: Optional[dict] = None):
        """POST /rpc/<name> (función de public expuesta por PostgREST).

        En dry_run no llama nada (devuelve None): la RPC puede escribir.
        """
        import re
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", name or ""):
            raise ValueError(f"nombre de función inválido: {name!r}")
        if self.dry_run:
            return None
        # Sin reintentos ciegos (un timeout de lectura no implica fallo en el
        # servidor; reintentar apilaría REFRESH) y con lectura más larga.
        saved = (self.rest.max_attempts, self.rest.timeout)
        self.rest.max_attempts, self.rest.timeout = 1, (10, 180)
        try:
            r = self.rest.request("POST", f"rpc/{name}", body=args or {})
        finally:
            self.rest.max_attempts, self.rest.timeout = saved
        return r.json() if (r.text or "").strip() else None

    def metricas_batches(self) -> int:
        """Número de batch_id distintos en metricas (solo GET, paginado)."""
        seen, offset = set(), 0
        while True:
            page = self.rest.request("GET", "metricas", params={
                "select": "batch_id", "order": "id.asc",
                "limit": self.page_size, "offset": offset}).json()
            seen.update(p["batch_id"] for p in page)
            if len(page) < self.page_size:
                return len(seen)
            offset += self.page_size

    def close(self):
        try:
            self.rest.session.close()
        except Exception:
            pass
