"""Cliente de DB para publicación + análisis del upsert actual.

IMPORTANTE — riesgos documentados del upsert existente (update_db.upsert_table):
  * `ON CONFLICT (...) DO UPDATE` con clave (batch_id, prompt_id, model_source,
    brand_name) / (..., domain): en una REEJECUCIÓN del MISMO batch_id, si una
    marca o dominio deja de aparecer, la fila vieja NO se borra → quedan filas
    STALE que sobreestiman marcas/dominios. `respuestas` y `metricas` sí se
    actualizan por clave completa.
  * Mitigación SIN cambiar el esquema (no autorizado): para un batch_id que se
    recarga, borrar antes las filas de ese batch_id y recargar el conjunto
    completo en UNA transacción (delete-then-insert idempotente). El gate de
    publicación ya exige conjunto completo + verificación exacta.
  * Atomicidad: toda la carga ocurre en una transacción (commit al final); si
    algo falla, no se marca publicado.

Este cliente reutiliza la transformación de `update_db` (import perezoso) para
NO duplicar la lógica de marcas/dominios. No se ejecuta en este entorno
(psycopg2/pandas no instalados): los tests offline usan `tests.fakes.FakeDB`.
"""

from __future__ import annotations

import os
from typing import Dict, List


class MissingDependency(RuntimeError):
    pass


class PostgresDbClient:
    def __init__(self, db_url: str, project_dir: str = None, dashboard_verifier=None):
        self.db_url = db_url
        self.dashboard_verifier = dashboard_verifier
        self.project_dir = project_dir or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self._conn = None

    # ── dependencias (perezosas) ─────────────────────────────────────────
    def _psycopg2(self):
        try:
            import psycopg2
            return psycopg2
        except ImportError as e:
            raise MissingDependency(
                "psycopg2 no instalado — instala las dependencias del proyecto "
                "para publicar en Supabase (este entorno es stdlib-only).") from e

    def _update_db(self):
        import importlib.util
        path = os.path.join(self.project_dir, "update_db.py")
        spec = importlib.util.spec_from_file_location("update_db_gs", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _connection(self):
        if self._conn is None:
            self._conn = self._psycopg2().connect(self.db_url)
        return self._conn

    # ── transformación (reutiliza update_db.process_group) ───────────────
    def _groups(self, rows: List[dict]):
        udb = self._update_db()
        import pandas as pd
        df = pd.DataFrame(rows)
        for (batch_id, prompt_id, model_source), g in df.groupby(
                ["batch_id", "prompt_id", "model_source"], sort=False):
            yield udb.process_group(g)

    def expected_counts(self, batch_id: str, rows: List[dict]) -> Dict[str, int]:
        metricas = marcas = dominios = respuestas = 0
        for res in self._groups(rows):
            metricas += 1
            marcas += len(res["marcas"])
            dominios += len(res["dominios"])
            respuestas += len(res["respuestas"])
        return {"metricas": metricas, "marcas": marcas,
                "dominios": dominios, "respuestas": respuestas}

    def upsert_batch(self, batch_id: str, rows: List[dict]) -> Dict[str, int]:
        """Reemplaza el batch completo en UNA transacción (delete-then-load).

        Evita filas stale de marcas/dominios en recargas del mismo batch_id.
        """
        udb = self._update_db()
        conn = self._connection()
        cur = conn.cursor()
        try:
            # idempotencia sin cambio de esquema: limpiar el batch antes de cargar
            for table in ("respuestas", "marcas", "dominios", "metricas"):
                cur.execute(f"DELETE FROM {table} WHERE batch_id = %s", (batch_id,))

            results = list(self._groups(rows))
            all_metricas = [r["metrica"] for r in results]
            all_marcas = [m for r in results for m in r["marcas"]]
            all_dominios = [d for r in results for d in r["dominios"]]
            all_resp = [x for r in results for x in r["respuestas"]]

            counts = {
                "metricas": udb.upsert_table(cur, "metricas", all_metricas,
                                             ["batch_id", "prompt_id", "model_source"], True),
                "marcas": udb.upsert_table(cur, "marcas", all_marcas,
                                           ["batch_id", "prompt_id", "model_source", "brand_name"], True),
                "dominios": udb.upsert_table(cur, "dominios", all_dominios,
                                             ["batch_id", "prompt_id", "model_source", "domain"], True),
                "respuestas": udb.upsert_table(cur, "respuestas", all_resp,
                                               ["batch_id", "prompt_id", "model_source", "replicate_id"], True),
            }
            conn.commit()
            return counts
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()

    def count_batch(self, batch_id: str) -> Dict[str, int]:
        conn = self._connection()
        cur = conn.cursor()
        out = {}
        try:
            for table in ("metricas", "marcas", "dominios", "respuestas"):
                cur.execute(f"SELECT count(*) FROM {table} WHERE batch_id = %s", (batch_id,))
                out[table] = int(cur.fetchone()[0])
        finally:
            cur.close()
        return out

    # ── guardia de colisión y verificación por CLAVES+CONTENIDO ──────────
    _KEY_COLS = {
        "metricas": ["batch_id", "prompt_id", "model_source"],
        "marcas": ["batch_id", "prompt_id", "model_source", "brand_name"],
        "dominios": ["batch_id", "prompt_id", "model_source", "domain"],
        "respuestas": ["batch_id", "prompt_id", "model_source", "replicate_id"],
    }
    # Content columns are derived from the actual transformation output below;
    # respuestas has no persisted status column in the current database schema.

    def batches_in_range(self, country: str, start, end) -> list:
        """batch_id distintos del país con batch_date en [start, end] (solo lectura)."""
        conn = self._connection()
        cur = conn.cursor()
        try:
            cur.execute("SELECT DISTINCT batch_id FROM metricas WHERE country_id = %s "
                        "AND batch_date BETWEEN %s AND %s ORDER BY batch_id",
                        (country, start, end))
            return [r[0] for r in cur.fetchall()]
        finally:
            cur.close()

    def batch_exists(self, batch_id: str) -> bool:
        """True si YA hay filas de ese batch (en cualquier tabla).

        Se usa como guardia de colisión ANTES de cargar: un batch ajeno nunca
        se pisa.
        """
        conn = self._connection()
        cur = conn.cursor()
        try:
            for table in ("metricas", "respuestas"):
                cur.execute(f"SELECT 1 FROM {table} WHERE batch_id = %s LIMIT 1",
                            (batch_id,))
                if cur.fetchone():
                    return True
            return False
        finally:
            cur.close()

    def verify_batch_content(self, batch_id: str, rows: List[dict]) -> Dict[str, object]:
        """Compara CLAVES y CONTENIDO del batch contra las filas esperadas.

        Devuelve `{"keys_match": bool, "content_match": bool, ...}`. Un conteo
        igual NO basta: se comparan claves exactas y todos los campos que la
        transformación persistiría en las cuatro tablas. Los números y fechas
        se normalizan para comparar tipos Python/PostgreSQL sin falsos positivos.
        La comprobación se puede ejecutar con una conexión READ ONLY.
        """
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

        conn = self._connection()
        cur = conn.cursor()
        try:
            # Expected output contains only columns actually written by the transform.
            # In particular, respuestas does NOT persist a status column.
            results = list(self._groups(rows))
            expected = {
                "metricas": [r["metrica"] for r in results],
                "marcas": [m for r in results for m in r["marcas"]],
                "dominios": [d for r in results for d in r["dominios"]],
                "respuestas": [x for r in results for x in r["respuestas"]],
            }

            keys_match = True
            content_match = True
            details = {}
            for table, key_cols in self._KEY_COLS.items():
                content_cols = sorted(set().union(*(set(r) for r in expected[table])) - set(key_cols))
                selected_cols = key_cols + content_cols
                if not all(c.replace('_', '').isalnum() for c in selected_cols):
                    raise ValueError('invalid local transform column identifier')
                sel = ", ".join(selected_cols)
                cur.execute(f"SELECT {sel} FROM public.{table} WHERE batch_id = %s", (batch_id,))
                db_rows = cur.fetchall()
                db_index = {}
                for row in db_rows:
                    key = tuple(normalized(row[i]) for i in range(len(key_cols)))
                    db_index[key] = tuple(normalized(v) for v in row[len(key_cols):])
                exp_index = {}
                for r in expected[table]:
                    key = tuple(normalized(r.get(c)) for c in key_cols)
                    exp_index[key] = tuple(normalized(r.get(c)) for c in content_cols)
                unique = len(db_index) == len(db_rows) and len(exp_index) == len(expected[table])
                keys_match = keys_match and unique and (set(db_index) == set(exp_index))
                content_match = content_match and unique and (db_index == exp_index)
                details[table] = {"expected": len(exp_index), "actual": len(db_index),
                                  "content_match": unique and db_index == exp_index}
            return {"keys_match": keys_match, "content_match": content_match,
                    "details": details}
        finally:
            cur.close()

    def readiness_precheck(self, rows: List[dict]) -> Dict[str, object]:
        """Comprobación READ-ONLY ANTES de gastar: conexión, READ ONLY y esquema.

        Evita pagar llamadas para descubrir después que la DB no puede cargar.
        No escribe nada.
        """
        # Keep the publishing connection separate. Opening an independent read-only
        # session prevents this precheck from accidentally becoming a write path.
        conn = self._psycopg2().connect(
            self.db_url, connect_timeout=15, sslmode='require',
            options='-c default_transaction_read_only=on -c statement_timeout=20000')
        conn.set_session(readonly=True, autocommit=False)
        cur = conn.cursor()
        try:
            cur.execute("SHOW transaction_read_only")
            ro = (cur.fetchone() or ["?"])[0]
            required = {
                "metricas": ["batch_id", "prompt_id", "model_source", "top_brand"],
                "marcas": ["batch_id", "prompt_id", "model_source", "brand_name",
                           "is_top_brand"],
                "dominios": ["batch_id", "prompt_id", "model_source", "domain"],
                "respuestas": ["batch_id", "prompt_id", "model_source",
                               "replicate_id", "raw_response_text"],
            }
            missing_cols = {}
            for table, cols in required.items():
                cur.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = %s", (table,))
                present = {r[0] for r in cur.fetchall()}
                if not present:
                    missing_cols[table] = ["<tabla ausente>"]
                    continue
                missing = [c for c in cols if c not in present]
                if missing:
                    missing_cols[table] = missing
            # Transformación en seco (sin escribir): confirma que process_group corre.
            expected = self.expected_counts("", rows) if rows else {}
            return {"read_only": str(ro).lower() == "on", "transaction_read_only": ro,
                    "missing_columns": missing_cols, "expected_counts": expected,
                    "ready": (str(ro).lower() == "on" and not missing_cols)}
        finally:
            cur.close()
            conn.rollback()
            conn.close()


    # ── RPC (funciones de public, p. ej. refresco de vistas analytics) ────
    RPC_STATEMENT_TIMEOUT = "120s"
    RPC_LOCK_TIMEOUT = "30s"

    def rpc(self, name: str, args: Dict[str, object] = None):
        """``SELECT * FROM public.<name>(...)`` en una conexión PROPIA y corta.

        * Independiente de ``self._conn`` (puede ser read-only o estar cerrada
          en los scripts de reparación).
        * Transacción explícita: ``SET LOCAL statement_timeout/lock_timeout``
          (se descartan al terminar la transacción; seguro con el pooler en modo
          transacción, a diferencia de ``SET`` de sesión u ``options=-c``) y
          ``COMMIT`` explícito. Un REFRESH ... CONCURRENTLY dentro de una función
          siempre corre en la transacción del llamador (igual que vía PostgREST),
          así que lo imprescindible es confirmar, no el autocommit.
        * Error → ROLLBACK y la excepción sube (refresh_analytics la convierte
          en marca pendiente). La conexión se cierra SIEMPRE.
        * Retorno: función escalar (p. ej. jsonb → dict) → el valor; función
          record/TABLE → dict por fila (lista si hay varias); sin filas → None.
        """
        import re
        pattern = r"[a-z_][a-z0-9_]*"
        if not re.fullmatch(pattern, name or ""):
            raise ValueError(f"nombre de función inválido: {name!r}")
        args = dict(args or {})
        for k in args:
            if not re.fullmatch(pattern, k or ""):
                raise ValueError(f"nombre de argumento inválido: {k!r}")
        psycopg2 = self._psycopg2()
        from psycopg2 import sql
        conn = psycopg2.connect(self.db_url, connect_timeout=15, sslmode='require')
        try:
            conn.autocommit = False
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = %s", (self.RPC_STATEMENT_TIMEOUT,))
                cur.execute("SET LOCAL lock_timeout = %s", (self.RPC_LOCK_TIMEOUT,))
                stmt = sql.SQL("SELECT * FROM {}({})").format(
                    sql.Identifier("public", name),
                    sql.SQL(", ").join(sql.SQL("{} => %s").format(sql.Identifier(k)) for k in args))
                cur.execute(stmt, list(args.values()))
                cols = [d[0] for d in (cur.description or [])]
                rows = cur.fetchall()
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()
        if not rows:
            return None
        if len(cols) == 1 and len(rows) == 1:
            return rows[0][0]
        out = [dict(zip(cols, r)) for r in rows]
        return out[0] if len(out) == 1 else out

    def metricas_batches(self) -> int:
        """Número de batch_id distintos en metricas (transacción de solo lectura)."""
        conn = self._psycopg2().connect(self.db_url, connect_timeout=15, sslmode='require')
        try:
            conn.set_session(readonly=True, autocommit=False)
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = %s", ("30s",))
                cur.execute("SELECT count(DISTINCT batch_id) FROM public.metricas")
                return int(cur.fetchone()[0])
        finally:
            try:
                conn.rollback()
            finally:
                conn.close()

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None
