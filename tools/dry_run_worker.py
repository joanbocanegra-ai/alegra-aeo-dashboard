#!/usr/bin/env python3
"""PRUEBA EN SECO (sin red, costo US$0): CLI real con cliente DataForSEO y DB simulados.

Se invoca igual que `gs_automation.sequential_cli` (mismos argumentos). Los fallos se
inyectan con el plan JSON de la variable GS_DRY_PLAN:
  calls_log      archivo jsonl (append+fsync) con CADA petición enviada (= posible cobro)
  fail           {"CO-002|google_aio|r01": N}  las N primeras peticiones fallan con 40101
  kill_at_call   n.º global de petición en la que el proceso muere con SIGKILL (una vez)
NO se usa en producción.
"""
import json
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.fakes import FakeDB, FakeDfsClient   # noqa: E402
import gs_automation.api as api                  # noqa: E402
import gs_automation.db_factory as dbf           # noqa: E402
import gs_automation.sequential_cli as cli       # noqa: E402

PLAN = json.load(open(os.environ['GS_DRY_PLAN']))


def _log(entry):
    with open(PLAN['calls_log'], 'a', encoding='utf-8') as f:
        f.write(json.dumps(entry) + '\n')
        f.flush()
        os.fsync(f.fileno())


def _history():
    try:
        return [json.loads(x) for x in open(PLAN['calls_log'], encoding='utf-8') if x.strip()]
    except FileNotFoundError:
        return []


def handler(engine, unit):
    key = f"{unit['prompt_id']}|{engine}|r{int(unit['replicate_id']):02d}"
    hist = _history()
    n_global = len(hist) + 1
    n_key = sum(1 for h in hist if h['key'] == key) + 1
    _log({'n': n_global, 'key': key, 'attempt_for_key': n_key, 'pid': os.getpid()})
    import time
    time.sleep(PLAN.get('delay_s', 0))
    kill_at = PLAN.get('kill_at_call')
    marker = PLAN['calls_log'] + '.killed'
    if kill_at and n_global >= kill_at and not os.path.exists(marker):
        open(marker, 'w').write('x')
        os.kill(os.getpid(), signal.SIGKILL)            # muere con la petición "en vuelo"
    if n_key <= PLAN.get('fail', {}).get(key, 0):
        return {'status': 'error', 'retryable': True,
                'message': '40101 Internal SE Server Error. (inyectado)'}
    return {'ok': True}


class DryClient(FakeDfsClient):
    def __init__(self, login=None, password=None, base_url=None, timeout=None, max_attempts=1):
        super().__init__(handler, balance=1000.0)
        self.max_attempts = 1


cli.load_credentials = lambda **kw: {'DATAFORSEO_LOGIN': 'x', 'DATAFORSEO_PASSWORD': 'x'}
api.DfsClient = DryClient
dbf.make_db_client = lambda *a, **k: FakeDB()
sys.exit(cli.main(sys.argv[1:]))
