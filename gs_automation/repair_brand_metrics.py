"""Reparación acotada de marcas para el batch MX 20261015T150004Z (brand_extractor_v1.1).

Alcance cerrado:
  * `marcas`   → se reemplazan SOLO las filas de este batch (ambos motores).
  * `metricas` → UPDATE solo de la whitelist de campos de marcas/liderazgo.
  * `dominios`, `respuestas`, otros batches, checkpoint, ledger, notificaciones:
    no cambian (se verifica por contenido y fingerprints).
Sin mediciones, sin DataForSEO, sin notificaciones, sin deploy, sin upsert_batch.

Modos:
  (default)   preview: transformación offline + lectura READ ONLY de Supabase.
  --dry-run   ejecuta la transacción completa, verifica dentro de ella y hace
              ROLLBACK; luego confirma con conexión READ ONLY que nada cambió.
  --apply     igual que --dry-run pero COMMIT + verificación independiente.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

BATCH = '20261015T150004Z'
PERIOD = '2026-10'
MOTORS = ['chatgpt_search', 'google_aio']
ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / 'validation' / 'brand_hotfix_mx_20261015'
PRE_PATCH_UPDATE_DB = WORK / 'pre_patch' / 'update_db.py'

KEYS = {'metricas': ('batch_id', 'prompt_id', 'model_source'),
        'marcas': ('batch_id', 'prompt_id', 'model_source', 'brand_name'),
        'dominios': ('batch_id', 'prompt_id', 'model_source', 'domain'),
        'respuestas': ('batch_id', 'prompt_id', 'model_source', 'replicate_id')}
METRICAS_WHITELIST = {'avg_brand_mentions', 'avg_rank_alegra', 'avg_pos_pct_alegra',
                      'ranks_alegra', 'top_brand', 'top_brand_rank'}
# Conteos revisados en el preview offline (PREVIEW.md); cualquier desvío aborta.
EXPECTED_BEFORE = {'metricas': 201, 'marcas': 917, 'dominios': 2173, 'respuestas': 584}
EXPECTED_AFTER = {'metricas': 201, 'marcas': 1156, 'dominios': 2173, 'respuestas': 584}


class BrandRepairError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise BrandRepairError(message)


def _index(table, rows):
    out = {}
    for row in rows:
        require(row.get('batch_id') == BATCH, f'Unexpected batch in {table}; repair refused')
        key = tuple(row[k] for k in KEYS[table])
        require(key not in out, f'Duplicate output key in {table}')
        out[key] = row
    return out


def build_plan(before, after):
    """Plan cerrado; falla ante cualquier cambio fuera de marcas + whitelist."""
    for table in ('dominios', 'respuestas'):
        require(_index(table, before[table]) == _index(table, after[table]),
                f'{table} would change; this repair only touches brand data')

    old_m, new_m = _index('metricas', before['metricas']), _index('metricas', after['metricas'])
    require(old_m.keys() == new_m.keys(), 'metricas keys changed')
    updates = []
    for key, row in new_m.items():
        prev = old_m[key]
        require(prev.keys() == row.keys(), 'metricas column shape changed')
        changed = tuple(sorted(c for c in row if row[c] != prev[c]))
        if not changed:
            continue
        require(set(changed) <= METRICAS_WHITELIST,
                f'Non-whitelisted metricas fields would change: {changed}')
        updates.append({'key': key, 'columns': changed, 'row': row})

    old_b, new_b = _index('marcas', before['marcas']), _index('marcas', after['marcas'])
    require({k[:3] for k in new_b} <= set(new_m), 'marcas row without metricas group')
    return {'metricas_updates': updates,
            'marcas_delete': sorted(old_b),
            'marcas_insert': [new_b[k] for k in sorted(new_b)],
            'marcas_added_keys': sorted(set(new_b) - set(old_b)),
            'marcas_removed_keys': sorted(set(old_b) - set(new_b)),
            'marcas_changed_keys': sorted(k for k in set(old_b) & set(new_b) if old_b[k] != new_b[k])}


def materialize(module, rows):
    import pandas as pd
    df = pd.DataFrame(rows)
    groups = [module.process_group(g) for _, g in
              df.groupby(['batch_id', 'prompt_id', 'model_source'], sort=False)]
    return {'metricas': [g['metrica'] for g in groups],
            'marcas': [r for g in groups for r in g['marcas']],
            'dominios': [r for g in groups for r in g['dominios']],
            'respuestas': [r for g in groups for r in g['respuestas']]}


def outside_fingerprints(conn):
    """Huella de todo lo que NO debe cambiar: otros batches en marcas/metricas y
    las tablas dominios/respuestas completas."""
    result = {}
    with conn.cursor() as cur:
        for table in KEYS:
            where = ('WHERE batch_id IS DISTINCT FROM %s' if table in ('marcas', 'metricas') else '')
            cur.execute(f'''SELECT COUNT(*), MD5(COALESCE(STRING_AGG(
                MD5(TO_JSONB(t)::text), '' ORDER BY MD5(TO_JSONB(t)::text)),''))
                FROM public.{table} t {where}''', (BATCH,) if where else None)
            count, digest = cur.fetchone()
            result[table] = {'rows': count, 'md5': digest}
    return result


def batch_metricas_frozen_fingerprint(conn):
    """Huella de las columnas de metricas del batch que NO están en la whitelist."""
    with conn.cursor() as cur:
        cur.execute('''SELECT MD5(COALESCE(STRING_AGG(MD5((TO_JSONB(t) - %s::text[])::text), ''
                       ORDER BY prompt_id, model_source), ''))
                       FROM public.metricas t WHERE batch_id = %s''',
                    (sorted(METRICAS_WHITELIST), BATCH))
        return cur.fetchone()[0]


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _db_client(url, module):
    from .db import PostgresDbClient
    db = PostgresDbClient(url, project_dir=str(ROOT))
    db._update_db = lambda: module          # verificar con la transformación indicada
    return db


def _ro_connect(url):
    import psycopg2
    conn = psycopg2.connect(url, connect_timeout=20, sslmode='require',
                            options='-c default_transaction_read_only=on -c statement_timeout=60000')
    conn.set_session(readonly=True, autocommit=False)
    with conn.cursor() as cur:
        cur.execute('SHOW transaction_read_only')
        require(cur.fetchone()[0] == 'on', 'Verification connection must be read-only')
    return conn


def _verify(url, module, rows, conn=None):
    own = conn is None
    conn = conn or _ro_connect(url)
    db = _db_client(url, module)
    db._conn = conn
    try:
        return db.verify_batch_content(BATCH, rows), db.count_batch(BATCH)
    finally:
        if own:
            conn.close()


def _write_json(path, data):
    from .checkpoint import _atomic_write
    _atomic_write(str(path), json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _apply_statements(cur, conn, plan):
    from collections import defaultdict
    from psycopg2 import sql
    from psycopg2.extras import execute_batch, execute_values
    cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', ('BRAND_REPAIR_' + BATCH,))
    cur.execute('DELETE FROM public.marcas WHERE batch_id = %s', (BATCH,))
    deleted = cur.rowcount
    require(deleted == len(plan['marcas_delete']), f'Unexpected marcas delete count {deleted}')
    rows = plan['marcas_insert']
    cols = tuple(rows[0])
    stmt = sql.SQL('INSERT INTO public.marcas ({}) VALUES %s').format(
        sql.SQL(', ').join(sql.Identifier(c) for c in cols))
    execute_values(cur, stmt.as_string(conn), [tuple(r[c] for c in cols) for r in rows], page_size=500)
    grouped = defaultdict(list)
    for change in plan['metricas_updates']:
        grouped[change['columns']].append(change)
    updated = 0
    for columns, items in grouped.items():
        stmt = sql.SQL('UPDATE public.metricas SET {} WHERE {}').format(
            sql.SQL(', ').join(sql.SQL('{}=%s').format(sql.Identifier(c)) for c in columns),
            sql.SQL(' AND ').join(sql.SQL('{}=%s').format(sql.Identifier(c)) for c in KEYS['metricas']))
        execute_batch(cur, stmt.as_string(conn),
                      [tuple(x['row'][c] for c in columns) + tuple(x['key']) for x in items],
                      page_size=100)
        updated += len(items)
    return {'marcas_deleted': deleted, 'marcas_inserted': len(rows), 'metricas_updated': updated}


def run(mode='preview'):
    from .batchid import BatchIdAllocator
    from .catalog import load_frozen, build_manifest
    from .checkpoint import CheckpointStore
    from .creds import load_credentials
    from .lock import SingleInstanceLock
    from .publish import rows_for_country
    os.chdir(ROOT)
    old_mod = _load_module('update_db_pre_brand_patch', PRE_PATCH_UPDATE_DB)
    new_mod = _load_module('update_db_brand_v11', ROOT / 'update_db.py')
    cfg = json.loads(Path('config/golden_stack.mx_20261015.json').read_text(encoding='utf-8'))
    cp = CheckpointStore(cfg['checkpoint']['dir'])

    with SingleInstanceLock(str(Path(cp.dir) / 'run.lock')):
        allocator = BatchIdAllocator(str(Path(cp.dir) / 'batches.json'))
        require(allocator.owner_of(BATCH) == (PERIOD, 'MX'), 'Not the owned Mexico batch')
        publication = cp.get_country_publication(PERIOD, 'MX')
        require(publication and publication.get('batch_id') == BATCH, 'Publication marker mismatch')
        catalog, _ = load_frozen('catalog/monthly/2026-10/catalog.csv')
        manifest = build_manifest(catalog, ['MX'], 'P1', MOTORS, PERIOD)
        rows, missing = rows_for_country(manifest, cp, PERIOD, 'MX', BATCH)
        require(len(rows) == 584 and len(missing) == 19, 'Unexpected observation coverage')

        before, after = materialize(old_mod, rows), materialize(new_mod, rows)
        require({k: len(v) for k, v in before.items()} == EXPECTED_BEFORE, 'Before counts differ from review')
        require({k: len(v) for k, v in after.items()} == EXPECTED_AFTER, 'After counts differ from review')
        plan = build_plan(before, after)
        changed_cols = sorted({c for u in plan['metricas_updates'] for c in u['columns']})
        summary = {
            'batch_id': BATCH, 'country': 'MX', 'period': PERIOD, 'mode': mode,
            'extractor_version': new_mod.BRAND_EXTRACTOR_VERSION,
            'marcas': {'delete': len(plan['marcas_delete']), 'insert': len(plan['marcas_insert']),
                       'added_keys': len(plan['marcas_added_keys']),
                       'removed_keys': len(plan['marcas_removed_keys']),
                       'changed_keys': len(plan['marcas_changed_keys'])},
            'metricas': {'rows_updated': len(plan['metricas_updates']), 'columns': changed_cols},
            'dominios_respuestas_unchanged': True,
            'expected_after': EXPECTED_AFTER,
        }

        url = load_credentials(env_file=str(ROOT / 'set-credenciales.txt'))['DATABASE_URL']
        pre, pre_counts = _verify(url, old_mod, rows)
        require(pre['keys_match'] and pre['content_match'] and pre_counts == EXPECTED_BEFORE,
                'Published data differs from reviewed pre-repair state')
        summary['live_matches_pre_patch_transform'] = True
        if mode == 'preview':
            return dict(summary, status='preview', database_modified=False)

        import psycopg2
        now = datetime.now(timezone.utc)
        folder = WORK / f'{mode}_{now.strftime("%Y%m%dT%H%M%S%fZ")}'
        folder.mkdir(parents=True, exist_ok=False)
        report = folder / 'repair_result.json'
        summary.update(started_at=now.isoformat(), backup_directory=str(folder),
                       database_committed=False, status='started')
        _write_json(report, summary)
        protected_local = {p: hashlib.sha256(p.read_bytes()).hexdigest()
                           for p in Path(cp.dir).iterdir() if p.is_file() and p.name != 'run.lock'}

        conn = psycopg2.connect(url, connect_timeout=20, sslmode='require',
                                options='-c statement_timeout=60000 -c lock_timeout=15000')
        conn.set_session(isolation_level='SERIALIZABLE', readonly=False, autocommit=False)
        try:
            protected_db = outside_fingerprints(conn)
            frozen_metricas = batch_metricas_frozen_fingerprint(conn)
            with conn.cursor() as cur:
                backup = {}
                for table in ('marcas', 'metricas'):
                    cur.execute(f'SELECT * FROM public.{table} WHERE batch_id=%s '
                                f'ORDER BY prompt_id, model_source', (BATCH,))
                    names = [d.name for d in cur.description]
                    backup[table] = [dict(zip(names, r)) for r in cur.fetchall()]
                _write_json(folder / 'database_batch_before.json', backup)
                summary['statements'] = _apply_statements(cur, conn, plan)
            in_tx, in_tx_counts = _verify(url, new_mod, rows, conn=conn)
            require(in_tx['keys_match'] and in_tx['content_match'] and in_tx_counts == EXPECTED_AFTER,
                    f'Transactional readback mismatch: {in_tx["details"]}')
            require(outside_fingerprints(conn) == protected_db, 'Protected rows changed in transaction')
            require(batch_metricas_frozen_fingerprint(conn) == frozen_metricas,
                    'Non-whitelisted metricas columns changed in transaction')
            summary['transaction_verification'] = in_tx
            if mode == 'dry-run':
                conn.rollback()
                summary.update(status='rolled_back', database_committed=False)
            else:
                conn.commit()
                summary.update(status='database_committed', database_committed=True)
            _write_json(report, summary)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        # Verificación independiente en una conexión NUEVA de solo lectura.
        expect_mod, expect_counts = (old_mod, EXPECTED_BEFORE) if mode == 'dry-run' else (new_mod, EXPECTED_AFTER)
        ro = _ro_connect(url)
        try:
            post, post_counts = _verify(url, expect_mod, rows, conn=ro)
            require(post['keys_match'] and post['content_match'] and post_counts == expect_counts,
                    'Independent read-only verification failed')
            require(outside_fingerprints(ro) == protected_db, 'Protected rows differ after transaction')
        finally:
            ro.close()
        summary['independent_readback'] = post
        require(all(hashlib.sha256(p.read_bytes()).hexdigest() == d for p, d in protected_local.items()),
                'Local checkpoint/ledger/manifest files changed')

        if mode == 'apply':
            import copy
            pub = copy.deepcopy(publication)
            pub.setdefault('verification', {}).update(expected=EXPECTED_AFTER, actual=post_counts, content=post)
            pub['brand_repair'] = {'repaired_at': now.isoformat(), 'report': str(report),
                                   'extractor_version': new_mod.BRAND_EXTRACTOR_VERSION,
                                   'leadership_rule': 'majority_support'}
            _write_json(cp._pub_country_path(PERIOD, 'MX'), pub)
            require(cp.get_country_publication(PERIOD, 'MX') == pub, 'Publication metadata readback failed')
            require(pub.get('published_at') == publication.get('published_at'), 'Publication date changed')
            summary['publication_metadata_updated'] = True
            from .db import PostgresDbClient
            from .publish import refresh_analytics   # solo en apply (dry-run hace rollback)
            summary['analytics_refresh'] = refresh_analytics(PostgresDbClient(url, project_dir=str(ROOT)),
                                                             cp.dir, BATCH)
        summary.update(status=('repaired_verified' if mode == 'apply' else 'dry_run_verified'),
                       local_state_unchanged=(mode != 'apply'),
                       completed_at=datetime.now(timezone.utc).isoformat())
        _write_json(report, summary)
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--dry-run', action='store_true')
    group.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    mode = 'apply' if args.apply else ('dry-run' if args.dry_run else 'preview')
    try:
        print(json.dumps(run(mode), ensure_ascii=False, indent=2, default=str))
        return 0
    except Exception as exc:
        from .sanitize import sanitize_text
        print(json.dumps({'status': 'failed', 'mode': mode,
                          'error': sanitize_text(type(exc).__name__ + ': ' + str(exc))},
                         ensure_ascii=False))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
