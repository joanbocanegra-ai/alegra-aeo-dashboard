"""Costa Rica only, October 2026, requiring MX/CO/DO already published.
Reuses the frozen catalog, real timestamps and cumulative accounting.
No country replay, relaxed replica gate or monthly recurrence.
"""
from __future__ import annotations
import argparse,json,os,sys
from contextlib import redirect_stdout,redirect_stderr
from pathlib import Path
from .checkpoint import CheckpointStore
from .config import load_config_dict
from .monthly_catalog import resolve_document
ROOT=Path(__file__).resolve().parents[1]
PERIOD='2026-10'
ORDER=('MX','CO','DO','CR')

def run_costa_rica_job(config_path,*,invoke=None,notifier=None,resume_error_pause=None):
    with open(config_path,encoding='utf-8-sig') as handle:document=json.load(handle)
    document,catalog=resolve_document(document,allow_fetch=False)
    if catalog is None or not catalog.get('snapshot_reused'):
        raise RuntimeError('CR catch-up requires the existing frozen October snapshot')
    cfg=load_config_dict(document)
    if cfg.period!=PERIOD or tuple(cfg.order)!=ORDER or cfg.priority!='P1':
        raise RuntimeError('CR catch-up: unauthorized period, order or priority')
    cap=cfg.budget.monthly_spend_cap_usd
    if cap is None or not 0<cap<=12:raise RuntimeError('CR cumulative cap may not exceed USD12')
    if cfg.minimum_valid_replicates_by_country.get('CR',3)!=3:
        raise RuntimeError('CR requires all three valid target replicas')
    if cfg.error_protocol_by_country.get('CR')!={'consecutive_limit':20,'window_failure_limit':None}:
        raise RuntimeError('CR requires 20 consecutive failures with no rolling trigger')
    from update_db import BRAND_EXTRACTOR_VERSION
    if BRAND_EXTRACTOR_VERSION!='brand_extractor_v1.2':raise RuntimeError('Unapproved extractor drift')
    checkpoint=CheckpointStore(cfg.checkpoint_dir)
    for iso in ('MX','CO','DO'):
        if not checkpoint.is_country_published(PERIOD,iso):
            raise RuntimeError(iso+' must already be published; CR cannot measure earlier countries')
    if checkpoint.is_country_published(PERIOD,'CR'):
        if resume_error_pause is not None:raise RuntimeError('CR already published; no pause to resume')
        print('Costa Rica | ya publicada; sin consultas, recarga ni nuevos avisos.',flush=True)
        return 0
    if notifier is None and cfg.notifications_enabled:
        from .notify import GoogleChatNotifier
        notifier=GoogleChatNotifier(cfg.resolve_webhook_url(),timeout=cfg.notify_timeout)
    if notifier is not None:
        from .notify import AlertDispatcher
        from .outbox import Outbox
        from .ledger import _atomic_write
        marker=Path(cfg.checkpoint_dir)/'notified-start-2026-10-CR.json'
        if not marker.exists():
            result=AlertDispatcher(notifier,Outbox(str(Path(cfg.checkpoint_dir)/'outbox'))).dispatch(
                'inicio_programado',period=PERIOD,country='CR',cap=cap,
                detail='Medición de octubre para Costa Rica; México, Colombia y República Dominicana se conservan publicados. Los resultados se avisan al publicar.')
            if result.get('sent') or result.get('queued'):
                _atomic_write(str(marker),json.dumps(result,ensure_ascii=False))
    if invoke is None:
        from .sequential_cli import main
        invoke=main
    arguments=['--config',str(config_path),'--period',PERIOD,'--run','--stop-after','CR']
    if resume_error_pause is not None:arguments.extend(['--resume-error-pause',resume_error_pause])
    return int(invoke(arguments) or 0)

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--config',required=True)
    parser.add_argument('--resume-error-pause',default=None);args=parser.parse_args()
    os.chdir(ROOT)
    from .progress import DualOutput
    path=ROOT/'logs/golden_stack_CR_2026-10.log';path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a',encoding='utf-8',buffering=1) as log:
        with redirect_stdout(DualOutput(sys.stdout,log)),redirect_stderr(DualOutput(sys.stderr,log)):
            print('Costa Rica | octubre; preparación y avance cada 5%.',flush=True)
            try:result=run_costa_rica_job(args.config,resume_error_pause=args.resume_error_pause)
            except Exception as exc:
                print('Costa Rica | detenida por '+type(exc).__name__+'; inspeccionar estado sin repetir pagos.',flush=True)
                return 2
            print('Costa Rica | proceso finalizado, código '+str(result),flush=True)
            return result
if __name__=='__main__':raise SystemExit(main())
