"""Approved one-off Dominican Republic catch-up, October 2026.

The runner records real timestamps; the frozen October snapshot is reused and
never refreshed. This envelope never widens the authorization to CR or to
monthly recurrence, and it cannot publish with the relaxed CO minimum.
"""
from __future__ import annotations
import argparse
import json
import os
import sys
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from .checkpoint import CheckpointStore
from .config import load_config_dict
from .monthly_catalog import resolve_document

ROOT=Path(__file__).resolve().parents[1]
PERIOD='2026-10'
ORDER=('MX','CO','DO','CR')
TARGET_REPLICATES=3


def run_dominican_job(config_path, *, invoke=None, notifier=None, resume_error_pause=None):
    # Resolve the EXISTING monthly snapshot before config validation; allow_fetch
    # is false so October can never be re-captured or silently replaced.
    with open(config_path,encoding='utf-8-sig') as handle:
        document=json.load(handle)
    document,catalog=resolve_document(document,allow_fetch=False)
    if catalog is None or not catalog.get('snapshot_reused'):
        raise RuntimeError('DO catch-up: se exige el snapshot mensual de octubre ya congelado')
    cfg=load_config_dict(document)
    if cfg.period!=PERIOD or tuple(cfg.order)!=ORDER or cfg.priority!='P1':
        raise RuntimeError('DO catch-up: unauthorized period, priority or country order')
    cap=cfg.budget.monthly_spend_cap_usd
    if cap is None or not 0 < cap <= 12:
        raise RuntimeError('DO catch-up: cumulative authorization is at most USD12')
    # DO keeps the frozen target: absent means strict all-planned-replicas.
    if cfg.minimum_valid_replicates_by_country.get('DO',TARGET_REPLICATES)!=TARGET_REPLICATES:
        raise RuntimeError('DO catch-up: DO requires all 3 target replicates, not the CO minimum')
    if cfg.error_protocol_by_country.get('DO')!={'consecutive_limit':20,'window_failure_limit':None}:
        raise RuntimeError('DO catch-up: DO policy is 20 consecutive failures with no rolling window')
    from update_db import BRAND_EXTRACTOR_VERSION
    if BRAND_EXTRACTOR_VERSION!='brand_extractor_v1.2':
        raise RuntimeError('DO catch-up: extractor differs from approved v1.2')
    checkpoint=CheckpointStore(cfg.checkpoint_dir)
    if not checkpoint.is_country_published(cfg.period,'MX'):
        raise RuntimeError('Mexico must already be published; this task cannot measure it')
    if not checkpoint.is_country_published(cfg.period,'CO'):
        raise RuntimeError('Colombia must already be published; this task cannot measure it')
    if checkpoint.is_country_published(cfg.period,'DO'):
        if resume_error_pause is not None:
            raise RuntimeError('DO is already published; there is no pause to resume')
        print('República Dominicana | ya publicada; sin consultas, recarga ni nuevos avisos.',flush=True)
        return 0
    # Notifier construction stays deferred until every scope/no-op gate passed.
    if notifier is None and cfg.notifications_enabled:
        from .notify import GoogleChatNotifier
        notifier=GoogleChatNotifier(cfg.resolve_webhook_url(),timeout=cfg.notify_timeout)
    if notifier is not None:
        from .notify import AlertDispatcher
        from .outbox import Outbox
        from .ledger import _atomic_write
        marker=Path(cfg.checkpoint_dir)/(f'notified-start-{cfg.period}-DO.json')
        if not marker.exists():
            result=AlertDispatcher(notifier,Outbox(str(Path(cfg.checkpoint_dir)/'outbox'))).dispatch(
                'inicio_programado',period=cfg.period,country='DO',cap=cap,
                detail='Recuperación de octubre: medición de República Dominicana tras México y Colombia publicados; los resultados se avisan al publicar.')
            if result.get('sent') or result.get('queued'):
                _atomic_write(str(marker),json.dumps(result,ensure_ascii=False))
    if invoke is None:
        from .sequential_cli import main
        invoke=main
    arguments=['--config',str(config_path),'--period',PERIOD,
               '--run','--stop-after','DO']
    if resume_error_pause is not None:
        arguments.extend(['--resume-error-pause',resume_error_pause])
    return int(invoke(arguments) or 0)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--config',required=True)
    parser.add_argument('--resume-error-pause',default=None)
    args=parser.parse_args()
    os.chdir(ROOT)
    from .progress import DualOutput
    log_path=ROOT/'logs'/'golden_stack_DO_2026-10.log'
    log_path.parent.mkdir(parents=True,exist_ok=True)
    with log_path.open('a',encoding='utf-8',buffering=1) as log:
        with redirect_stdout(DualOutput(sys.stdout,log)), redirect_stderr(DualOutput(sys.stderr,log)):
            print('República Dominicana | recuperación autorizada de octubre; preparación y avance cada 5%.',flush=True)
            try:
                result=run_dominican_job(args.config,resume_error_pause=args.resume_error_pause)
            except Exception as exc:
                print('República Dominicana | detenida por '+type(exc).__name__+'; revisar estado sin repetir pagos.',flush=True)
                return 2
            print('República Dominicana | proceso finalizado, código '+str(result),flush=True)
            return result


if __name__=='__main__':
    raise SystemExit(main())
