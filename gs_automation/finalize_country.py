"""Finalize an existing country after its collector releases the OS lock.
No DataForSEO measurement client, retries, scheduling or batch allocation.
"""
from __future__ import annotations
import argparse
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from .batchid import BatchIdAllocator
from .catalog import load_frozen, build_manifest
from .checkpoint import CheckpointStore
from .config import load_config_dict, REQUIRED_ENGINES
from .coverage import replica_coverage
from .error_protocol import ErrorProtocol
from .ledger import _atomic_write
from .lock import SingleInstanceLock, LockBusy
from .monthly_catalog import resolve_document
from .notify import AlertDispatcher, GoogleChatNotifier
from .outbox import Outbox
from .publish import rows_for_country, publish_country
from .sanitize import sanitize_text

ROOT = Path(__file__).resolve().parents[1]


def finalize_country(cfg, country, db=None, *, notifier=None, outbox=None, do_publish=True):
    if country not in cfg.countries or not cfg.period:
        raise RuntimeError('Finalization requires an explicit existing country and period')
    try:
        with SingleInstanceLock(os.path.join(cfg.checkpoint_dir,'run.lock')):
            checkpoint = CheckpointStore(cfg.checkpoint_dir)
            if checkpoint.is_country_published(cfg.period,country):
                return {'status':'already_published','publication':checkpoint.get_country_publication(cfg.period,country)}
            if ErrorProtocol(cfg.checkpoint_dir,cfg.period,country).pause:
                return {'status':'blocked_error_protocol','country':country}
            rows, _ = load_frozen(cfg.catalog_path)
            manifest = build_manifest(rows,countries=cfg.countries,priority=cfg.priority,
                                      engines=REQUIRED_ENGINES,period=cfg.period)
            from .prompt_correction import configured_correction
            manifest,checkpoint = configured_correction(cfg,manifest,checkpoint)
            stored = checkpoint.get_manifest(cfg.period)
            if (not stored or stored.get('catalog_hash') != manifest.catalog_hash
                    or (cfg.catalog_hash and cfg.catalog_hash != manifest.catalog_hash)):
                raise RuntimeError('Frozen catalog differs from measured manifest; no publication')
            allocator = BatchIdAllocator(os.path.join(cfg.checkpoint_dir,'batches.json'))
            batch = allocator.get(cfg.period,country)
            if not batch or allocator.owner_of(batch) != (cfg.period,country):
                raise RuntimeError('No existing owned country batch; cannot finalize')
            coverage = replica_coverage([u for u in manifest.units if u['country_iso']==country],
                checkpoint.load(cfg.period),cfg.minimum_valid_replicates_by_country.get(country))
            if not coverage['accepted']:
                return {'status':'blocked_coverage','country':country,'coverage':coverage}
            if not do_publish:
                return {'status':'preview','country':country,'batch_id':batch,'coverage':coverage}
            existing_rows, _ = rows_for_country(manifest,checkpoint,cfg.period,country,batch)
            readiness = db.readiness_precheck(existing_rows)
            if not readiness.get('ready'):
                raise RuntimeError('Read-only DB readiness check failed')
            identity = checkpoint.get_run_identity(cfg.period) or {}
            result = publish_country(cfg.period,country,manifest,checkpoint,db,batch,
                allocator=allocator,notifier=notifier,outbox=outbox,run_ts=identity.get('run_ts'),
                minimum_valid_replicates=cfg.minimum_valid_replicates_by_country.get(country))
            return dict(result,status='published')
    except LockBusy:
        return {'status':'waiting_for_collector','country':country}


def main(argv=None):
    parser = argparse.ArgumentParser(description='Publication only: never sends new measurements')
    parser.add_argument('--config',required=True)
    parser.add_argument('--country',required=True,choices=['MX','CO','DO','CR'])
    parser.add_argument('--publish',action='store_true',help='Authorize verified Supabase publication; default is preview')
    parser.add_argument('--wait-seconds',type=float,default=0)
    parser.add_argument('--report',default=None)
    args = parser.parse_args(argv)
    os.chdir(ROOT)
    document = json.loads(Path(args.config).read_text(encoding='utf-8'))
    document, _ = resolve_document(document,allow_fetch=False)
    cfg = load_config_dict(document)
    db = notifier = outbox = None
    if args.publish:
        from .creds import load_credentials
        from .db_factory import make_db_client, required_credential_keys
        credentials = load_credentials(env_file=os.environ.get('GS_CREDS_FILE') or str(ROOT/'set-credenciales.txt'),
                                       required=required_credential_keys())
        from .dashboard_metrics import verify_live_dashboard
        db = make_db_client(credentials, str(ROOT), dashboard_verifier=verify_live_dashboard)
        if cfg.notifications_enabled:
            notifier = GoogleChatNotifier(cfg.resolve_webhook_url(),timeout=cfg.notify_timeout)
            outbox = Outbox(os.path.join(cfg.checkpoint_dir,'outbox'))
    deadline = time.monotonic() + max(0,args.wait_seconds)
    first = True
    try:
        while True:
            result = finalize_country(cfg,args.country,db,notifier=notifier,outbox=outbox,
                                      do_publish=args.publish)
            if args.report:
                _atomic_write(args.report,json.dumps(dict(result,checked_at=datetime.now(timezone.utc).isoformat()),
                                                     ensure_ascii=False,indent=2))
            if result['status'] != 'waiting_for_collector' or time.monotonic() >= deadline:
                break
            if first:
                print('WAITING_FOR_COLLECTOR | '+args.country+' | publication only; no new paid measurements',flush=True)
                first = False
            time.sleep(min(15,max(0,deadline-time.monotonic())))
        if result['status'].startswith('blocked'):
            AlertDispatcher(notifier,outbox).dispatch('publicacion_bloqueada',period=cfg.period,
                country=args.country,reason=result['status'],detail='No cumple el mínimo aprobado; no se publicaron datos')
        print(json.dumps(result,ensure_ascii=False,indent=2),flush=True)
        return 0 if result['status'] in ('published','already_published','preview') else 6
    except Exception as exc:
        error = sanitize_text(type(exc).__name__+': '+str(exc))
        result = {'status':'failed','country':args.country,'error':error}
        if args.report:
            _atomic_write(args.report,json.dumps(result,ensure_ascii=False,indent=2))
        AlertDispatcher(notifier,outbox).dispatch('publicacion_bloqueada',period=cfg.period,
            country=args.country,detail=error)
        print(json.dumps(result,ensure_ascii=False),flush=True)
        return 6
    finally:
        if db is not None:
            db.close()

if __name__ == '__main__':
    raise SystemExit(main())
