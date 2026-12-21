"""Wrapper: igual que `python -m gs_automation.sequential_cli --run`, pero SIN publicar.

Mide (pagado) y deja el checkpoint listo; la publicación se hace aparte tras
reparar/verificar (p. ej. goto variante B). Creado 2026-11-19 para retomar MX nov.
"""
import sys, functools
from gs_automation import sequential_cli
from gs_automation.sequential import SequentialOrchestrator

_orig_run = SequentialOrchestrator.run

@functools.wraps(_orig_run)
def _run_no_publish(self, **kw):
    kw['do_publish'] = False
    return _orig_run(self, **kw)

SequentialOrchestrator.run = _run_no_publish

if __name__ == '__main__':
    raise SystemExit(sequential_cli.main())
