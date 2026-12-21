"""One approved, source-only repair for MX batch 20261015T150004Z.
No measurement, notifications, deployment, batch allocation or whole-batch delete.
"""
from __future__ import annotations
import argparse
import copy
import hashlib
import json
import os
import shutil
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

BATCH = '20261015T150004Z'
PERIOD = '2026-10'
MOTOR = 'google_aio'
KEYS = {'metricas':('batch_id','prompt_id','model_source'),
        'marcas':('batch_id','prompt_id','model_source','brand_name'),
        'dominios':('batch_id','prompt_id','model_source','domain'),
        'respuestas':('batch_id','prompt_id','model_source','replicate_id')}
ALLOWED = {'metricas':{'citation_rate','eco_cites','ext_cites','total_cites','eco_share_pct'},
           'marcas':set(), 'respuestas':{'raw_citations_json'}}
ROOT = Path(__file__).resolve().parents[1]


class SourceRepairError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise SourceRepairError(message)


def build_plan(before, after):
    """Fail closed on any non-source change, other batch, or changed ChatGPT row."""
    updates = {table:[] for table in ALLOWED}
    def index(table, rows):
        result = {}
        for row in rows:
            require(row.get('batch_id')==BATCH,'Unexpected batch; repair refused')
            key = tuple(row[k] for k in KEYS[table])
            require(key not in result,'Duplicate output key')
            result[key] = row
        return result
    for table, allowed in ALLOWED.items():
        old,new = index(table,before[table]),index(table,after[table])
        require(old.keys()==new.keys(),f'Observation keys changed in {table}')
        for key,row in new.items():
            prev = old[key]
            require(prev.keys()==row.keys(),'Column shape changed')
            changed = tuple(sorted(k for k in row if row[k]!=prev[k]))
            if not changed:
                continue
            require(row['model_source']==MOTOR,'Another motor would change')
            require(set(changed)<=allowed,f'Non-source fields would change in {table}: {changed}')
            updates[table].append({'key':key,'columns':changed,'row':row})
    old,new = index('dominios',before['dominios']),index('dominios',after['dominios'])
    require(not any(r['model_source']==MOTOR for r in old.values()),
            'Existing AIO domains unexpected; this bounded repair never deletes them')
    require(all(key in new and new[key]==row for key,row in old.items()),'Existing domains would change')
    inserted = [row for key,row in new.items() if key not in old]
    require(all(r['model_source']==MOTOR for r in inserted),'Other-motor domain insertion refused')
    return {'updates':updates,'insert_domains':inserted}


def materialize(db, rows):
    groups = list(db._groups(rows))
    return {'metricas':[g['metrica'] for g in groups],
            'marcas':[r for g in groups for r in g['marcas']],
            'dominios':[r for g in groups for r in g['dominios']],
            'respuestas':[r for g in groups for r in g['respuestas']]}


def outside_fingerprints(conn):
    result = {}
    with conn.cursor() as cur:
        for table in KEYS:
            cur.execute(f'''SELECT COUNT(*), MD5(COALESCE(STRING_AGG(
                MD5(TO_JSONB(t)::text), '' ORDER BY MD5(TO_JSONB(t)::text)),''))
                FROM public.{table} t
                WHERE batch_id IS DISTINCT FROM %s OR model_source IS DISTINCT FROM %s''',
                (BATCH,MOTOR))
            count,digest = cur.fetchone()
            result[table] = {'rows':count,'md5':digest}
    return result


def run(apply=False):
    from .aio_citations import extract_aio_citations
    from .batchid import BatchIdAllocator
    from .catalog import load_frozen,build_manifest
    from .checkpoint import CheckpointStore,_atomic_write
    from .db import PostgresDbClient
    from .lock import SingleInstanceLock
    from .publish import rows_for_country,_validate_citation_quality,CountryPublishError
    os.chdir(ROOT)
    cfg = json.loads(Path('config/golden_stack.mx_20261015.json').read_text(encoding='utf-8'))
    cp = CheckpointStore(cfg['checkpoint']['dir'])
    with SingleInstanceLock(str(Path(cp.dir)/'run.lock')):
        allocator = BatchIdAllocator(str(Path(cp.dir)/'batches.json'))
        require(allocator.owner_of(BATCH)==(PERIOD,'MX'),'Not the owned Mexico batch')
        catalog,_ = load_frozen('catalog/monthly/2026-10/catalog.csv')
        manifest = build_manifest(catalog,['MX'],'P1',['chatgpt_search',MOTOR],PERIOD)
        state = cp.load(PERIOD)
        fixed = copy.deepcopy(state)
        repaired_keys = []
        for key,rec in fixed.items():
            if rec.get('country')=='MX' and key.split('|')[3]==MOTOR and rec.get('status')=='success':
                rec['payload']['citations'] = extract_aio_citations({'markdown':rec['payload'].get('text','')}, period=PERIOD)
                repaired_keys.append(key)
        from types import SimpleNamespace
        before_rows,missing = rows_for_country(manifest,cp,PERIOD,'MX',BATCH)
        after_rows,after_missing = rows_for_country(manifest,SimpleNamespace(load=lambda _:fixed),PERIOD,'MX',BATCH)
        require(missing==after_missing and len(missing)==19,'Replica coverage changed')
        require(len(after_rows)==584 and len(repaired_keys)==233,'Unexpected observation counts')
        for old,new in zip(before_rows,after_rows):
            require({k:v for k,v in old.items() if k!='raw_citations_json'}==
                    {k:v for k,v in new.items() if k!='raw_citations_json'},'Raw non-source fields changed')
        _validate_citation_quality(after_rows,CountryPublishError, period=PERIOD)
        citations = sum(len(fixed[k]['payload']['citations']) for k in repaired_keys)
        require(citations==1852,'Recovery differs from reviewed preview')
        db = PostgresDbClient('offline')
        before,after = materialize(db,before_rows),materialize(db,after_rows)
        plan = build_plan(before,after)
        expected = {k:len(v) for k,v in after.items()}
        require(expected=={'metricas':201,'marcas':917,'dominios':2173,'respuestas':584},'Unexpected repaired counts')
        summary = {'batch_id':BATCH,'country':'MX','period':PERIOD,
                   'updated_rows':{k:len(v) for k,v in plan['updates'].items()},
                   'inserted_aio_domain_rows':len(plan['insert_domains']),
                   'recovered_citations':citations,'expected':expected,
                   'answers_with_sources':sum(bool(fixed[k]['payload']['citations'])for k in repaired_keys),
                   'answers_without_retained_source_links':[k for k in repaired_keys if not fixed[k]['payload']['citations']]}
        if not apply:
            return dict(summary,status='preview',database_modified=False)
        from .creds import load_credentials
        import psycopg2
        from psycopg2 import sql
        from psycopg2.extras import execute_batch,execute_values
        now = datetime.now(timezone.utc)
        folder = ROOT/'validation/aio_sources_mx_20261015'/('applied_'+now.strftime('%Y%m%dT%H%M%S%fZ'))
        folder.mkdir(parents=True,exist_ok=False)
        report_path = folder/'repair_result.json'
        summary.update(status='started',started_at=now.isoformat(),backup_directory=str(folder),database_committed=False)
        def save():
            _atomic_write(str(report_path),json.dumps(summary,ensure_ascii=False,indent=2,default=str))
        save()
        # Preserve original local state. No ledger, notification or run identity writes.
        allowed_local = {Path(cp._jsonl(PERIOD)),Path(cp._index(PERIOD)),Path(cp._pub_country_path(PERIOD,'MX'))}
        protected = {p:hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(cp.dir).iterdir()
                     if p.is_file() and p not in allowed_local and p.name!='run.lock'}
        state_backup = folder/'state_before'
        state_backup.mkdir()
        for p in Path(cp.dir).iterdir():
            if p.is_file() and p.name!='run.lock':
                shutil.copy2(p,state_backup/p.name)
        original_publication = cp.get_country_publication(PERIOD,'MX')
        require(original_publication and original_publication.get('batch_id')==BATCH,'Publication marker mismatch')
        credentials = load_credentials(env_file=str(ROOT/'set-credenciales.txt'))
        url = credentials['DATABASE_URL']
        conn = psycopg2.connect(url,connect_timeout=20,sslmode='require',options='-c statement_timeout=60000 -c lock_timeout=15000')
        conn.set_session(isolation_level='SERIALIZABLE',readonly=False,autocommit=False)
        db = PostgresDbClient(url)
        db._conn = conn
        try:
            pre = db.verify_batch_content(BATCH,before_rows)
            require(pre['keys_match'] and pre['content_match'],'Published data differs from reviewed pre-repair state')
            protected_db = outside_fingerprints(conn)
            with conn.cursor() as cur:
                cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('AIO_SOURCE_REPAIR_'+BATCH,))
                backup = {}
                for table in KEYS:
                    cur.execute(f'SELECT * FROM public.{table} WHERE batch_id=%s ORDER BY prompt_id,model_source',(BATCH,))
                    names = [d.name for d in cur.description]
                    backup[table] = [dict(zip(names,row)) for row in cur.fetchall()]
                _atomic_write(str(folder/'database_batch_before.json'),json.dumps(backup,ensure_ascii=False,default=str))
                for table,changes in plan['updates'].items():
                    grouped = defaultdict(list)
                    for change in changes:
                        grouped[change['columns']].append(change)
                    for columns,items in grouped.items():
                        statement = sql.SQL('UPDATE public.{} SET {} WHERE {}').format(
                            sql.Identifier(table),
                            sql.SQL(', ').join(sql.SQL('{}=%s').format(sql.Identifier(c)) for c in columns),
                            sql.SQL(' AND ').join(sql.SQL('{}=%s').format(sql.Identifier(c)) for c in KEYS[table]))
                        values = [tuple(x['row'][c] for c in columns)+tuple(x['key']) for x in items]
                        execute_batch(cur,statement.as_string(conn),values,page_size=100)
                domain_rows = plan['insert_domains']
                columns = tuple(domain_rows[0])
                statement = sql.SQL('INSERT INTO public.dominios ({}) VALUES %s').format(
                    sql.SQL(', ').join(sql.Identifier(c)for c in columns))
                execute_values(cur,statement.as_string(conn),[tuple(r[c]for c in columns)for r in domain_rows],page_size=500)
            in_transaction = db.verify_batch_content(BATCH,after_rows)
            require(in_transaction['keys_match'] and in_transaction['content_match'],'Transactional readback mismatch')
            require(outside_fingerprints(conn)==protected_db,'Protected rows changed; rollback required')
            conn.commit()
            summary.update(status='database_committed',database_committed=True,transaction_verification=in_transaction)
            save()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        # Verify actual persisted state in a NEW, explicitly read-only transaction.
        ro = psycopg2.connect(url,connect_timeout=20,sslmode='require',options='-c default_transaction_read_only=on -c statement_timeout=60000')
        ro.set_session(readonly=True,autocommit=False)
        db._conn = ro
        try:
            with ro.cursor() as cur:
                cur.execute('SHOW transaction_read_only')
                require(cur.fetchone()[0]=='on','Post-write verification must be read-only')
            verified = db.verify_batch_content(BATCH,after_rows)
            actual = db.count_batch(BATCH)
            require(verified['keys_match'] and verified['content_match'] and actual==expected,'Independent post-commit readback failed')
            require(outside_fingerprints(ro)==protected_db,'ChatGPT or historical fingerprints differ')
            summary.update(independent_readback=verified,actual=actual,chatgpt_and_all_other_batches_unchanged=True)
            save()
        finally:
            ro.close()
        # Append corrected records durably, then replace the index atomically.
        with open(cp._jsonl(PERIOD),'a',encoding='utf-8') as stream:
            for key in repaired_keys:
                stream.write(json.dumps(fixed[key],ensure_ascii=False)+'\n')
            stream.flush()
            os.fsync(stream.fileno())
        _atomic_write(cp._index(PERIOD),json.dumps(fixed,ensure_ascii=False))
        require(cp.load(PERIOD)==fixed and cp._rebuild(PERIOD)==fixed,'Checkpoint index/log reconciliation failed')
        publication = copy.deepcopy(original_publication)
        publication['verification'].update(expected=expected,actual=actual,content=verified)
        publication['source_recovery'] = {'repaired_at':now.isoformat(),'report':str(report_path),
                                          'references_recovered':citations,'responses_without_links':2}
        _atomic_write(cp._pub_country_path(PERIOD,'MX'),json.dumps(publication,ensure_ascii=False,indent=2))
        require(cp.get_country_publication(PERIOD,'MX')==publication,'Publication metadata readback failed')
        require(all(hashlib.sha256(p.read_bytes()).hexdigest()==digest for p,digest in protected.items()),
                'A protected ledger/notification/manifest file changed')
        summary.update(status='repaired_verified',checkpoint_reconciled=True,
                       ledger_notifications_manifest_unchanged=True,
                       original_publication_timestamp_preserved=publication['published_at']==original_publication['published_at'],
                       completed_at=datetime.now(timezone.utc).isoformat())
        from .publish import refresh_analytics   # solo se llega aquí con --apply y commit verificado
        summary['analytics_refresh'] = refresh_analytics(PostgresDbClient(url), cp.dir, BATCH)
        save()
        _atomic_write(str(ROOT/'validation/aio_sources_mx_20261015/repair_result.json'),
                      json.dumps(summary,ensure_ascii=False,indent=2,default=str))
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true')
    args = parser.parse_args()
    try:
        print(json.dumps(run(args.apply),ensure_ascii=False,indent=2,default=str))
        return 0
    except Exception as exc:
        from .sanitize import sanitize_text
        print(json.dumps({'status':'failed','error':sanitize_text(type(exc).__name__+': '+str(exc))},ensure_ascii=False))
        return 1


if __name__=='__main__':
    raise SystemExit(main())
