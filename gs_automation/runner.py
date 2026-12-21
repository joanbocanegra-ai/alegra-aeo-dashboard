#!/usr/bin/env python3
"""Runner seguro de Golden Stack — fail-closed, sin efectos por defecto.

Diferencias clave con run_batch.py:
  * CLI seguro por defecto: sin flags hace CHECK-ONLY (no red, no escrituras).
    Ejecutar de verdad exige `--execute`; publicar exige `--publish`.
  * Aborta TODO ante error fatal (401/402/40200/40201/40203).
  * Checkpoint durable por resultado; reanuda sólo pendientes; nunca repite
    éxitos ni pisa éxitos previos.
  * Lock de SO (instancia única) — sin carreras entre el disparo programado y
    una ejecución manual.
  * Catálogo congelado por hash de periodo.
  * Publicación SEPARADA con verificación exacta del batch.
  * NO toca el Google Sheet ni desactiva AIO; no cambia el esquema de la DB.
"""

from __future__ import annotations

import argparse
import logging
import json
import os
import sys
from datetime import datetime, timezone

from .aio_citations import require_measured_period_month
from .api import DfsClient, parse_engine_result
from .catalog import build_manifest, load_frozen
from .checkpoint import TERMINAL_OK, CheckpointStore
from .config import REQUIRED_ENGINES, ConfigError, load_config
from .creds import CredentialError, load_credentials
from .errors import FatalApiError
from .lock import LockBusy, SingleInstanceLock
from .modelo import (
    detectar_modelo_info, load_detected, needs_detection, save_detected,
    normalize_provider_model, resolve_modelo, update_detected_provider,
)
from .notify import AlertDispatcher, GoogleChatNotifier, NotificationError
from .outbox import Outbox
from .planner import pending_units, unit_key
from .preflight import PreflightError, preflight
from .publish import publish as publish_gate
from .sanitize import sanitize_text

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
log = logging.getLogger(__name__)


def _current_period() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


class Runner:
    def __init__(self, config, *, client=None, db=None, checkpoint=None,
                 notifier=None, outbox=None, catalog_rows=None, lock_path=None):
        self.config = config
        self.client = client
        self.db = db
        self.checkpoint = checkpoint or CheckpointStore(config.checkpoint_dir)
        self.notifier = notifier
        self.outbox = outbox
        self.alerts = AlertDispatcher(notifier, outbox)
        self.catalog_rows = catalog_rows
        self.lock_path = lock_path or os.path.join(config.checkpoint_dir, "run.lock")

    # ── insumos ──────────────────────────────────────────────────────────
    def _period(self) -> str:
        return self.config.period or _current_period()

    def _catalog_rows(self):
        if self.catalog_rows is not None:
            return self.catalog_rows
        rows, _ = load_frozen(self.config.catalog_path)
        return rows

    def _build_manifest(self):
        return build_manifest(
            self._catalog_rows(), countries=self.config.countries,
            priority=self.config.priority, engines=REQUIRED_ENGINES,
            period=self._period())

    def _verify_catalog_hash(self, manifest) -> None:
        expected = self.config.catalog_hash
        if expected and manifest.catalog_hash != expected:
            raise RuntimeError(
                f"hash de catálogo no coincide: config={expected} real={manifest.catalog_hash} "
                "— snapshot distinto, sin fallback")

    def _bind_manifest(self, manifest) -> None:
        """Vincula el periodo a su manifiesto EXACTO (idempotente; rechaza cambios).

        Aunque `config.catalog_hash` se actualice, una reanudación con otro
        catálogo se rechaza: no se mezclan catálogos en un mismo periodo.
        """
        self.checkpoint.assert_manifest(
            manifest.period, manifest.catalog_hash, {"units": len(manifest.units)})

    @staticmethod
    def _calls_by_endpoint(units) -> dict:
        out = {}
        for u in units:
            out[u["model_source"]] = out.get(u["model_source"], 0) + 1
        return out

    # ── check-only (seguro, sin efectos) ─────────────────────────────────
    def check_only(self) -> dict:
        m = self._build_manifest()
        self._verify_catalog_hash(m)
        period = m.period
        pending = pending_units(m.units, self.checkpoint, period)
        calls = self._calls_by_endpoint(pending)
        cfg = self.config
        return {
            "mode": "check-only",
            "period": period,
            "catalog_hash": m.catalog_hash,
            "units_total": len(m.units),
            "pending": len(pending),
            "calls_by_endpoint": calls,
            "upper_bound_usd": round(cfg.budget.upper_bound_usd(calls), 6),
            "required_balance_usd": round(cfg.budget.required_balance_usd(calls), 6),
            "published": self.checkpoint.is_published(period),
            "next_steps": [
                "revisar catálogo congelado y hash",
                "python -m gs_automation.runner --config <cfg> --execute   (requiere credenciales)",
                "python -m gs_automation.runner --config <cfg> --publish   (tras 100% terminal)",
            ],
        }

    # ── ejecución real (fail-closed) ─────────────────────────────────────
    def execute(self, limit: int = 0) -> dict:
        if self.client is None:
            raise RuntimeError("execute() requiere un cliente")

        # Antes de tomar el lock, reservar presupuesto o llamar a DataForSEO:
        # el mes medido tiene que ser legible para aplicar (o no) la regla
        # de envolturas. Un periodo semanal YYYY-Www se reduce al mes del lunes.
        measured_month = require_measured_period_month(self._period())

        with SingleInstanceLock(self.lock_path):
            m = self._build_manifest()
            self._verify_catalog_hash(m)
            self._bind_manifest(m)
            period = m.period

            if self.checkpoint.is_published(period):
                return {"period": period, "already_published": True, "calls": 0}

            pending = pending_units(m.units, self.checkpoint, period)
            if limit and limit > 0:
                pending = pending[:limit]
            if not pending:
                return {"period": period, "calls": 0, "pending": 0,
                        "message": "nada pendiente"}

            calls = self._calls_by_endpoint(pending)
            extra = 0
            seen = set()
            for unit in pending:
                if unit["model_source"] != "chatgpt_search":
                    continue
                iso = unit["country_iso"]
                if iso in seen:
                    continue
                seen.add(iso)
                if needs_detection(self.checkpoint.dir, period, [unit]):
                    extra += 1
            if extra:
                calls = dict(calls)
                calls["chatgpt_search"] = calls.get("chatgpt_search", 0) + extra
            try:
                report = preflight(self.config, self.client, calls)   # fail-closed
            except PreflightError as e:
                self.alerts.dispatch("preflight_bloqueado", period=period,
                                     detail=sanitize_text(str(e)))
                raise

            n_ok = n_noaio = n_err = 0
            modelos = {}
            seen = set()
            path_gpt = self.config.endpoints["chatgpt_search"]
            for unit in pending:
                if unit["model_source"] != "chatgpt_search":
                    continue
                iso = unit["country_iso"]
                if iso in seen:
                    continue
                seen.add(iso)
                attempted, saved = load_detected(self.checkpoint.dir, period, iso)
                if attempted:
                    modelos[iso] = {"modelo": saved}
                    continue
                try:
                    info = detectar_modelo_info(self.client, unit, path_gpt)
                except FatalApiError as e:
                    # 401/402: no se guarda, para que la reanudación vuelva a preguntar.
                    self.alerts.dispatch("fatal", period=period,
                                         detail=sanitize_text(str(e)))
                    raise
                except Exception as exc:
                    log.warning("detectar_modelo: error inesperado en %s: %s", iso, exc)
                    info = {"modelo": None, "raw_excerpt": "", "unrecognized_suffix": None}
                modelos[iso] = info
                save_detected(self.checkpoint.dir, period, iso, info.get("modelo"),
                              raw_text=info.get("raw_excerpt"),
                              unrecognized_suffix=info.get("unrecognized_suffix"))
                if info.get("modelo"):
                    log.info("modelo detectado en %s: %s", iso, info["modelo"])
                else:
                    log.warning("detectar_modelo en %s: NULL (la corrida continúa)", iso)

            for u in pending:
                eng = u["model_source"]
                path = self.config.endpoints[eng]
                try:
                    out = self.client.post_unit(eng, u, path)
                except FatalApiError as e:
                    # abortar TODO: no se registra como éxito; queda pendiente
                    self.alerts.dispatch("fatal", period=period,
                                         detail=sanitize_text(str(e)))
                    raise
                parsed = parse_engine_result(eng, out, period=measured_month)
                # Solo réplicas exitosas reciben modelo: una fallida no hereda el centinela.
                if eng == "chatgpt_search" and parsed.get("status") == "success":
                    info = modelos.get(u["country_iso"]) or {}
                    valor, fuente = resolve_modelo(parsed.get("provider_model"),
                                                   info.get("modelo"))
                    if valor:
                        parsed["modelo_detectado"] = valor
                        parsed["modelo_fuente"] = fuente
                    if info.get("modelo"):
                        parsed["modelo_centinela"] = info["modelo"]
                    if info.get("unrecognized_suffix"):
                        parsed["modelo_unrecognized_suffix"] = info["unrecognized_suffix"]
                status = parsed["status"]
                if status == "success":
                    self.checkpoint.record(period, unit_key(u), "success", parsed)
                    n_ok += 1
                elif status == "no_aio":
                    self.checkpoint.record(period, unit_key(u), "no_aio", parsed)
                    n_noaio += 1
                else:
                    st = "retryable_exhausted" if (out.error and out.error.retryable) else "error"
                    self.checkpoint.record(period, unit_key(u), st, parsed)
                    n_err += 1

            # Valores del proveedor desde TODO el checkpoint del país (solo
            # unidades ChatGPT TERMINAL_OK), como sequential.py: una reanudación
            # no debe sobrescribir fuente_modelo con un conjunto parcial o vacío.
            state = self.checkpoint.load(period)
            provider_by_iso = {}
            for cu in m.units:
                if cu.get("model_source") != "chatgpt_search":
                    continue
                crec = state.get(unit_key(cu)) or {}
                if crec.get("status") not in TERMINAL_OK:
                    continue
                vals = provider_by_iso.setdefault(cu["country_iso"], set())
                pv = normalize_provider_model((crec.get("payload") or {}).get("provider_model"))
                if pv:
                    vals.add(pv)
            for iso in sorted(modelos):
                if iso not in provider_by_iso:
                    # Sin unidades ChatGPT terminadas: no se toca fuente_modelo.
                    continue
                update_detected_provider(self.checkpoint.dir, period, iso,
                                         provider_by_iso[iso],
                                         (modelos.get(iso) or {}).get("modelo"))

            if n_err:
                self.alerts.dispatch(
                    "parcial", period=period, calls=len(pending), success=n_ok,
                    no_aio=n_noaio, error=n_err,
                    detail="corrida incompleta; se puede reanudar (los errores quedan pendientes)")

            return {"period": period, "calls": len(pending), "success": n_ok,
                    "no_aio": n_noaio, "error": n_err,
                    "preflight": report.summary()}

    # ── publicación (paso separado) ──────────────────────────────────────
    def publish(self, batch_id: str = None) -> dict:
        if self.db is None:
            raise RuntimeError("publish() requiere un cliente de DB")
        with SingleInstanceLock(self.lock_path):
            m = self._build_manifest()
            self._verify_catalog_hash(m)
            self._bind_manifest(m)
            return publish_gate(m.period, m, self.checkpoint, self.db,
                                batch_id=batch_id, notifier=self.notifier,
                                outbox=self.outbox)

    def flush_outbox(self) -> dict:
        """Reintenta alertas pendientes SIN reejecutar medición ni publicación."""
        if self.outbox is None:
            return {"sent": 0, "failed": 0, "remaining": 0, "skipped": "sin outbox"}
        if self.notifier is None:
            return {"sent": 0, "failed": 0, "remaining": len(self.outbox.pending()),
                    "skipped": "sin notificador"}
        return self.outbox.flush(self.notifier)


# ── CLI ───────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Golden Stack — runner seguro (fail-closed)")
    p.add_argument("--config", default=os.path.join(PROJECT_DIR, "config",
                                                    "golden_stack.monitor.json"))
    p.add_argument("--period", default=None, help="YYYY-MM (por defecto, mes actual UTC)")
    p.add_argument("--limit", type=int, default=0, help="limitar unidades (pruebas)")
    p.add_argument("--creds-file", default=os.path.join(PROJECT_DIR, "set-credenciales.txt"))
    p.add_argument("--private-config", default=None,
                   help="JSON privado con credenciales (recomendado)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--check-only", action="store_true",
                   help="[DEFECTO] valida config/catálogo y reporta; sin red ni escrituras")
    g.add_argument("--execute", action="store_true", help="ejecuta el batch (gasta créditos)")
    g.add_argument("--publish", action="store_true", help="publica tras 100% terminal")
    g.add_argument("--flush-outbox", action="store_true",
                   help="reintenta alertas pendientes (SIN reejecutar medición ni DB)")
    return p


def _build_notifier(cfg):
    if not cfg.notifications_enabled:
        return None
    url = cfg.resolve_webhook_url()
    if not url:
        raise NotificationError(
            "notifications.enabled=true pero no hay webhook_url utilizable")
    return GoogleChatNotifier(url, timeout=cfg.notify_timeout)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    try:
        cfg = load_config(args.config)
        if args.period:
            cfg.period = args.period
    except (ConfigError, FileNotFoundError) as e:
        print(f"ERROR de configuración: {e}", file=sys.stderr)
        return 2

    outbox = Outbox(os.path.join(cfg.checkpoint_dir, "outbox"))
    try:
        notifier = _build_notifier(cfg)
    except NotificationError as e:
        print(f"ERROR de notificación: {e}", file=sys.stderr)
        return 2

    if args.flush_outbox:
        runner = Runner(cfg, notifier=notifier, outbox=outbox)
        print(json.dumps(runner.flush_outbox(), ensure_ascii=False, indent=2))
        return 0

    if args.execute or args.publish:
        try:
            from .db_factory import required_credential_keys
            creds = load_credentials(env_file=args.creds_file,
                                     private_config=args.private_config,
                                     required=required_credential_keys())
        except CredentialError as e:
            print(f"ERROR de credenciales: {e}", file=sys.stderr)
            return 2
        client = DfsClient(creds["DATAFORSEO_LOGIN"], creds["DATAFORSEO_PASSWORD"],
                           cfg.base_url, timeout=(10, 180),
                           max_attempts=cfg.budget.max_attempts)
        from .db_factory import make_db_client
        db = make_db_client(creds, PROJECT_DIR)  # GS_DB_BACKEND=rest → HTTPS
    else:
        client = db = None

    runner = Runner(cfg, client=client, db=db, notifier=notifier, outbox=outbox)

    try:
        if args.execute:
            print(json.dumps(runner.execute(limit=args.limit), ensure_ascii=False, indent=2))
            return 0
        if args.publish:
            print(json.dumps(runner.publish(), ensure_ascii=False, indent=2))
            return 0
        # DEFECTO: check-only
        print(json.dumps(runner.check_only(), ensure_ascii=False, indent=2))
        return 0
    except FatalApiError as e:
        print(f"ABORTADO — error fatal DataForSEO: {e.dfs_error.summary()}", file=sys.stderr)
        return 3
    except LockBusy as e:
        print(f"ABORTADO — {e}", file=sys.stderr)
        return 4
    except (PreflightError, NotificationError) as e:
        print(f"ABORTADO — {sanitize_text(str(e))}", file=sys.stderr)
        return 5


if __name__ == "__main__":
    raise SystemExit(main())
