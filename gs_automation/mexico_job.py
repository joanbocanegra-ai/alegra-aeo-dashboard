"""One-off authorized Mexico production job; only the scheduled task invokes main.
No four-country activation. Alerts and log failures remain separate from data.
"""
from __future__ import annotations
import argparse
import os
import sys
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from .config import load_config
from .notify import GoogleChatNotifier, AlertDispatcher
from .outbox import Outbox

ROOT=Path(__file__).resolve().parents[1]

def run_mexico_job(config_path, *, invoke=None, notifier=None):
    cfg=load_config(config_path)
    if cfg.period!='2026-10' or tuple(cfg.order)!=('MX','CO','DO','CR'):
        raise RuntimeError('El alcance autorizado de esta tarea ha cambiado')
    cap=cfg.budget.monthly_spend_cap_usd
    if cap is None or not 0 < cap <= 10:
        raise RuntimeError('Esta tarea requiere un tope positivo no mayor de USD10')
    if notifier is None and cfg.notifications_enabled:
        notifier=GoogleChatNotifier(cfg.resolve_webhook_url(),timeout=cfg.notify_timeout)
    outbox=Outbox(os.path.join(cfg.checkpoint_dir,'outbox'))
    alerts=AlertDispatcher(notifier,outbox)
    alerts.dispatch('inicio_programado',period=cfg.period,country='MX',cap=cap,
        detail='Corrida real P1 de México; otros países no autorizados')
    if invoke is None:
        from .sequential_cli import main
        invoke=main
    try:
        rc=invoke(['--config',str(config_path),'--run','--stop-after','MX'])
    except Exception as exc:
        print('ERROR_PROGRAMADO',type(exc).__name__,flush=True)
        alerts.dispatch('fallo_programado',period=cfg.period,country='MX',
            detail='Error '+type(exc).__name__+'. Revisar log local; no continuar a otros países.')
        rc=2
    if rc:
        alerts.dispatch('corrida_detenida',period=cfg.period,country='MX',
            detail='Proceso incompleto o bloqueado; resultados conservados y otros países sin ejecutar.')
    if notifier is not None:
        outbox.flush(notifier)
    return int(rc or 0)

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--config',required=True)
    a=p.parse_args()
    os.chdir(ROOT)
    from .progress import DualOutput
    log_path = ROOT / 'logs' / 'golden_stack_MX_20261015.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open('a', encoding='utf-8', buffering=1) as log:
        with redirect_stdout(DualOutput(sys.stdout, log)), redirect_stderr(DualOutput(sys.stderr, log)):
            print('México | preparando catálogo, saldo y conexiones...', flush=True)
            result = run_mexico_job(a.config)
            print('México | proceso finalizado, código '+str(result), flush=True)
            return result

if __name__=='__main__':
    raise SystemExit(main())
