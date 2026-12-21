"""Approved (Joan, 18/11/2026 21:18 Bogotá) source-only repair of google.com/goto
AIO citations for the 2026-11 CO/DO/CR batches. No measurement, no API calls,
no notifications, no batch allocation. Default is a dry run (no DB writes).
"""
from __future__ import annotations
import argparse, copy, glob, json, os, re, collections
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
PERIOD = '2026-11'
BATCHES = {'CO':'20261117T222306Z','DO':'20261118T224547Z','CR':'20261118T235826Z'}
CONFIGS = {'CO':'config/golden_stack.co_202611_box.json','DO':'config/golden_stack.do_cr_mx_202611_box.json',
           'CR':'config/golden_stack.do_cr_mx_202611_box.json'}
MOTOR = 'google_aio'
# Ruta (c): conteo total de dominios del batch publicado en C (ambos motores, leído el 19/11/2026) y borrados esperados (solo AIO).
PUBLISHED_C_DOMINIOS = {'CO': 1438, 'DO': 877, 'CR': 714}
# v2 (19/11/2026, regla B cruda: `source` del proveedor antes que título/heurística). Dry-run v2 GET-only:
# CO 1438-139=1299; DO 877-114+1 (1 fila AIO nueva)=764; CR 714-73=641. (v1/Bm era 147/139/98.)
EXPECTED_REMOVALS = {'CO': 139, 'DO': 114, 'CR': 73}
EXPECTED_AFTER_DOMINIOS = {'CO': 1299, 'DO': 764, 'CR': 641}
TABLES = ('metricas','marcas','dominios','respuestas')
KEYS = {'metricas':('prompt_id','model_source'),'marcas':('prompt_id','model_source','brand_name'),
        'dominios':('prompt_id','model_source','domain'),'respuestas':('prompt_id','model_source','replicate_id')}
ALLOWED = {'metricas':{'citation_rate','eco_cites','ext_cites','total_cites','eco_share_pct'},
           'marcas':set(),'respuestas':{'raw_citations_json'}}


class RepairError(RuntimeError):
    pass


def require(cond, msg):
    if not cond:
        raise RepairError(msg)


def _norm_host(u):
    from urllib.parse import urlsplit
    h = (urlsplit(u).hostname or '').lower()
    return h[4:] if h.startswith('www.') else h


def build_indexes(responses_dir):
    """title/source -> {host: n} from REAL urls and organic breadcrumbs of archives."""
    from .aio_citations import is_google_goto, breadcrumb_host, _norm_title
    title, source = collections.defaultdict(collections.Counter), collections.defaultdict(collections.Counter)
    def walk(o):
        if isinstance(o, dict):
            yield o
            for v in o.values(): yield from walk(v)
        elif isinstance(o, list):
            for v in o: yield from walk(v)
    for fp in sorted(glob.glob(os.path.join(responses_dir, '2026-1[01]', '*', '*.json'))):
        doc = json.load(open(fp, encoding='utf-8'))
        try:
            body = json.loads(doc['body'])
        except Exception:
            continue
        for n in walk(body):
            u, t = n.get('url'), n.get('type')
            if isinstance(u, str) and u.startswith('http') and not is_google_goto(u):
                h = _norm_host(u)
                if h and n.get('title'): title[_norm_title(n['title'])][h] += 1
                if h and n.get('source'): source[_norm_title(n['source'])][h] += 1
            elif t == 'organic' and n.get('breadcrumb'):
                h = breadcrumb_host(n['breadcrumb'])
                if h and n.get('title'): title[_norm_title(n['title'])][h] += 1
                if h and n.get('website_name'): source[_norm_title(n['website_name'])][h] += 1
    return ({k: dict(v) for k, v in title.items()}, {k: dict(v) for k, v in source.items()})


def materialize(udb, rows):
    import pandas as pd
    groups = [udb.process_group(g) for _, g in pd.DataFrame(rows).groupby(['batch_id','prompt_id','model_source'], sort=False)]
    return {'metricas':[g['metrica'] for g in groups], 'marcas':[r for g in groups for r in g['marcas']],
            'dominios':[r for g in groups for r in g['dominios']], 'respuestas':[r for g in groups for r in g['respuestas']]}


def index(table, rows, batch):
    out = {}
    for r in rows:
        require(r.get('batch_id') == batch, 'Unexpected batch; repair refused')
        k = tuple(str(r[c]) for c in KEYS[table])
        require(k not in out, f'Duplicate key in {table}')
        out[k] = r
    return out


def build_plan(before, after, batch):
    """Fail closed on any change outside AIO citation columns / AIO domain rows."""
    changes = {}
    for t in TABLES:
        old, new = index(t, before[t], batch), index(t, after[t], batch)
        if t == 'dominios':
            for k in set(old) | set(new):
                if old.get(k) != new.get(k):
                    require(k[1] == MOTOR, 'A non-AIO domain row would change')
            changes[t] = {'removed':len(set(old)-set(new)),'added':len(set(new)-set(old)),
                          'changed':sum(1 for k in set(old)&set(new) if old[k]!=new[k])}
            continue
        require(old.keys() == new.keys(), f'Observation keys changed in {t}')
        n = 0
        for k, row in new.items():
            diff = {c for c in row if row[c] != old[k].get(c)}
            if not diff: continue
            require(k[1] == MOTOR, f'Another motor would change in {t}')
            require(diff <= ALLOWED[t], f'Non-source fields would change in {t}: {sorted(diff)}')
            n += 1
        changes[t] = {'changed':n}
    return changes


def run(apply=False, report_path=None, only=None):
    """Envoltorio: si hubo escrituras y _run falla a mitad, igual refresca analytics."""
    ctx = {'db': None, 'written': [], 'refreshed': False, 'cp_dir': str(ROOT / 'state' / 'production')}
    try:
        return _run(apply, report_path, only, ctx)
    except Exception:
        if ctx['written'] and not ctx['refreshed']:
            from .publish import refresh_analytics
            refresh_analytics(ctx['db'], ctx['cp_dir'], ','.join(ctx['written']))
        raise


def _run(apply, report_path, only, ctx):
    from .aio_citations import resolve_goto_domains
    from .api import parse_engine_result
    from .errors import classify_response
    from .catalog import load_frozen, build_manifest
    from .checkpoint import CheckpointStore
    from .config import load_config_dict, REQUIRED_ENGINES
    from .monthly_catalog import resolve_document
    from .prompt_correction import configured_correction
    from .publish import rows_for_country, _validate_citation_quality, _validate_archives, CountryPublishError
    from .response_archive import ResponseArchive
    from .lock import SingleInstanceLock
    from .batchid import BatchIdAllocator
    import update_db as udb
    os.chdir(ROOT)
    result = {'apply':apply,'countries':{}}
    cp_dir = 'state/production'
    ctx['cp_dir'] = str(ROOT / cp_dir)          # absoluto: el wrapper puede correr tras un chdir
    with SingleInstanceLock(os.path.join(cp_dir, 'run.lock')):
        title_idx, source_idx = build_indexes(os.path.join(cp_dir, 'responses'))
        allocator = BatchIdAllocator(os.path.join(cp_dir, 'batches.json'))
        db = None
        for country, batch in BATCHES.items():
            if only and country != only:
                continue
            require(allocator.owner_of(batch) == (PERIOD, country), f'{batch} not owned by {country}')
            document = json.loads(Path(CONFIGS[country]).read_text(encoding='utf-8'))
            document, _ = resolve_document(document, allow_fetch=False)
            cfg = load_config_dict(document)
            require(cfg.period == PERIOD and country in cfg.countries, 'Config mismatch')
            checkpoint = CheckpointStore(cfg.checkpoint_dir)
            rows_cat, _ = load_frozen(cfg.catalog_path)
            manifest = build_manifest(rows_cat, countries=cfg.countries, priority=cfg.priority,
                                      engines=REQUIRED_ENGINES, period=cfg.period)
            manifest, checkpoint = configured_correction(cfg, manifest, checkpoint)
            stored = checkpoint.get_manifest(PERIOD)
            require(stored and stored.get('catalog_hash') == manifest.catalog_hash, 'Catalog differs from measured manifest')
            before_rows, missing = rows_for_country(manifest, checkpoint, PERIOD, country, batch)
            state = checkpoint.load(PERIOD)
            fixed = copy.deepcopy(state)
            archive = ResponseArchive(os.path.join(cfg.checkpoint_dir, 'responses'))
            methods = collections.Counter(); repaired = 0
            for key, rec in fixed.items():
                if rec.get('country') != country and key.split('|')[2] != country: continue
                if key.split('|')[3] != MOTOR or rec.get('status') != 'success': continue
                ref = (rec.get('payload') or {}).get('archive_reference')
                require(ref, f'{key}: no archive; repair refused')
                doc = archive.load(ref)
                rc = doc.get('receipt') or {}
                parsed = parse_engine_result(MOTOR, classify_response(rc.get('http_code') or 200, doc['body']), period=PERIOD)
                require(parsed.get('status') == 'success' and parsed.get('text') == rec['payload'].get('text'),
                        f'{key}: archived text differs; repair refused')
                # Variante B: el pase de corpus solo llena domain_c (sensibilidad).
                cites = resolve_goto_domains(parsed['citations'], title_idx, source_idx)
                methods.update(c.get('domain_method','real_url') for c in cites)
                methods.update('c:' + c['domain_c_method'] for c in cites if c.get('domain_c_method'))
                rec['payload']['citations'] = cites
                repaired += 1
            after_rows, after_missing = rows_for_country(manifest, SimpleNamespace(load=lambda _p: fixed, dir=cfg.checkpoint_dir),
                                                         PERIOD, country, batch)
            require(missing == after_missing and len(before_rows) == len(after_rows), 'Replica coverage changed')
            for o, n in zip(before_rows, after_rows):
                require({k:v for k,v in o.items() if k!='raw_citations_json'} == {k:v for k,v in n.items() if k!='raw_citations_json'},
                        'Raw non-source fields changed')
                if o['model_source'] != MOTOR:
                    require(o['raw_citations_json'] == n['raw_citations_json'], 'Non-AIO citations changed')
            _validate_citation_quality(after_rows, CountryPublishError, period=PERIOD)
            _validate_archives(after_rows, SimpleNamespace(dir=cfg.checkpoint_dir), PERIOD, CountryPublishError)
            before, after = materialize(udb, before_rows), materialize(udb, after_rows)
            plan = build_plan(before, after, batch)
            info = {'batch_id':batch,'repaired_units':repaired,'methods':dict(methods),'plan':plan,
                    'expected_after':{t:len(after[t]) for t in TABLES},'expected_before':{t:len(before[t]) for t in TABLES}}
            if db is None:
                from .db_rest import RestDbClient
                db = RestDbClient('https://wuzsggiclxumrwuxmflw.supabase.co', os.environ['SUPABASE_SERVICE_KEY'],
                                  project_dir=str(ROOT), dry_run=not apply)
            info['db_before'] = db.count_batch(batch)
            # Ruta (c), 19/11/2026: 'before' se reproduce ya con la regla B, así que dominios difiere por diseño.
            # metricas/marcas/respuestas deben coincidir; dominios debe ser el estado C respaldado
            # (backup_republish_aio_nov/) y solo pueden sobrar exactamente las filas AIO esperadas.
            for t in ('metricas', 'marcas', 'respuestas'):
                require(info['db_before'][t] == info['expected_before'][t], f'{country}: {t} differs from reproduced publication; refused')
            require(info['db_before']['dominios'] == PUBLISHED_C_DOMINIOS[country], f'{country}: dominios differs from C backup; refused')
            require(info['expected_after']['dominios'] == EXPECTED_AFTER_DOMINIOS[country],
                    f'{country}: expected dominios after {info["expected_after"]["dominios"]} != {EXPECTED_AFTER_DOMINIOS[country]}; refused')
            require(all(r['country_id'] == country for r in after_rows), f'{country}: rows from another country in scope; refused')
            dbplan = db.plan_batch(batch, after_rows)
            info['stale_to_delete'] = {t: len(dbplan[t]['stale_ids']) for t in TABLES}
            require(info['stale_to_delete'] == {'metricas': 0, 'marcas': 0, 'dominios': EXPECTED_REMOVALS[country], 'respuestas': 0},
                    f'{country}: unexpected stale rows {info["stale_to_delete"]}; refused')
            if apply:
                ctx['db'] = db
                ctx['written'].append(batch)
                db.upsert_batch(batch, after_rows)
                info['db_after'] = db.count_batch(batch)
                info['content'] = db.verify_batch_content(batch, after_rows)
                require(info['db_after'] == info['expected_after'], f'{country}: post-write counts differ')
                c = info['content'] or {}
                require(c.get('keys_match') and c.get('content_match'), f'{country}: post-write content differs')
            result['countries'][country] = info
        if ctx['written']:                     # una sola llamada al final, solo si se escribió
            from .publish import refresh_analytics
            result['analytics_refresh'] = refresh_analytics(db, ctx['cp_dir'], ','.join(ctx['written']))
            ctx['refreshed'] = True
    if report_path:
        Path(report_path).write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding='utf-8')
    return result


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--report', default=None)
    ap.add_argument('--country', choices=list(BATCHES), default=None)
    a = ap.parse_args()
    r = run(apply=a.apply, report_path=a.report, only=a.country)
    for c, i in r['countries'].items():
        print(c, i['batch_id'], 'units', i['repaired_units'], 'plan', i['plan'], 'before', i['expected_before'],
              'after', i['expected_after'], 'stale', i['stale_to_delete'], 'db_after', i.get('db_after'),
              'content', {k: (i.get('content') or {}).get(k) for k in ('keys_match','content_match')})
