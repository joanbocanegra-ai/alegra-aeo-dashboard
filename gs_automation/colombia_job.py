"""Approved one-off Colombia catch-up, independent of the nominal monthly day.

The period remains October. The runner records actual timestamps; no backdating.
Never widens the existing authorization to Mexico, DO, CR or monthly recurrence.
"""
from __future__ import annotations
import argparse
import os
import sys
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from .config import load_config
from .checkpoint import CheckpointStore

ROOT=Path(__file__).resolve().parents[1]

def run_colombia_job(config_path, *, invoke=None, notifier=None, resume_error_pause=None):
    cfg=load_config(str(config_path))
    if cfg.period!='2026-10' or tuple(cfg.order)!=('MX','CO','DO','CR'):
        raise RuntimeError('CO catch-up: unauthorized period or country order')
    cap=cfg.budget.monthly_spend_cap_usd
    if cap is None or not 0 < cap <= 12:
        raise RuntimeError('CO catch-up: cumulative authorization is at most USD12')
    if cfg.minimum_valid_replicates_by_country.get('CO')!=2:
        raise RuntimeError('CO catch-up: approved minimum is 2, with the frozen target unchanged')
    from update_db import BRAND_EXTRACTOR_VERSION
    if BRAND_EXTRACTOR_VERSION!='brand_extractor_v1.2':
        raise RuntimeError('CO catch-up: extractor differs from approved v1.2')
    checkpoint=CheckpointStore(cfg.checkpoint_dir)
    if not checkpoint.is_country_published(cfg.period,'MX'):
        raise RuntimeError('Mexico must already be published; this task cannot measure it')
    if checkpoint.is_country_published(cfg.period,'CO'):
        print('Colombia | ya publicada; sin consultas, recarga ni nuevos avisos.',flush=True)
        return 0
    if notifier is None and cfg.notifications_enabled:
        from .notify import GoogleChatNotifier
        notifier=GoogleChatNotifier(cfg.resolve_webhook_url(),timeout=cfg.notify_timeout)
    if notifier is not None:
        from .notify import AlertDispatcher
        from .outbox import Outbox
        from .ledger import _atomic_write
        import json
        marker=Path(cfg.checkpoint_dir)/'notified-start-2026-10-CO.json'
        if not marker.exists():
            result=AlertDispatcher(notifier,Outbox(str(Path(cfg.checkpoint_dir)/'outbox'))).dispatch(
                'inicio_programado',period=cfg.period,country='CO',cap=cap,
                detail='Recuperación de octubre: preparando saldo y medición. Solo Colombia; México se conserva y no se continúa a otros países.')
            if result.get('sent') or result.get('queued'):
                _atomic_write(str(marker),json.dumps(result,ensure_ascii=False))
    if invoke is None:
        from .sequential_cli import main
        invoke=main
    arguments=['--config',str(config_path),'--period','2026-10',
               '--run','--stop-after','CO']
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
    log_path=ROOT/'logs'/'golden_stack_CO_2026-10.log'
    log_path.parent.mkdir(parents=True,exist_ok=True)
    with log_path.open('a',encoding='utf-8',buffering=1) as log:
        with redirect_stdout(DualOutput(sys.stdout,log)), redirect_stderr(DualOutput(sys.stderr,log)):
            print('Colombia | recuperación autorizada de octubre; preparación y avance cada 5%.',flush=True)
            try:
                result=run_colombia_job(args.config,resume_error_pause=args.resume_error_pause)
            except Exception as exc:
                print('Colombia | detenida por '+type(exc).__name__+'; revisar estado sin repetir pagos.',flush=True)
                return 2
            print('Colombia | proceso finalizado, código '+str(result),flush=True)
            return result

if __name__=='__main__':
    raise SystemExit(main())
