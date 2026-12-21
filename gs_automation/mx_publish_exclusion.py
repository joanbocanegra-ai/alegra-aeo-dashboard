"""Publicación puntual MX 2026-11 con exclusión explícita del par MX-021 google_aio.

Decisión textual de Joan (20/11/2026 13:49 hora Bogotá, transmitida por Rogelio):
    "Elijo la opción (b): publica MX noviembre dejando fuera las filas de MX-021
     google_aio y documéntalo en el informe"
Motivo: MX-021 google_aio quedó con 1/3 réplicas válidas tras la recuperación
autorizada (mínimo aprobado: 2 por prompt y motor).

Garantías
---------
* Alcance fijo: periodo 2026-11, país MX, batch 20261119T155506Z, y SOLO el par
  (MX-021, google_aio). Cualquier otro periodo/país/par/batch se rechaza.
* Se quita el par del manifest efectivo de MX (las 3 réplicas planificadas);
  el gate de cobertura general (`replica_coverage`, mínimo 2) corre igual sobre
  el resto y debe pasar por sí mismo. Nunca usa `force`.
* No modifica módulos compartidos, ni el checkpoint de mediciones, ni otros
  países. Reutiliza `publish_country` (verificación por claves y contenido).
* Por defecto es preview (solo GET por REST). `--publish` escribe en Supabase.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

PERIOD = '2026-11'
COUNTRY = 'MX'
BATCH_ID = '20261119T155506Z'
OTHER_COUNTRIES = ('CO', 'DO', 'CR')
EXCLUDED_PAIRS = (('MX-021', 'google_aio'),)
EXPECTED_REPLICATES_PER_PAIR = 3
MINIMUM_VALID_REPLICATES = 2
APPROVAL_TEXT = ('Elijo la opción (b): publica MX noviembre dejando fuera las filas de '
                 'MX-021 google_aio y documéntalo en el informe')
APPROVAL_AT = '2026-11-20T13:49:00-05:00'

ROOT = Path(__file__).resolve().parents[1]


class ExclusionScopeError(RuntimeError):
    pass


def exclude_pairs(manifest, period, country, pairs=EXCLUDED_PAIRS,
                  expected_per_pair=EXPECTED_REPLICATES_PER_PAIR):
    """Devuelve (manifest_filtrado, claves_excluidas). Fail-closed fuera de alcance."""
    from .planner import unit_key
    if period != PERIOD or country != COUNTRY:
        raise ExclusionScopeError(f'Exclusión no autorizada para {period}/{country}')
    if tuple(pairs) != EXCLUDED_PAIRS:
        raise ExclusionScopeError(f'Par no autorizado: {pairs!r}')
    if manifest.period != period:
        raise ExclusionScopeError('Manifest de otro periodo')
    wanted = set(pairs)
    kept, removed = [], []
    for u in manifest.units:
        if u['country_iso'] == country and (u['prompt_id'], u['model_source']) in wanted:
            removed.append(unit_key(u))
        else:
            kept.append(u)
    by_pair = {}
    for k in removed:
        _, pid, _, eng, _ = k.split('|')
        by_pair[(pid, eng)] = by_pair.get((pid, eng), 0) + 1
    for p in wanted:
        if by_pair.get(p) != expected_per_pair:
            raise ExclusionScopeError(f'El par {p} no tiene {expected_per_pair} réplicas planificadas')
    filtered = dataclasses.replace(manifest, units=kept)
    return filtered, sorted(removed)


def _md5(path):
    try:
        return hashlib.md5(Path(path).read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def run(cfg, db, *, do_publish=False):
    from .batchid import BatchIdAllocator
    from .catalog import load_frozen, build_manifest
    from .checkpoint import CheckpointStore
    from .config import REQUIRED_ENGINES
    from .coverage import replica_coverage
    from .error_protocol import ErrorProtocol
    from .lock import SingleInstanceLock
    from .prompt_correction import configured_correction
    from .publish import rows_for_country, publish_country

    if cfg.period != PERIOD or COUNTRY not in cfg.countries:
        raise ExclusionScopeError('Config fuera de alcance')
    cpdir = cfg.checkpoint_dir
    with SingleInstanceLock(os.path.join(cpdir, 'run.lock')):
        checkpoint = CheckpointStore(cpdir)
        if checkpoint.is_country_published(PERIOD, COUNTRY):
            return {'status': 'already_published',
                    'publication': checkpoint.get_country_publication(PERIOD, COUNTRY)}
        if ErrorProtocol(cpdir, PERIOD, COUNTRY).pause:
            return {'status': 'blocked_error_protocol'}
        rows, _ = load_frozen(cfg.catalog_path)
        manifest = build_manifest(rows, countries=cfg.countries, priority=cfg.priority,
                                  engines=REQUIRED_ENGINES, period=PERIOD)
        manifest, checkpoint = configured_correction(cfg, manifest, checkpoint)
        stored = checkpoint.get_manifest(PERIOD)
        if not stored or stored.get('catalog_hash') != manifest.catalog_hash:
            raise RuntimeError('Frozen catalog differs from measured manifest; no publication')
        allocator = BatchIdAllocator(os.path.join(cpdir, 'batches.json'))
        batch = allocator.get(PERIOD, COUNTRY)
        if batch != BATCH_ID or allocator.owner_of(batch) != (PERIOD, COUNTRY):
            raise ExclusionScopeError(f'Batch MX inesperado: {batch}')
        others = {c: allocator.get(PERIOD, c) for c in OTHER_COUNTRIES}
        if BATCH_ID in others.values():
            raise ExclusionScopeError('El batch MX coincide con el de otro país')
        state = checkpoint.load(PERIOD)
        full_cov = replica_coverage([u for u in manifest.units if u['country_iso'] == COUNTRY],
                                    state, MINIMUM_VALID_REPLICATES)
        filtered, excluded = exclude_pairs(manifest, PERIOD, COUNTRY)
        cov = replica_coverage([u for u in filtered.units if u['country_iso'] == COUNTRY],
                               state, MINIMUM_VALID_REPLICATES)
        excluded_valid = sum(1 for k in excluded if (state.get(k) or {}).get('status') in ('success', 'no_aio'))
        pub_rows, missing = rows_for_country(filtered, checkpoint, PERIOD, COUNTRY, BATCH_ID)
        if any(r['prompt_id'] == 'MX-021' and r['model_source'] == 'google_aio' for r in pub_rows):
            raise ExclusionScopeError('Quedaron filas del par excluido')
        if any(r['country_id'] != COUNTRY or r['batch_id'] != BATCH_ID for r in pub_rows):
            raise ExclusionScopeError('Fila de otro país o batch')
        info = {'period': PERIOD, 'country': COUNTRY, 'batch_id': BATCH_ID,
                'other_batches': others,
                'approval': {'text': APPROVAL_TEXT, 'at': APPROVAL_AT, 'by': 'Joan (vía Rogelio)'},
                'excluded_pairs': [list(p) for p in EXCLUDED_PAIRS], 'excluded_unit_keys': excluded,
                'excluded_valid_units': excluded_valid,
                'coverage_without_exclusion_accepted': full_cov['accepted'],
                'coverage': {k: cov[k] for k in ('policy', 'minimum_valid_replicates', 'accepted',
                                                  'expected_units', 'valid_units', 'missing_unit_keys')},
                'rows': len(pub_rows), 'missing_units_after_exclusion': len(missing),
                'other_published_markers_md5': {c: _md5(os.path.join(cpdir, f'published-{PERIOD}-{c}.json'))
                                                for c in OTHER_COUNTRIES}}
        if not cov['accepted']:
            return dict(info, status='blocked_coverage')
        info['batch_exists_in_db'] = bool(db.batch_exists(BATCH_ID))
        info['expected_counts'] = db.expected_counts(BATCH_ID, pub_rows)
        readiness = db.readiness_precheck(pub_rows)
        info['readiness_ready'] = bool(readiness.get('ready'))
        if not readiness.get('ready'):
            raise RuntimeError('Read-only DB readiness check failed')
        if not do_publish:
            return dict(info, status='preview')
        identity = checkpoint.get_run_identity(PERIOD) or {}
        result = publish_country(PERIOD, COUNTRY, filtered, checkpoint, db, BATCH_ID,
                                 allocator=allocator, notifier=None, outbox=None,
                                 run_ts=identity.get('run_ts'),
                                 minimum_valid_replicates=MINIMUM_VALID_REPLICATES)
        info['other_published_markers_md5_after'] = {
            c: _md5(os.path.join(cpdir, f'published-{PERIOD}-{c}.json')) for c in OTHER_COUNTRIES}
        return dict(info, status='published', publish_result=result)


def main(argv=None):
    from .config import load_config_dict
    from .monthly_catalog import resolve_document
    from .ledger import _atomic_write
    from .sanitize import sanitize_text
    p = argparse.ArgumentParser(description='MX 2026-11: publicación con exclusión explícita de MX-021 google_aio')
    p.add_argument('--config', required=True)
    p.add_argument('--publish', action='store_true')
    p.add_argument('--report', default=None)
    a = p.parse_args(argv)
    os.chdir(ROOT)
    doc = json.loads(Path(a.config).read_text(encoding='utf-8'))
    doc, _ = resolve_document(doc, allow_fetch=False)
    cfg = load_config_dict(doc)
    db = None
    try:
        from .creds import load_credentials
        from .db_factory import make_db_client, required_credential_keys, backend_name
        if backend_name() != 'rest':
            raise RuntimeError('Este script exige GS_DB_BACKEND=rest')
        if not a.publish:
            os.environ['GS_DB_DRY_RUN'] = '1'
        creds = load_credentials(env_file=os.environ.get('GS_CREDS_FILE') or str(ROOT / 'set-credenciales.txt'),
                                 required=required_credential_keys())
        from .dashboard_metrics import verify_live_dashboard
        db = make_db_client(creds, str(ROOT), dashboard_verifier=verify_live_dashboard)
        result = run(cfg, db, do_publish=a.publish)
        result['checked_at'] = datetime.now(timezone.utc).isoformat()
    except Exception as exc:
        result = {'status': 'failed', 'error': sanitize_text(type(exc).__name__ + ': ' + str(exc), max_len=600)}
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
    text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    if a.report:
        _atomic_write(a.report, text)
    print(text, flush=True)
    return 0 if result.get('status') in ('preview', 'published', 'already_published') else 6


if __name__ == '__main__':
    raise SystemExit(main())
