#!/usr/bin/env python3
"""Orquestador SECUENCIAL por país (MX→CO→DO→CR), fail-closed.

Política implementada (aprobada por el usuario):
  * Secuencial, NO simultáneo. Orden MX→CO→DO→CR (configurable como permutación).
  * Antes de CADA país: GET gratuito de saldo + presupuesto mensual restante.
    Si no alcanza → DETENER y alertar; no se salta de prioridad ni se repite un
    país ya publicado.
  * Publicar por país al finalizar y cumplir la cobertura autorizada por
    prompt/motor (estricta por defecto), con lote aislado y sin pisar históricos.
  * Tope de gasto acumulado durable: cada INTENTO se pre-carga en el ledger
    ANTES de la petición HTTP; los reintentos cuentan; un timeout es gasto
    incierto y NO se reembolsa (cuarentena).
  * Preflight SÓLO del país a ejecutar (no de los 4 por adelantado) y
    comprobación READ-ONLY de la DB antes de gastar.
  * Los `batch_id` se asignan y PERSISTEN antes de gastar.
  * El manifiesto (hash de catálogo) queda CONGELADO por periodo: una
    reanudación con otro catálogo se rechaza.

Garantías de honestidad:
  * Un timeout no permite garantizar que el proveedor NO haya facturado; el
    ledger mantiene la reserva y marca la unidad para cuarentena. La cota de
    gasto puede SOBREESTIMAR lo realmente cobrado (conservador).
  * `check_only` no hace red ni escribe; `prepare` sólo hace el GET gratuito.
  * Este módulo NO invoca la ruta pagada por sí solo: requiere `--run` explícito
    (y autorización externa).
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Dict, Optional

from .aio_citations import require_measured_period_month
from .api import parse_engine_result
from .batchid import BatchIdAllocator, make_batch_id
from .catalog import build_manifest, load_frozen, split_manifest
from .checkpoint import CheckpointStore
from .config import REQUIRED_ENGINES, DEFAULT_ORDER
from .errors import FatalApiError
from .ledger import BudgetExceeded, CostDeviation, SpendLedger
from .lock import SingleInstanceLock
from .modelo import (
    empty_modelo_warning, inspect_modelo_from_outcome, load_detected,
    load_detected_record, needs_detection, save_detected,
    sentinel_unit_from, sentinel_unit_key, unrecognized_suffix_warning,
    mismatch_modelo_warning, mixed_modelo_warning, modelos_coinciden,
    normalize_provider_model, resolve_modelo, update_detected_provider,
)
from .notify import AlertDispatcher
from .planner import pending_units, unit_key
from .preflight import PriceMismatch, reconcile_prices
from .publish import CountryPublishError, publish_country


log = logging.getLogger(__name__)


class SequentialError(RuntimeError):
    """Ejecución secuencial inválida (config/estado incompleto). Fail-closed."""


def _iso_now() -> datetime:
    return datetime.now(timezone.utc)


class SequentialOrchestrator:
    def __init__(self, config, *, client=None, db=None, checkpoint=None,
                 ledger=None, allocator=None, notifier=None, outbox=None,
                 catalog_rows=None, lock_path=None, clock=None, archive=None,
                 sleep=None, rng=None):
        self.config = config
        self.client = client
        self.db = db
        self.checkpoint = checkpoint or CheckpointStore(config.checkpoint_dir)
        self.ledger = ledger or SpendLedger(config.checkpoint_dir)
        self.allocator = allocator or BatchIdAllocator(
            os.path.join(config.checkpoint_dir, "batches.json"))
        self.notifier = notifier
        self.outbox = outbox
        self.catalog_rows = catalog_rows
        self.lock_path = lock_path or os.path.join(config.checkpoint_dir, "run.lock")
        self._clock = clock or _iso_now
        self.archive = archive
        import random
        import time as _time
        self._sleep = sleep or _time.sleep
        self._rng = rng or random.Random()

    # ── insumos ──────────────────────────────────────────────────────────
    def _period(self) -> str:
        return self.config.period or self._clock().strftime("%Y-%m")

    def _order(self) -> tuple:
        return tuple(self.config.order or DEFAULT_ORDER)

    # ── cadencia semanal / topes ─────────────────────────────────────────
    def _run_countries(self, period: str) -> tuple:
        """Países que se pueden medir en este periodo (semanal ⇒ sólo autorizados)."""
        from .periods import is_weekly
        order = self._order()
        if not is_weekly(period):
            return order
        allowed = tuple(getattr(self.config, 'weekly_countries', ('CO',)) or ())
        return tuple(c for c in order if c in allowed)

    def _budget_view(self, period: str) -> dict:
        """Tope del periodo + tope mensual AGREGADO (mensual + semanas del mes)."""
        from .periods import is_weekly, month_of
        b = self.config.budget
        monthly = b.monthly_spend_cap_usd
        weekly = getattr(b, 'weekly_spend_cap_usd', None)
        spent_period = self.ledger.spent(period)
        month = month_of(period)
        spent_month = self.ledger.spent_in_month(month, extra_periods=(period,))
        # Subtope mensual del semanal: por defecto agrega los 4 países; con
        # budget.weekly_monthly_cap_scope="weekly_countries" cuenta solo los
        # países semanales. Periodos MENSUALES siempre agregan todos.
        scope = getattr(b, 'weekly_monthly_cap_scope', 'all') or 'all'
        scoped = is_weekly(period) and scope == 'weekly_countries'
        scope_countries = tuple(getattr(self.config, 'weekly_countries', ('CO',)) or ())
        spent_month_cap = (self.ledger.spent_in_month_by_countries(
            month, scope_countries, extra_periods=(period,)) if scoped else spent_month)
        limits = []
        if monthly is not None:
            limits.append(monthly - spent_month_cap)
        if is_weekly(period):
            if weekly is not None:
                limits.append(weekly - spent_period)
        remaining = None if not limits else max(0.0, min(limits))
        mb = self.ledger.month_breakdown(month, extra_periods=(period,))
        return {"kind": "weekly" if is_weekly(period) else "monthly", "month": month,
                "month_confirmed_settled_usd": round(mb["confirmed_settled_usd"], 6),
                "month_open_reservations_usd": round(mb["open_reservations_usd"], 6),
                "month_reported_cost_known_usd": round(mb["reported_cost_known_usd"], 6),
                "month_by_period": {p: {k: round(v, 6) for k, v in d.items()}
                                    for p, d in mb["periods"].items()},
                "monthly_cap_usd": monthly, "weekly_cap_usd": weekly if is_weekly(period) else None,
                "spent_period_usd": round(spent_period, 6),
                "spent_month_aggregate_usd": round(spent_month, 6),
                "monthly_cap_scope": ("weekly_countries:" + ",".join(scope_countries)) if scoped else "all",
                "spent_month_for_cap_usd": round(spent_month_cap, 6),
                "remaining_usd": None if remaining is None else round(remaining, 6),
                "_remaining_raw": remaining, "_spent_period_raw": spent_period}

    def _reserve_cap(self, period: str) -> Optional[float]:
        """Cap a pasar a ledger.reserve (que compara contra spent(period))."""
        v = self._budget_view(period)
        if v["_remaining_raw"] is None:
            return None
        return v["_spent_period_raw"] + v["_remaining_raw"]

    def _require_caps(self, period: str) -> None:
        from .periods import is_weekly
        b = self.config.budget
        if b.monthly_spend_cap_usd is None:
            raise SequentialError(
                "config.budget.monthly_spend_cap_usd es obligatorio para una corrida "
                "secuencial real (tope acumulado durable) — fail-closed")
        if is_weekly(period) and getattr(b, 'weekly_spend_cap_usd', None) is None:
            raise SequentialError(
                "periodo semanal sin config.budget.weekly_spend_cap_usd — fail-closed")

    def _already_measured(self, period: str, country: str):
        """Guardia anti re-pago para semanas: ¿ya hay un batch del país en esa semana?

        1) estado local: publicación del periodo MENSUAL del mes con batch dentro
           de la semana; 2) DB (si soporta batches_in_range): batches del país
           con batch_date en la semana que NO asignó este periodo.
        Devuelve lista de batch_id encontrados (vacía ⇒ se puede medir).
        """
        from .periods import is_weekly, week_range, month_of
        from .batchid import parse_batch_id, is_valid_batch_id
        if not is_weekly(period) or getattr(self.config, 'allow_existing_week_batch', False):
            return []
        monday, sunday = week_range(period)
        own = self.allocator.get(period, country) if self.allocator else None
        found = []
        pub = self.checkpoint.get_country_publication(month_of(period), country) or {}
        bid = pub.get('batch_id')
        if is_valid_batch_id(bid) and monday <= parse_batch_id(bid).date() <= sunday:
            found.append(bid)
        fn = getattr(self.db, 'batches_in_range', None) if self.db is not None else None
        if fn is not None:
            for b in fn(country, monday, sunday) or []:
                if b != own and b not in found:
                    found.append(b)
        return found

    def _catalog_rows(self):
        if self.catalog_rows is not None:
            return self.catalog_rows
        rows, _ = load_frozen(self.config.catalog_path)
        return rows

    def _build_manifest(self):
        manifest = build_manifest(
            self._catalog_rows(), countries=self.config.countries,
            priority=self.config.priority, engines=REQUIRED_ENGINES,
            period=self._period())
        from .prompt_correction import configured_correction
        manifest,self.checkpoint = configured_correction(self.config,manifest,self.checkpoint)
        return manifest

    def _verify_catalog_hash(self, manifest) -> None:
        expected = self.config.catalog_hash
        if expected and manifest.catalog_hash != expected:
            raise SequentialError(
                f"hash de catálogo no coincide: config={expected} "
                f"real={manifest.catalog_hash} — snapshot distinto, sin fallback")

    @staticmethod
    def _calls_by_endpoint(units) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for u in units:
            out[u["model_source"]] = out.get(u["model_source"], 0) + 1
        return out

    def _upper_bound(self, calls):
        budget = self.config.budget
        gate_attempts = getattr(budget, 'gate_attempts', None) or budget.max_attempts
        return sum(count * gate_attempts * max(
            budget.price_per_call_usd[engine] * budget.retry_cost_modifier,
            self.ledger.reviewed_reservation_floor(self._period(), engine))
            for engine, count in calls.items())

    def _required_balance(self, calls):
        budget = self.config.budget
        return max(self._upper_bound(calls) + budget.reserve_usd,
                   budget.min_balance_required_usd)

    def _modelo_detection_enabled(self) -> bool:
        """Las recuperaciones puntuales no preguntan el modelo (sin llamadas fuera de la lista autorizada ni backfill)."""
        return True

    def _sentinel_cost(self) -> float:
        """Costo de UN intento del centinela de modelo (no se reintenta)."""
        budget = self.config.budget
        engine = "chatgpt_search"
        return max(budget.price_per_call_usd[engine] * budget.retry_cost_modifier,
                   self.ledger.reviewed_reservation_floor(self._period(), engine))

    def _bounds_for_units(self, period: str, units):
        """Tope y saldo requerido, incluyendo el centinela si aún no se preguntó."""
        calls = self._calls_by_endpoint(units)
        extra = (self._sentinel_cost()
                 if self._modelo_detection_enabled()
                    and needs_detection(self.checkpoint.dir, period, units)
                 else 0.0)
        ub = self._upper_bound(calls) + extra
        budget = self.config.budget
        need = max(ub + budget.reserve_usd, budget.min_balance_required_usd)
        return calls, ub, need

    def _alerts(self) -> AlertDispatcher:
        return AlertDispatcher(self.notifier, self.outbox)

    # ── check-only (SIN red, SIN escrituras) ─────────────────────────────
    def check_only(self) -> dict:
        manifest = self._build_manifest()
        self._verify_catalog_hash(manifest)
        order = self._order()
        parts = split_manifest(manifest, order)      # valida ausentes/duplicados
        period = manifest.period
        cap = self.config.budget.monthly_spend_cap_usd
        countries = {}
        total_units = 0
        for iso in self._run_countries(period):
            units = parts[iso]
            total_units += len(units)
            pending = pending_units(units, self.checkpoint, period)
            from .input_contracts import validate_units
            input_report = validate_units(pending)
            calls, ub, need = self._bounds_for_units(period, pending)
            countries[iso] = {
                "units": len(units),
                "pending": len(pending),
                "input_contracts": input_report,
                "inputs_ok": input_report['ok'],
                "calls_by_endpoint": calls,
                "upper_bound_usd": round(ub, 6),
                "required_balance_usd": round(need, 6),
                "published": self.checkpoint.is_country_published(period, iso),
                "already_measured_week": self._already_measured(period, iso),
            }
        return {
            "mode": "check-only",
            "period": period,
            "order": list(order),
            "catalog_hash": manifest.catalog_hash,
            "units_total": total_units,
            "countries": countries,
            "spent_usd": round(self.ledger.spent(period), 6),
            "cap_usd": cap,
            "budget": {k: v for k, v in self._budget_view(period).items() if not k.startswith('_')},
            "run_countries": list(self._run_countries(period)),
            "published": self.checkpoint.published_countries(period),
            "next_steps": [
                "revisar catálogo congelado y hash",
                "python -m gs_automation.sequential_cli --config <cfg> --prepare "
                "(GET gratuito de saldo/precios; sin escrituras)",
                "python -m gs_automation.sequential_cli --config <cfg> --run "
                "(PAGADO; requiere autorización explícita)",
            ],
        }

    # ── preparación (sólo GET gratuito; sin escrituras) ──────────────────
    def prepare(self) -> dict:
        if self.client is None:
            raise SequentialError("prepare() requiere un cliente")
        manifest = self._build_manifest()
        self._verify_catalog_hash(manifest)
        parts = split_manifest(manifest, self._order())
        period = manifest.period
        ud = self.client.get_user_data()             # GRATUITO
        reconciliation = reconcile_prices(ud, self.config)   # PriceMismatch ⇒ aborta
        balance = ud.get("balance")
        if balance is None:
            raise SequentialError("saldo desconocido (user_data.balance ausente)")
        cap = self.config.budget.monthly_spend_cap_usd
        bview = self._budget_view(period)
        remaining = bview["_remaining_raw"]
        plan = {}
        for iso in self._run_countries(period):
            pending = pending_units(parts[iso], self.checkpoint, period)
            from .input_contracts import validate_units
            input_report = validate_units(pending)
            calls, ub, need = self._bounds_for_units(period, pending)
            existing = self._already_measured(period, iso)
            plan[iso] = {
                "already_measured_week": existing,
                "would_skip": bool(existing),
                "pending": len(pending),
                "input_contracts": input_report,
                "inputs_ok": input_report['ok'],
                "upper_bound_usd": round(ub, 6),
                "required_balance_usd": round(need, 6),
                "balance_ok": float(balance) >= need,
                "budget_ok": (remaining is None) or (remaining + 1e-12 >= ub),
                "collection_preflight_ok": input_report['ok'] and float(balance) >= need
                    and ((remaining is None) or (remaining + 1e-12 >= ub)),
            }
        return {"mode": "prepare", "period": period, "balance_usd": float(balance),
                "cap_usd": cap, "spent_usd": self.ledger.spent(period),
                "remaining_usd": remaining, "prices": reconciliation,
                "budget": {k: v for k, v in bview.items() if not k.startswith('_')},
                "countries": plan}

    # ── ejecución real (secuencial; PAGADA) ──────────────────────────────
    def run(self, *, run_ts: Optional[datetime] = None, do_publish: bool = True,
            stop_after_country: Optional[str] = None,
            resume_error_pause: Optional[str] = None) -> dict:
        if self.client is None:
            raise SequentialError("run() requiere un cliente")
        from .api import DfsClient
        if isinstance(self.client, DfsClient) and self.client.max_attempts != 1:
            raise SequentialError('El ledger exige max_attempts=1 en el adaptador; reintentos internos prohibidos')
        if self.allocator is None:
            raise SequentialError("run() requiere un asignador de batch_id")

        if stop_after_country is not None and stop_after_country not in self._order():
            raise SequentialError('El límite de país no pertenece al alcance autorizado')
        # Antes del lock, de reservar presupuesto o de llamar a DataForSEO.
        measured_month = require_measured_period_month(self._period())
        with SingleInstanceLock(self.lock_path):
            result = self._run_locked(run_ts=run_ts, do_publish=do_publish,
                                      stop_after_country=stop_after_country,
                                      resume_error_pause=resume_error_pause)
        # Fuera del lock: apply_settlement re-adquiere run.lock por su cuenta.
        return self._auto_settle(result)

    def _auto_settle(self, result: dict) -> dict:
        """Liquida reservas de países SEMANALES recién publicados (auditable)."""
        from .periods import is_weekly
        period = result.get("period")
        if (not getattr(self.config.budget, "auto_settle_after_publish", False)
                or not is_weekly(period or "")):
            return result
        reviews = (self.config.budget.settlement_reviews_dir or
                   os.path.join(os.path.dirname(os.path.abspath(self.config.checkpoint_dir)),
                                "settlement_reviews"))
        from .settlement_review import settle
        out = {}
        for c in result.get("countries", []):
            if c.get("status") != "published":
                continue
            country = c["country"]
            try:
                rec = settle(self.config.checkpoint_dir, period, country, reviews,
                             reason=(f"Auto-liquidación tras publicar {period}-{country} "
                                     f"(batch {c.get('batch_id')}); política aprobada por Joan "
                                     "2026-11-18: liberar reserva − costo confirmado con evidencia"))
                out[country] = {k: rec.get(k) for k in ("applied", "released_usd", "budget_before_usd",
                                                        "budget_after_usd", "protected_attempts",
                                                        "review_dir", "reason")}
            except Exception as exc:      # nunca rompe la corrida ya publicada
                from .sanitize import sanitize_text
                out[country] = {"applied": False, "error": sanitize_text(str(exc), max_len=300)}
        result = dict(result, settlement=out)
        result["spent_usd"] = self.ledger.spent(period)
        return result

    def _run_locked(self, *, run_ts=None, do_publish=True, stop_after_country=None,
                    resume_error_pause=None) -> dict:
        manifest = self._build_manifest()
        self._verify_catalog_hash(manifest)
        period = manifest.period
        # Ya se validó en run() antes del lock; se recalcula el mes para pasarlo
        # a parse_engine_result (YYYY-MM, también si el periodo es YYYY-Www).
        measured_month = require_measured_period_month(period)
        order = self._order()
        parts = split_manifest(manifest, order)      # ANTES de fijar/consumir
        alerts = self._alerts()

        # Congela el manifiesto EXACTO del periodo (rechaza otro catálogo al reanudar).
        self.checkpoint.assert_manifest(
            period, manifest.catalog_hash, {"units": len(manifest.units)})

        if self.checkpoint.is_published(period):
            if resume_error_pause is not None:
                raise SequentialError('No active error pause to authorize')
            return {"period": period, "already_published": True, "calls": 0,
                    "halted": False, "countries": []}

        run_dt = run_ts or self._clock()
        cycle = make_batch_id(run_dt)
        self.checkpoint.set_run_identity(period, run_dt.isoformat(), cycle)

        self._require_caps(period)
        cap = self.config.budget.monthly_spend_cap_usd

        results = []
        allowed = self._run_countries(period)
        if not allowed:
            raise SequentialError('Ningún país autorizado para este periodo semanal')
        if stop_after_country is not None and stop_after_country not in allowed:
            raise SequentialError('El límite de país no está autorizado para este periodo')
        run_order = order if stop_after_country is None else order[:order.index(stop_after_country) + 1]
        run_order = tuple(c for c in run_order if c in allowed)
        from .error_protocol import ErrorProtocol
        protocols = {country:ErrorProtocol(self.config.checkpoint_dir, period, country,
                         **self.config.error_protocol_by_country.get(country, {}))
                     for country in run_order}
        if resume_error_pause is not None:
            first = next((c for c in run_order if not self.checkpoint.is_country_published(period, c)), None)
            if first is None or not protocols[first].pause:
                raise SequentialError('No active pause at the first unpublished country')
            protocol = protocols[first]
            engine = protocol.pause['engine']
            limits = {unit_key(u):self.ledger.attempts(period, unit_key(u)) + self.config.budget.max_attempts
                      for u in pending_units(parts[first], self.checkpoint, period)
                      if u['model_source'] == engine}
            protocol.authorize_resume(resume_error_pause, limits, self._clock().isoformat())
        for country in run_order:
            idx = order.index(country)
            if self.checkpoint.is_country_published(period, country):
                results.append({"country": country, "status": "skipped_published",
                                "batch_id": None, "calls": 0})
                continue

            units = parts[country]
            protocol = protocols[country]
            existing = self._already_measured(period, country)
            if existing:
                results.append({"country": country, "status": "skipped_already_measured_week",
                                "batch_id": None, "calls": 0, "existing_batches": existing})
                alerts.dispatch("semana_ya_medida", period=period, country=country,
                                detail=f"batch existente en la semana: {existing}; no se paga de nuevo")
                continue
            if self.ledger.evidence_failures(period):
                return self._halted(results, period, country, 'archive_error',
                                    order, idx, alerts, cap, parts)
            if self.ledger.cost_deviations(period):
                return self._halted(results, period, country, 'cost_deviation',
                                    order, idx, alerts, cap, parts)
            if protocol.pause:
                return self._halted(results, period, country, 'error_protocol',
                                    order, idx, alerts, cap, parts)
            pending = pending_units(units, self.checkpoint, period)
            from .input_contracts import require_valid_units
            require_valid_units(pending)
            calls, ub, required = self._bounds_for_units(period, pending)
            remaining = self._budget_view(period)["_remaining_raw"]

            # ── Gates de saldo/presupuesto ANTES de gastar en este país ──
            if pending:
                ud = self.client.get_user_data()          # GRATUITO por país
                try:
                    reconciliation = reconcile_prices(ud, self.config)
                except PriceMismatch as e:
                    alerts.dispatch("precio_discrepante", period=period,
                                    country=country, detail=str(e))
                    return self._halted(results, period, country, "price_mismatch",
                                        order, idx, alerts, cap, parts)
                balance = ud.get("balance")
                if balance is None:
                    alerts.dispatch("saldo_desconocido", period=period, country=country)
                    return self._halted(results, period, country, "unknown_balance",
                                        order, idx, alerts, cap, parts)
                if float(balance) < required:
                    self._notify_blocked(alerts, period, country, required,
                                         balance, "bloqueado_saldo", order, idx, parts)
                    return self._halted(results, period, country, "blocked_balance",
                                        order, idx, alerts, cap, parts)
                if remaining + 1e-12 < ub:
                    self._notify_blocked(alerts, period, country, ub, balance,
                                         "bloqueado_presupuesto", order, idx, parts)
                    return self._halted(results, period, country, "blocked_budget",
                                        order, idx, alerts, cap, parts)

                # ── Comprobación READ-ONLY de la DB ANTES de gastar ──────
                if self.db is not None and hasattr(self.db, "readiness_precheck"):
                    # Validation-only rows: not observations and never published.
                    preview = [{"batch_id": make_batch_id(run_dt),
                                "prompt_id": u["prompt_id"],
                                "model_source": u["model_source"],
                                "country_id": u["country_iso"],
                                "replicate_id": u["replicate_id"],
                                "product_category": u.get("product_category", ""),
                                "funnel_stage": u.get("funnel_stage", ""),
                                "source_producto_raw": u.get("source_producto_raw", ""),
                                "prompt_text": u.get("prompt_text", ""),
                                "status": "validation_only", "raw_response_text": "",
                                "raw_citations_json": "[]"} for u in pending]
                    rd = self.db.readiness_precheck(preview)
                    if isinstance(rd, dict) and rd.get("ready") is False:
                        alerts.dispatch("db_no_lista", period=period, country=country,
                                        detail=str(rd.get("missing_columns")))
                        return self._halted(results, period, country, "db_not_ready",
                                            order, idx, alerts, cap, parts)

            # ── Asigna y PERSISTE el batch_id ANTES de gastar ────────────
            batch_id = self.allocator.allocate(period, country, run_dt)

            outcome = self._execute_country(country, pending, period, cycle,
                                            run_dt, cap, alerts, parts, order, idx, protocol)
            if outcome["halt"]:
                results.append(outcome["result"])
                return self._halted(results, period, country, outcome["reason"],
                                    order, idx, alerts, cap, parts)

            # ── Publicación aislada bajo la cobertura autorizada ─────────
            pub = None
            if do_publish and outcome['result']['coverage']['accepted']:
                try:
                    pub = publish_country(period, country, _CountryManifest(
                        manifest, units), self.checkpoint, self.db, batch_id,
                        allocator=self.allocator, notifier=self.notifier,
                        outbox=self.outbox, run_ts=run_dt.isoformat(),
                        minimum_valid_replicates=self.config.minimum_valid_replicates_by_country.get(country))
                except CountryPublishError as e:
                    alerts.dispatch("publicacion_bloqueada", period=period,
                                    country=country, detail=str(e))
                    res = dict(outcome["result"])
                    res["status"] = "publish_blocked"
                    results.append(res)
                    return self._halted(results, period, country, "publish_blocked",
                                        order, idx, alerts, cap, parts)

            res = dict(outcome["result"])
            res["batch_id"] = batch_id
            res["status"] = "published" if pub else "measured_not_published"
            res["publication"] = pub
            results.append(res)

            if not outcome['result']['coverage']['accepted']:
                # No debería ocurrir aquí (halt previno), pero fail-closed.
                return self._halted(results, period, country, "incomplete",
                                    order, idx, alerts, cap, parts)

        sequence_complete = (set(run_order) == set(allowed)) if len(allowed) != len(order) \
            else len(run_order) == len(order)
        alerts.dispatch("secuencia_completa" if sequence_complete else "alcance_autorizado_completo",
                        period=period, countries=list(run_order),
                        detail="Sin autorización para continuar a otros países" if not sequence_complete else "",
                        spent=self.ledger.spent(period), cap=cap)
        return {
            "period": period, "order": list(order), "run_ts": run_dt.isoformat(),
            "cycle": cycle, "halted": False, "countries": results,
            "published": self.checkpoint.published_countries(period),
            "sequence_complete": sequence_complete,
            "stop_after_country": stop_after_country,
            "spent_usd": self.ledger.spent(period), "cap_usd": cap,
        }

    def _backoff_delay(self, round_no: int) -> float:
        """Espera exponencial acotada entre rondas de reintento (segundos)."""
        b = self.config.budget
        base = float(getattr(b, 'backoff_base_seconds', 0.0) or 0.0)
        if base <= 0:
            return 0.0
        delay = base * (float(b.backoff_factor) ** max(0, round_no - 1))
        cap_s = float(getattr(b, 'backoff_max_seconds', 0.0) or 0.0)
        if cap_s > 0:
            delay = min(delay, cap_s)
        jitter = float(getattr(b, 'backoff_jitter', 0.0) or 0.0)
        if jitter > 0:
            delay *= 1.0 + self._rng.uniform(-jitter, jitter)
        return max(0.0, delay)

    def _close_interrupted_attempts(self, period) -> list:
        """Cierra en el ledger los intentos reservados sin desenlace (proceso muerto).

        Honestidad de costo: NO se reembolsa (el proveedor pudo cobrar); se marca
        `timeout_unknown` (cuarentena) para que la reanudación cuente ese intento
        contra el límite y el tope, sin repetirlo a ciegas ni duplicar gasto.
        """
        closed = []
        for unit_key_, attempt in self.ledger.dangling_attempts(period):
            if '__modelo_detectado__' in unit_key_:
                continue
            self.ledger.record_outcome(
                period, unit_key_, attempt, 'timeout_unknown', now=self._clock(),
                receipt={'message': 'interrupted: proceso terminado a mitad de la consulta; '
                                    'costo incierto, reserva conservada',
                         'http_code': None, 'task_status_code': None,
                         'provider_task_id': None, 'reported_cost_usd': None})
            closed.append((unit_key_, attempt))
        return closed

    def _execute_country(self, country, pending, period, cycle, run_dt, cap,
                         alerts, parts, order, idx, protocol) -> dict:
        """Ejecuta las unidades pendientes de un país con ledger por intento."""
        budget = self.config.budget
        max_attempts = budget.max_attempts
        n_ok = n_noaio = n_err = 0
        fatal = None
        cap_hit = False
        cost_hit = False
        archive_hit = False
        error_pause = None
        from .error_protocol import attempt_receipt
        from .response_archive import ResponseArchiveError

        from .progress import ProgressReporter
        from .checkpoint import TERMINAL_OK
        saved = self.checkpoint.load(period)
        valid_keys = {unit_key(u) for u in parts[country]
                      if (saved.get(unit_key(u)) or {}).get('status') in TERMINAL_OK}
        progress = ProgressReporter(country, len(parts[country]))
        progress.update(len(valid_keys))

        detection = self._ensure_modelo_detectado(country, pending, period, cap, alerts)
        modelo = detection.get("modelo")
        if detection["halt"]:
            reason = detection["reason"]
            if reason == "blocked_budget":
                cap_hit = True
            elif reason == "cost_deviation":
                cost_hit = True
            elif reason == "fatal":
                fatal = detection.get("fatal")
            elif reason == "archive_error":
                archive_hit = True
            pending = []

        interrupted = self._close_interrupted_attempts(period) if pending else []
        stats = {'attempts': 0, 'retries': 0, 'rounds': 1, 'backoff_waited_s': 0.0,
                 'interrupted_attempts_closed': len(interrupted)}
        queue = list(pending)
        while queue:
          deferred = []
          for u in queue:
            engine = u["model_source"]
            key = unit_key(u)
            defer = False
            unit_cost = max(budget.price_per_call_usd[engine] * budget.retry_cost_modifier,
                            self.ledger.reviewed_reservation_floor(period, engine))
            attempt = self.ledger.attempts(period, key)
            parsed = None
            while attempt < protocol.attempt_limit(key, max_attempts):
                attempt_started = self._clock()
                try:
                    self.ledger.reserve(period, key, country, engine, unit_cost,
                                        attempt + 1, cap=self._reserve_cap(period),
                                        now=attempt_started)
                except CostDeviation:
                    cost_hit = True
                    break
                except BudgetExceeded:
                    cap_hit = True
                    break
                stats['attempts'] += 1
                if attempt > 0:
                    stats['retries'] += 1
                try:
                    out = self.client.post_unit(engine, u, self.config.endpoints[engine])
                except FatalApiError as e:
                    fatal = e
                    out = e.outcome
                    if out is None:  # Legacy client doubles have no provider body.
                        self.ledger.record_outcome(period, key, attempt + 1, 'fatal', now=self._clock())
                        break
                try:
                    receipt = self._capture_receipt(out, period, key, attempt + 1,
                                                    country, engine, attempt_started)
                except (ResponseArchiveError, OSError):
                    receipt = dict(attempt_receipt(out), archive_error=True,
                                   started_at=attempt_started.isoformat())
                    self.ledger.record_outcome(period, key, attempt + 1, 'evidence_error',
                                               now=self._clock(), receipt=receipt)
                    archive_hit = True
                    break
                if fatal is not None:
                    self.ledger.record_outcome(period, key, attempt + 1, 'fatal',
                                               now=self._clock(), receipt=receipt)
                    break
                parsed = parse_engine_result(engine, out, period=require_measured_period_month(period))
                parsed['receipt'] = receipt
                if receipt.get('archive_reference'):
                    parsed['archive_reference'] = receipt['archive_reference']
                    parsed['extractor_version'] = receipt['extractor_version']
                status = parsed["status"]
                if status in ("success", "no_aio"):
                    self.ledger.record_outcome(period, key, attempt + 1, status,
                                               now=self._clock(), receipt=receipt)
                    break
                retryable = bool(out.error and out.error.retryable)
                unknown = bool(out.error and out.error.retryable
                               and out.error.http_code is None)
                self.ledger.record_outcome(
                    period, key, attempt + 1,
                    "timeout_unknown" if unknown else
                    ("retryable" if retryable else "error"), now=self._clock(), receipt=receipt)
                error_pause = protocol.record(engine, True,
                    dict(receipt, unit_key=key, attempt=attempt + 1), self._clock().isoformat())
                if self.ledger.cost_deviations(period):
                    cost_hit = True
                    break
                if error_pause:
                    break
                if not retryable:
                    break
                attempt += 1
                if attempt < protocol.attempt_limit(key, max_attempts):
                    # Reintento DIFERIDO a la siguiente ronda (con espera exponencial):
                    # no se martilla al proveedor con un error 5xx transitorio.
                    defer = True
                    break

            if archive_hit or cost_hit or error_pause:
                break
            if cap_hit:
                alerts.dispatch("tope_alcanzado", period=period, country=country,
                                spent=self.ledger.spent(period), cap=cap)
                break
            if fatal is not None:
                alerts.dispatch("fatal", period=period, country=country,
                                detail=fatal.dfs_error.summary())
                break

            if defer:
                deferred.append(u)
                continue

            if parsed is None or parsed["status"] not in ("success", "no_aio"):
                n_err += 1
                continue

            status = parsed["status"]
            # Solo réplicas exitosas reciben modelo: una fallida no hereda el centinela.
            if engine == "chatgpt_search" and status == "success":
                valor, fuente = resolve_modelo(parsed.get("provider_model"), modelo)
                if valor:
                    parsed["modelo_detectado"] = valor
                    parsed["modelo_fuente"] = fuente
                if modelo:
                    parsed["modelo_centinela"] = modelo
                suffix = detection.get("unrecognized_suffix")
                if suffix:
                    parsed["modelo_unrecognized_suffix"] = suffix
            self.checkpoint.record(period, key, status, parsed, country=country,
                                   run_ts=run_dt.isoformat(), cycle=cycle)
            valid_keys.add(key)
            progress.update(len(valid_keys))
            error_pause = protocol.record(engine, False, dict(receipt, unit_key=key, attempt=attempt + 1),
                            self._clock().isoformat())
            if status == "success":
                n_ok += 1
            else:
                n_noaio += 1
            if self.ledger.cost_deviations(period):
                cost_hit = True
                break
            if error_pause:
                break

          if archive_hit or cost_hit or error_pause or cap_hit or fatal is not None:
              break
          if deferred:
              stats['rounds'] += 1
              delay = self._backoff_delay(stats['rounds'] - 1)
              progress.emit(f'{country} | {len(deferred)} réplicas con error transitorio; '
                            f'ronda {stats["rounds"]} tras espera de {delay:.0f}s')
              stats['backoff_waited_s'] += delay
              if delay > 0:
                  self._sleep(delay)
          queue = deferred

        # Cobertura terminal del país con lo registrado (incluye intentos previos).
        from .checkpoint import TERMINAL_OK
        state = self.checkpoint.load(period)
        missing = [unit_key(u) for u in parts[country]
                   if (state.get(unit_key(u)) or {}).get("status") not in TERMINAL_OK]

        result = {"country": country, "calls": len(pending), "success": n_ok,
                  "no_aio": n_noaio, "error": n_err, "missing": missing,
                  "attempts": stats['attempts'], "retries": stats['retries'],
                  "retry_rounds": stats['rounds'] - 1,
                  "backoff_waited_s": round(stats['backoff_waited_s'], 1),
                  "interrupted_attempts_closed": stats['interrupted_attempts_closed']}
        from .coverage import replica_coverage
        coverage = replica_coverage(parts[country], state,
            self.config.minimum_valid_replicates_by_country.get(country))
        warnings = []
        provider_values = set()
        for cu in parts[country]:
            if cu.get("model_source") != "chatgpt_search":
                continue
            crec = state.get(unit_key(cu)) or {}
            if crec.get("status") not in TERMINAL_OK:
                continue
            pv = normalize_provider_model((crec.get("payload") or {}).get("provider_model"))
            if pv:
                provider_values.add(pv)
        if detection.get("attempted") and not modelo and not provider_values:
            warnings.append(empty_modelo_warning(country))
        if len(provider_values) > 1:
            warnings.append(mixed_modelo_warning(country, provider_values))
        for pv in sorted(provider_values):
            if not modelos_coinciden(pv, modelo):
                warnings.append(mismatch_modelo_warning(country, pv, modelo))
        suffix = detection.get("unrecognized_suffix")
        if suffix:
            warnings.append(unrecognized_suffix_warning(country, suffix))
        coverage["warnings"] = warnings
        result["coverage"] = coverage
        result["modelo_detectado"] = (next(iter(provider_values))
                                      if len(provider_values) == 1 else
                                      (None if provider_values else modelo))
        result["modelo_centinela"] = modelo
        if any(cu.get("model_source") == "chatgpt_search" for cu in parts[country]):
            update_detected_provider(self.checkpoint.dir, period, country,
                                     provider_values, modelo)
        result["modelo_detectado_warnings"] = warnings
        for warning in warnings:
            log.warning(warning)
            progress.emit(warning)

        if archive_hit:
            alerts.dispatch('pausa_archivo', period=period, country=country,
                            detail='No se pudo conservar una respuesta; recuperación manual requerida. No se continúa ni publica.')
            return {'halt':True, 'reason':'archive_error', 'result':result}
        if cost_hit:
            result['cost_deviations'] = self.ledger.cost_deviations(period)
            alerts.dispatch('pausa_costos', period=period, country=country,
                            spent=self.ledger.spent(period), cap=cap,
                            detail='Cargo superior a la reserva; revisión humana requerida antes de continuar o publicar.')
            return {'halt':True, 'reason':'cost_deviation', 'result':result}
        if error_pause:
            diagnostic = protocol.diagnose(self.client, self._clock())
            alerts.dispatch('pausa_errores', period=period, country=country,
                spent=self.ledger.spent(period), cap=cap,
                valid=len(valid_keys), total=len(parts[country]),
                diagnostic=diagnostic['status'], **protocol.summary(),
                detail=f"{error_pause['reason']}. Costo confirmado solo de intentos observados; reserva acumulada en spent. Reanudación autorizada requerida.")
            result['pause'] = error_pause
            return {'halt':True, 'reason':'error_protocol', 'result':result}
        if cap_hit:
            return {"halt": True, "reason": "blocked_budget", "result": result}
        if fatal is not None:
            return {"halt": True, "reason": "fatal", "result": result}
        if not coverage['accepted']:
            return {"halt": True, "reason": "incomplete", "result": result}
        return {"halt": False, "reason": None, "result": result}

    def _ensure_modelo_detectado(self, country, pending, period, cap, alerts) -> dict:
        """Una pregunta ChatGPT por país y periodo. No rompe la corrida si falla."""
        empty = {"modelo": None, "halt": False, "reason": None, "attempted": False,
                 "unrecognized_suffix": None, "raw_excerpt": ""}

        if not self._modelo_detection_enabled():
            rec = load_detected_record(self.checkpoint.dir, period, country)
            if rec is None:
                return dict(empty)
            return {"modelo": rec.get("modelo"), "halt": False, "reason": None,
                    "attempted": False, "unrecognized_suffix": rec.get("unrecognized_suffix"),
                    "raw_excerpt": rec.get("raw_excerpt") or ""}

        chatgpt = [u for u in pending if u.get("model_source") == "chatgpt_search"]
        if not chatgpt:
            return dict(empty)

        rec = load_detected_record(self.checkpoint.dir, period, country)
        if rec is not None:
            return {"modelo": rec.get("modelo"), "halt": False, "reason": None,
                    "attempted": True, "unrecognized_suffix": rec.get("unrecognized_suffix"),
                    "raw_excerpt": rec.get("raw_excerpt") or ""}

        key = sentinel_unit_key(period, country)
        if self.ledger.reservation_without_outcome(period, key):
            log.warning("detectar_modelo: %s/%s ya tenía reserva sin resultado; se deja NULL",
                        period, country)
            save_detected(self.checkpoint.dir, period, country, None)
            return {"modelo": None, "halt": False, "reason": None, "attempted": True,
                    "unrecognized_suffix": None, "raw_excerpt": ""}

        attempt_no = self.ledger.attempts(period, key) + 1
        cost = self._sentinel_cost()
        started = self._clock()
        try:
            self.ledger.reserve(period, key, country, "chatgpt_search", cost, attempt_no,
                                cap=self._reserve_cap(period), now=started)
        except CostDeviation:
            return {**empty, "halt": True, "reason": "cost_deviation"}
        except BudgetExceeded:
            alerts.dispatch("tope_alcanzado", period=period, country=country,
                            spent=self.ledger.spent(period), cap=cap)
            return {**empty, "halt": True, "reason": "blocked_budget"}

        path = self.config.endpoints["chatgpt_search"]
        out = None
        fatal = None
        try:
            out = self.client.post_unit("chatgpt_search", sentinel_unit_from(chatgpt[0]), path)
        except FatalApiError as e:
            fatal = e
            out = e.outcome
            if out is None:
                self.ledger.record_outcome(period, key, attempt_no, "fatal", now=self._clock())
                # 401/402 sin cuerpo cobrable: no se guarda, la reanudación vuelve a preguntar.
                alerts.dispatch("fatal", period=period, country=country,
                                detail=e.dfs_error.summary())
                return {**empty, "halt": True, "reason": "fatal", "fatal": e}
        except Exception as exc:
            log.warning("detectar_modelo: error inesperado en %s: %s", country, exc)
            self.ledger.record_outcome(period, key, attempt_no, "error", now=self._clock())
            save_detected(self.checkpoint.dir, period, country, None)
            return {**empty, "attempted": True}

        from .response_archive import ResponseArchiveError
        try:
            receipt = self._capture_receipt(out, period, key, attempt_no, country,
                                            "chatgpt_search", started)
        except (ResponseArchiveError, OSError):
            receipt = {"archive_error": True, "started_at": started.isoformat()}
            self.ledger.record_outcome(period, key, attempt_no, "evidence_error",
                                       now=self._clock(), receipt=receipt)
            return {**empty, "halt": True, "reason": "archive_error"}

        if fatal is not None:
            self.ledger.record_outcome(period, key, attempt_no, "fatal",
                                       now=self._clock(), receipt=receipt)
            # Fatal con o sin costo: no se cierra el centinela; se podrá preguntar de nuevo.
            alerts.dispatch("fatal", period=period, country=country,
                            detail=fatal.dfs_error.summary())
            return {**empty, "halt": True, "reason": "fatal", "fatal": fatal}

        info = inspect_modelo_from_outcome(out)
        modelo = info.get("modelo")
        suffix = info.get("unrecognized_suffix")
        excerpt = info.get("raw_excerpt") or ""
        outcome = "success" if modelo else "error"
        self.ledger.record_outcome(period, key, attempt_no, outcome, now=self._clock(),
                                   receipt=receipt)
        save_detected(self.checkpoint.dir, period, country, modelo,
                      raw_text=excerpt, unrecognized_suffix=suffix)
        if modelo:
            log.info("modelo detectado en %s: %s", country, modelo)
        else:
            log.warning("modelo detectado en %s: NULL (la corrida continúa)", country)
        return {"modelo": modelo, "halt": False, "reason": None, "attempted": True,
                "unrecognized_suffix": suffix, "raw_excerpt": excerpt}

    def _capture_receipt(self, out, period, key, attempt, country, engine, started):
        from .error_protocol import attempt_receipt
        from .response_archive import ResponseArchive
        from update_db import BRAND_EXTRACTOR_VERSION
        receipt = attempt_receipt(out)
        receipt['started_at'] = started.isoformat()
        body = getattr(out, 'response_text', None)
        if body is not None:
            if self.archive is None:
                self.archive = ResponseArchive(os.path.join(self.config.checkpoint_dir, 'responses'))
            receipt['archive_reference'] = self.archive.write(
                period, key, attempt, country=country, engine=engine,
                response_text=body, receipt=receipt, extractor_version=BRAND_EXTRACTOR_VERSION)
            receipt['extractor_version'] = BRAND_EXTRACTOR_VERSION
        return receipt

    # ── utilidades de parada/aviso ───────────────────────────────────────
    def _next_unpublished(self, order, idx, period):
        for iso in order[idx + 1:]:
            if not self.checkpoint.is_country_published(period, iso):
                return iso
        return None

    def _notify_blocked(self, alerts, period, country, threshold, balance, event,
                        order, idx, parts) -> None:
        nxt = self._next_unpublished(order, idx, period)
        nxt_required = None
        if nxt:
            _, _, need = self._bounds_for_units(period, parts[nxt])
            nxt_required = round(need, 6)
        alerts.dispatch(event, period=period, country=country,
                        required_usd=round(threshold, 6), balance_usd=balance,
                        next_country=nxt, next_required_usd=nxt_required,
                        spent=self.ledger.spent(period),
                        detail="detenido en prioridad; no se salta de país")

    def _halted(self, results, period, blocked, reason, order, idx, alerts, cap,
                parts=None) -> dict:
        alerts.dispatch("secuencia_parcial", period=period, blocked_country=blocked,
                        reason=reason, spent=self.ledger.spent(period), cap=cap,
                        detail="secuencia detenida; reanudable sin repetir publicados")
        nxt = self._next_unpublished(order, idx, period)
        nxt_required = None
        if nxt and parts:
            _, _, need = self._bounds_for_units(period, parts[nxt])
            nxt_required = round(need, 6)
        return {
            "period": period, "order": list(order), "halted": True,
            "blocked_country": blocked, "reason": reason, "next_country": nxt,
            "next_required_usd": nxt_required,
            "countries": results,
            "published": self.checkpoint.published_countries(period),
            "spent_usd": self.ledger.spent(period), "cap_usd": cap,
        }


class _CountryManifest:
    """Vista de manifiesto limitada a un país (para `publish_country`)."""

    def __init__(self, manifest, units):
        self.period = manifest.period
        self.catalog_hash = manifest.catalog_hash
        self.countries = (units[0]["country_iso"],) if units else ()
        self.engines = manifest.engines
        self.units = list(units)
        self.counts = {}


def flush_outbox(outbox, notifier) -> dict:
    """Reintenta alertas pendientes SIN reejecutar medición ni publicación."""
    if outbox is None:
        return {"sent": 0, "failed": 0, "remaining": 0, "skipped": "sin outbox"}
    if notifier is None:
        return {"sent": 0, "failed": 0, "remaining": len(outbox.pending()),
                "skipped": "sin notificador"}
    res = outbox.flush(notifier)
    res["note"] = "sólo alertas; no repite medición ni escribe la DB"
    return res
