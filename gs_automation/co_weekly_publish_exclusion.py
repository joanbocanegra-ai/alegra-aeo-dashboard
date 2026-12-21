"""Exclusión de publicación para la corrida SEMANAL automática de CO (desde 2026-W52).

Decisión de Vania (15/12/2026): «Aplica en Colombia la regla de exclusión como en
México desde el 22/12». Equivale a ``mx_publish_exclusion`` (MX 2026-11: se publicó
dejando fuera el par MX-021 google_aio, que quedó con 1/3 réplicas válidas), pero
de forma automática y solo en el disparador semanal de CO (``auto_run``).

Cuándo se evalúa
----------------
Solo cuando el disparador iba a registrar ``failed_no_progress`` (lote incompleto y
sin intentos disponibles: límite por consulta agotado). Nunca antes: primero se
agotan los reintentos normales.

Regla (fail-closed)
-------------------
* Alcance: periodo semanal >= ``effective_from_period``, país CO, config con
  ``publication.co_weekly_publish_exclusion.enabled = true`` (solo co_weekly.json).
* Candidatos a excluir: pares (prompt, motor) de CO con menos de
  ``minimum_valid_replicates`` (2) réplicas válidas.
* Umbral: como máximo ``max_excluded_pairs`` (2) pares Y como máximo
  ``max_excluded_share`` (5 %) de los pares planificados de CO. Si hay más, o si
  no hay ninguno, NO se excluye y el lote falla como hoy.
* Cada réplica faltante de un par candidato debe haber agotado
  ``budget.max_attempts``; si no, no se excluye.
* Se quita el par COMPLETO (sus réplicas planificadas, válidas o no), igual que MX.
* La compuerta de cobertura (mínimo 2 por prompt/motor) corre igual sobre el resto
  y debe pasar por sí misma. Nunca se usa ``force``.
* Sin pausa de protocolo de errores activa y sin lote ya publicado.
* Publica con ``publish_country`` (mismas validaciones: estado operativo, archivos
  de respuesta, calidad, colisión de batch, verificación por claves y contenido).
* Deja constancia en el marcador local ``published-<periodo>-CO.json`` y devuelve
  el detalle para la bitácora ``logs/weekly/auto/<periodo>-CO.json``.
"""
from __future__ import annotations

import dataclasses
import json
import os
from datetime import datetime, timezone

from .periods import is_weekly

COUNTRY = 'CO'
RULE = 'co_weekly_publish_exclusion'
DEFAULTS = {'enabled': False, 'effective_from_period': '2026-W52',
            'max_excluded_pairs': 2, 'max_excluded_share': 0.05}
APPROVAL = {'by': 'Vania', 'date': '2026-12-15',
            'text': 'Aplica en Colombia la regla de exclusión como en México desde el 22/12',
            'equivalent_to': 'mx_publish_exclusion (MX 2026-11, MX-021 google_aio)'}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def policy_from_document(doc: dict) -> dict:
    raw = ((doc or {}).get('publication') or {}).get(RULE) or {}
    pol = dict(DEFAULTS)
    if isinstance(raw, dict):
        pol.update({k: raw[k] for k in DEFAULTS if k in raw})
    return pol


def policy_active(pol: dict, period: str) -> bool:
    return bool(pol.get('enabled')) and is_weekly(period) and period >= str(pol['effective_from_period'])


def plan_exclusion(units_country, state, minimum, attempts_of, max_attempts, pol):
    """Decide qué pares excluir. Devuelve dict con 'eligible' y el detalle (no escribe nada)."""
    from .checkpoint import TERMINAL_OK
    from .coverage import replica_coverage
    from .planner import unit_key

    full = replica_coverage(units_country, state, minimum)
    groups = {(g['prompt_id'], g['engine']): g for g in full['groups']}
    deficient = sorted(p for p, g in groups.items() if g['valid'] < g['required'])
    out = {'rule': RULE, 'eligible': False, 'minimum_valid_replicates': minimum,
           'planned_pairs': len(groups), 'deficient_pairs': [list(p) for p in deficient],
           'max_excluded_pairs': pol['max_excluded_pairs'],
           'max_excluded_share': pol['max_excluded_share'],
           'coverage_without_exclusion': {k: full[k] for k in (
               'accepted', 'expected_units', 'valid_units', 'missing_unit_keys')}}
    if full['accepted']:
        return dict(out, reason='la cobertura ya cumple sin exclusión')
    limit = int(pol['max_excluded_pairs'])
    if pol.get('max_excluded_share'):
        limit = min(limit, int(float(pol['max_excluded_share']) * len(groups)))
    out['effective_limit_pairs'] = limit
    if len(deficient) > limit:
        return dict(out, reason=(f'{len(deficient)} pares bajo el mínimo superan el umbral ({limit}); '
                                 'el lote falla como antes'))
    not_exhausted = []
    pairs_detail = []
    for p in deficient:
        keys = sorted(unit_key(u) for u in units_country
                      if u['country_iso'] == COUNTRY and (u['prompt_id'], u['model_source']) == p)
        missing = [k for k in keys if (state.get(k) or {}).get('status') not in TERMINAL_OK]
        att = {k: int(attempts_of(k)) for k in missing}
        not_exhausted += [k for k, n in att.items() if n < max_attempts]
        g = groups[p]
        pairs_detail.append({'prompt_id': p[0], 'engine': p[1], 'valid': g['valid'],
                             'expected': g['expected'], 'required': g['required'],
                             'unit_keys': keys, 'missing_unit_keys': missing,
                             'attempts_by_missing_unit': att, 'valid_units_dropped': g['valid']})
    out['excluded_pairs'] = pairs_detail
    if not_exhausted:
        return dict(out, reason='hay réplicas faltantes sin intentos agotados', not_exhausted=not_exhausted)
    wanted = set(deficient)
    kept = [u for u in units_country
            if not (u['country_iso'] == COUNTRY and (u['prompt_id'], u['model_source']) in wanted)]
    after = replica_coverage(kept, state, minimum)
    out['coverage_after_exclusion'] = {k: after[k] for k in (
        'accepted', 'expected_units', 'valid_units', 'missing_unit_keys')}
    if not after['accepted']:
        return dict(out, reason='la cobertura tras la exclusión no pasa la compuerta')
    kept_ids = {unit_key(u) for u in kept}
    out['eligible'] = True
    out['_kept_units'] = kept
    out['_excluded_keys'] = sorted(unit_key(u) for u in units_country if unit_key(u) not in kept_ids)
    return out


class _ManifestView:
    def __init__(self, manifest, units):
        self.period = manifest.period
        self.catalog_hash = manifest.catalog_hash
        self.countries = (COUNTRY,)
        self.engines = manifest.engines
        self.units = list(units)
        self.counts = {}


def evaluate(config_path, period, *, checkpoint_dir=None):
    """Evaluación LOCAL (sin red, sin DB, sin escrituras). Devuelve (cfg, manifest, plan)."""
    from .catalog import load_frozen, build_manifest
    from .checkpoint import CheckpointStore
    from .config import load_config_dict, REQUIRED_ENGINES
    from .ledger import SpendLedger
    from .monthly_catalog import resolve_document
    from .prompt_correction import configured_correction

    with open(config_path, encoding='utf-8-sig') as f:
        doc = json.load(f)
    doc['period'] = period
    doc, _ = resolve_document(doc, allow_fetch=False)
    cfg = load_config_dict(doc)
    if checkpoint_dir:
        cfg = dataclasses.replace(cfg, checkpoint_dir=os.path.abspath(checkpoint_dir))
    pol = policy_from_document(doc)
    checkpoint = CheckpointStore(cfg.checkpoint_dir)
    rows, _ = load_frozen(cfg.catalog_path)
    manifest = build_manifest(rows, countries=cfg.countries, priority=cfg.priority,
                              engines=REQUIRED_ENGINES, period=period)
    manifest, checkpoint = configured_correction(cfg, manifest, checkpoint)
    base = {'rule': RULE, 'policy': pol, 'period': period, 'country': COUNTRY}
    stored = checkpoint.get_manifest(period)
    if not stored or stored.get('catalog_hash') != manifest.catalog_hash:
        return cfg, manifest, dict(base, eligible=False,
                                   reason='el catálogo no coincide con el manifest medido')
    units = [u for u in manifest.units if u['country_iso'] == COUNTRY]
    ledger = SpendLedger(cfg.checkpoint_dir)
    max_attempts = int(cfg.budget.max_attempts)
    plan = plan_exclusion(units, checkpoint.load(period),
                          cfg.minimum_valid_replicates_by_country.get(COUNTRY),
                          lambda k: ledger.attempts(period, k), max_attempts, pol)
    plan.update(base, max_attempts=max_attempts)
    return cfg, manifest, plan


def _public(plan):
    return {k: v for k, v in plan.items() if not k.startswith('_')}


def dry_run(config_path, period, *, checkpoint_dir=None):
    """Prueba en seco: evalúa y corre las validaciones locales de publish_country. No publica."""
    from .batchid import BatchIdAllocator
    from .checkpoint import CheckpointStore
    from .publish import (CountryPublishError, rows_for_country, _validate_operational_state,
                          _validate_archives)
    cfg, manifest, plan = evaluate(config_path, period, checkpoint_dir=checkpoint_dir)
    res = _public(plan)
    res['policy_active_for_period'] = policy_active(plan.get('policy') or {}, period)
    if not plan.get('eligible'):
        return dict(res, status='not_eligible', published=False)
    cp = CheckpointStore(cfg.checkpoint_dir)
    batch = BatchIdAllocator(os.path.join(cfg.checkpoint_dir, 'batches.json')).get(period, COUNTRY)
    view = _ManifestView(manifest, plan['_kept_units'])
    rows, missing = rows_for_country(view, cp, period, COUNTRY, batch or '')
    excluded = {(p['prompt_id'], p['engine']) for p in plan['excluded_pairs']}
    leaked = [r['run_id'] for r in rows if (r['prompt_id'], r['model_source']) in excluded]
    checks = {'batch_id': batch, 'rows_to_publish': len(rows),
              'rows_from_excluded_pairs': len(leaked),
              'kept_units_without_valid_result': len(missing),
              'already_published': cp.is_country_published(period, COUNTRY)}
    try:
        _validate_operational_state(cp, period, CountryPublishError)
        checks['operational_state'] = 'ok'
        _validate_archives(rows, cp, period, CountryPublishError)
        checks['archives'] = 'ok'
        from .publication_quality import ensure_publication_quality
        q = ensure_publication_quality(rows, None, CountryPublishError, period=period)
        checks['publication_quality_local'] = 'ok' if q.get('ok') else q.get('errors')
    except CountryPublishError as exc:
        checks['error'] = str(exc)
    ok = not leaked and 'error' not in checks
    return dict(res, status='would_publish_with_exclusion' if ok else 'blocked_local_validation',
                local_checks=checks, published=False)


def _annotate_marker(cfg, period, record):
    from .ledger import _atomic_write
    path = os.path.join(cfg.checkpoint_dir, f'published-{period}-{COUNTRY}.json')
    try:
        with open(path, encoding='utf-8') as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return False
    doc['publish_exclusion'] = record
    _atomic_write(path, json.dumps(doc, ensure_ascii=False, indent=2))
    return True


# Override puntual y explícito: solo 2026-W51 CO, con la cita de aprobación de Vania.
W51_OVERRIDE_PERIOD = '2026-W51'
W51_OVERRIDE_APPROVAL = {'by': 'Vania', 'at': '2026-12-15 13:43 (Bogotá)',
                         'text': 'Sí, publica la semana 51 excluyendo CO-081 en ChatGPT'}


def apply(config_path, period, creds_file, *, db=None, do_publish=True, approved_override=None):
    """Aplica la exclusión y publica si la compuerta pasa. Devuelve detalle para la bitácora."""
    from .batchid import BatchIdAllocator
    from .checkpoint import CheckpointStore
    from .error_protocol import ErrorProtocol
    from .lock import SingleInstanceLock, LockBusy
    from .publish import publish_country, CountryPublishError
    from .sanitize import sanitize_text

    cfg, manifest, plan = evaluate(config_path, period)
    res = _public(plan)
    settle_target = None  # dict devuelto al que se agrega 'settlement' tras soltar run.lock
    res['approval'] = APPROVAL
    override_ok = False
    if approved_override is not None:
        if period != W51_OVERRIDE_PERIOD or approved_override.strip() != W51_OVERRIDE_APPROVAL['text']:
            return dict(res, status='override_rejected',
                        reason='el override solo vale para 2026-W51 CO con la cita exacta de aprobación')
        override_ok = True
        res['approved_override'] = dict(W51_OVERRIDE_APPROVAL, period=period,
                                        note='Override puntual: la política sigue vigente desde '
                                             + str((plan.get('policy') or {}).get('effective_from_period')))
        res['approval'] = W51_OVERRIDE_APPROVAL
    if not policy_active(plan.get('policy') or {}, period) and not override_ok:
        return dict(res, status='not_active')
    if not plan.get('eligible'):
        return dict(res, status='not_eligible')
    cpdir = cfg.checkpoint_dir
    own_db = db is None
    try:
        with SingleInstanceLock(os.path.join(cpdir, 'run.lock')):
            checkpoint = CheckpointStore(cpdir)
            if checkpoint.is_country_published(period, COUNTRY):
                return dict(res, status='already_published')
            if ErrorProtocol(cpdir, period, COUNTRY).pause:
                return dict(res, status='blocked_error_protocol')
            allocator = BatchIdAllocator(os.path.join(cpdir, 'batches.json'))
            batch = allocator.get(period, COUNTRY)
            if not batch or allocator.owner_of(batch) != (period, COUNTRY):
                return dict(res, status='no_owned_batch')
            res['batch_id'] = batch
            if not do_publish:
                return dict(res, status='preview')
            if own_db:
                from .creds import load_credentials
                from .db_factory import make_db_client, required_credential_keys
                from .dashboard_metrics import verify_live_dashboard
                creds = load_credentials(env_file=creds_file, required=required_credential_keys())
                db = make_db_client(creds, ROOT, dashboard_verifier=verify_live_dashboard)
            view = _ManifestView(manifest, plan['_kept_units'])
            identity = checkpoint.get_run_identity(period) or {}
            try:
                pub = publish_country(period, COUNTRY, view, checkpoint, db, batch,
                                      allocator=allocator, notifier=None, outbox=None,
                                      run_ts=identity.get('run_ts'),
                                      minimum_valid_replicates=cfg.minimum_valid_replicates_by_country.get(COUNTRY))
            except CountryPublishError as exc:
                return dict(res, status='publish_blocked', error=sanitize_text(str(exc), max_len=400))
            record = {'rule': RULE,
                      'applied_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                      'approval': APPROVAL, 'batch_id': batch,
                      'excluded_pairs': plan['excluded_pairs'],
                      'excluded_unit_keys': plan['_excluded_keys'],
                      'coverage_without_exclusion': plan['coverage_without_exclusion'],
                      'coverage_after_exclusion': plan['coverage_after_exclusion'],
                      'note': ('Pares excluidos = sin dato; no entran en el cálculo. '
                               'Regla aprobada por Vania 15/12/2026.')}
            if override_ok:
                record['approved_override'] = res['approved_override']
                record['approval'] = W51_OVERRIDE_APPROVAL
                record['note'] = ('Pares excluidos = sin dato; no entran en el cálculo. '
                                  'Publicación con exclusión aprobada por Vania el 15/12 13:43 '
                                  'tras fallo automático (override puntual de 2026-W51).')
            res['marker_annotated'] = _annotate_marker(cfg, period, record)
            # La liquidación va DESPUÉS de soltar run.lock (ver abajo): settle ->
            # apply_settlement toma run.lock por su cuenta y, dentro de este bloque,
            # chocaba con el lock que este mismo proceso ya tiene ("lock ocupado").
            settle_target = dict(res, status='published_with_exclusion', rows=pub.get('rows'),
                                 record=record)
            return settle_target
    except LockBusy:
        return dict(res, status='run_lock_busy')
    finally:
        if settle_target is not None:
            # run.lock ya está liberado (salida normal o con excepción del bloque with).
            # Misma política que la publicación normal (sequential.run liquida fuera del lock).
            # _settle nunca lanza: si falla, deja {'applied': False, 'error': ...} y la
            # reserva sigue protegida hasta una liquidación posterior.
            settle_target['settlement'] = _settle(cfg, period, settle_target.get('batch_id'))
        if own_db and db is not None:
            try:
                db.close()
            except Exception:
                pass


def _settle(cfg, period, batch):
    if not getattr(cfg.budget, 'auto_settle_after_publish', False):
        return {'applied': False, 'reason': 'auto_settle_after_publish deshabilitado'}
    try:
        from .settlement_review import settle
        reviews = (cfg.budget.settlement_reviews_dir or
                   os.path.join(os.path.dirname(os.path.abspath(cfg.checkpoint_dir)), 'settlement_reviews'))
        rec = settle(cfg.checkpoint_dir, period, COUNTRY, reviews,
                     reason=(f'Auto-liquidación tras publicar {period}-{COUNTRY} con exclusión '
                             f'(batch {batch}); misma política que la publicación normal'))
        return {k: rec.get(k) for k in ('applied', 'released_usd', 'budget_before_usd',
                                        'budget_after_usd', 'review_dir', 'reason')}
    except Exception as exc:
        from .sanitize import sanitize_text
        return {'applied': False, 'error': sanitize_text(str(exc), max_len=300)}


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description='CO semanal: exclusión de publicación (solo prueba en seco)')
    p.add_argument('--config', default=os.path.join(ROOT, 'config', 'golden_stack.co_weekly.json'))
    p.add_argument('--period', required=True)
    p.add_argument('--checkpoint-dir', default=None, help='(prueba en seco) copia del estado')
    p.add_argument('--approved-override', default=None, metavar='CITA',
                   help='(solo 2026-W51 CO) cita exacta de la aprobación de Vania; permite publicar')
    p.add_argument('--creds-file', default='/home/box/.secrets/golden-stack-credenciales.txt')
    a = p.parse_args(argv)
    os.chdir(ROOT)
    if a.approved_override is not None:
        print(json.dumps(apply(a.config, a.period, a.creds_file,
                               approved_override=a.approved_override),
                         ensure_ascii=False, indent=2, default=str))
        return 0
    print(json.dumps(dry_run(a.config, a.period, checkpoint_dir=a.checkpoint_dir),
                     ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
