"""Recuperación puntual W48 CO (aprobada por Vania 24/11/2026, widget t53s249:
"Recupera las 35 réplicas que faltan y luego publica la W48").

SOLO MEDICIÓN: do_publish=False (no publica ni carga a Supabase). Solo las unidades de
logs/weekly/cruce/w48_recovery_keys.json que sigan sin réplica válida en el checkpoint.
Hasta budget.max_attempts (2) intentos NUEVOS por unidad (límite acumulado = intentos
previos + 2, registrado una sola vez en el error protocol). Mismos topes (CO 9 / 6,
scope weekly_countries), ledger W48 por intento, fail-closed; no toca otros países.
"""
import functools, json, sys
from datetime import datetime, timezone
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gs_automation import sequential_cli
from gs_automation.sequential import SequentialOrchestrator
from gs_automation.planner import unit_key
from gs_automation.ledger import SpendLedger
from gs_automation.checkpoint import CheckpointStore, TERMINAL_OK
from gs_automation.error_protocol import ErrorProtocol

PERIOD = '2026-W48'
STATE = ROOT / 'state' / 'production'
REVISION = 'w48-co-recovery-20261124'
KEYS = set(json.loads((ROOT / 'logs/weekly/cruce/w48_recovery_keys.json').read_text()))
NEW_ATTEMPTS = 2

def grant():
    st = CheckpointStore(str(STATE)).load(PERIOD)
    led = SpendLedger(str(STATE))
    keys = {k for k in KEYS if (st.get(k) or {}).get('status') not in TERMINAL_OK}
    if not keys or not all(k.startswith(PERIOD + '|') and '|CO|' in k for k in keys):
        raise SystemExit('Nada que recuperar o llaves fuera de W48 CO')
    p = ErrorProtocol(str(STATE), PERIOD, 'CO', consecutive_limit=20, window_failure_limit=None)
    if p.pause:
        raise SystemExit(f'Pausa activa del protocolo de errores: {p.pause}; no se fuerza')
    grants = p.state.setdefault('targeted_retry_authorizations', {})
    if REVISION not in grants:
        limits = {k: led.attempts(PERIOD, k) + NEW_ATTEMPTS for k in sorted(keys)}
        p.state.setdefault('attempt_limits', {}).update(limits)
        grants[REVISION] = {'authorized_at': datetime.now(timezone.utc).isoformat(),
                            'unit_limits': limits,
                            'reason': 'Vania 24/11/2026 (t53s249): recuperar las 35 réplicas faltantes de W48 CO; solo medición'}
        p._save()
    return keys

RECOVERY_KEYS = grant()
print(f'W48 CO | recuperación puntual: {len(RECOVERY_KEYS)} unidades, hasta {NEW_ATTEMPTS} intentos nuevos c/u; sin publicar', file=sys.stderr, flush=True)

_orig_run = SequentialOrchestrator.run
_orig_exec = SequentialOrchestrator._execute_country

@functools.wraps(_orig_run)
def _run(self, **kw):
    kw['do_publish'] = False
    if kw.get('stop_after_country') != 'CO' or kw.get('resume_error_pause') is not None:
        raise SystemExit('La recuperación solo corre CO y no levanta pausas')
    return _orig_run(self, **kw)

@functools.wraps(_orig_exec)
def _exec(self, country, pending, *a, **kw):
    if country != 'CO':
        raise RuntimeError('La recuperación nunca mide otro país')
    return _orig_exec(self, country, [u for u in pending if unit_key(u) in RECOVERY_KEYS], *a, **kw)

SequentialOrchestrator.run = _run
SequentialOrchestrator._execute_country = _exec

if __name__ == '__main__':
    raise SystemExit(sequential_cli.main())
