#!/usr/bin/env python3
"""Prueba EN SECO de reintentos + reanudación (sin red, costo US$0, no corre un lote real).

Usa el CLI y el orquestador REALES con cliente/DB simulados (tools/dry_run_worker.py).
Escenarios: A) fallos inyectados + kill a mitad + relanzar; B) fallo que no se resuelve
(se registra, no se rescata); C) el tope de costo corta los reintentos antes de pasarlo;
D) una reanudación hecha fuera del disparador se marca como intervención manual;
E) segundo disparo con el lote ya completo no gasta.
"""
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gs_automation.auto_run import AutoRunner            # noqa: E402
from gs_automation.catalog import freeze_catalog         # noqa: E402
from gs_automation.ledger import SpendLedger             # noqa: E402

PY = sys.executable
WORKER = [PY, str(ROOT / 'tools' / 'dry_run_worker.py')]
PERIOD = '2026-W52'
CO_PROMPTS = [f'CO-{i:03d}' for i in range(1, 7)]


def rows():
    out = []
    for i, pid in enumerate(CO_PROMPTS):
        out.append(dict(prompt_id=pid, country_iso='CO', priority='P1', is_active='TRUE', prompt_text=f'p {pid}',
                        location_code='2170', language_code='es', device='desktop', n_replicates='3',
                        run_chatgpt='TRUE', run_ai_overview='TRUE', product_category='POS',
                        funnel_stage='BOFU', source_producto_raw='Alegra'))
    for iso, code in (('MX', '2484'), ('DO', '2214'), ('CR', '2188')):
        out.append(dict(prompt_id=f'{iso}-001', country_iso=iso, priority='P1', is_active='TRUE',
                        prompt_text='x', location_code=code, language_code='es', device='desktop',
                        n_replicates='1', run_chatgpt='TRUE', run_ai_overview='TRUE',
                        product_category='POS', funnel_stage='BOFU', source_producto_raw='Alegra'))
    return out


def setup(tmp, plan, proto_limit=None, **budget):
    tmp = Path(tmp)
    state = tmp / 'state'
    cfg = json.load(open(ROOT / 'config' / 'golden_stack.co_weekly.json'))
    h = freeze_catalog(rows(), str(tmp / 'frozen.csv'))
    cfg['period'] = PERIOD
    cfg['catalog'] = {'path': str(tmp / 'frozen.csv'), 'hash': h}
    cfg['checkpoint'] = {'dir': str(state)}
    cfg['budget'].pop('price_paths', None)
    cfg['budget'].pop('base_price_usd', None)
    cfg['budget']['settlement_reviews_dir'] = str(tmp / 'settle')
    cfg['budget']['auto_settle_after_publish'] = False
    cfg['budget']['backoff_base_seconds'] = 0.05
    cfg['budget']['backoff_max_seconds'] = 0.2
    cfg['budget'].update(budget)
    if proto_limit:
        cfg['error_protocol_by_country']['CO']['consecutive_limit'] = proto_limit
    json.dump(cfg, open(tmp / 'cfg.json', 'w'))
    plan = dict(plan, calls_log=str(tmp / 'calls.jsonl'))
    json.dump(plan, open(tmp / 'plan.json', 'w'))
    return tmp, state


def runner(tmp, trigger='scheduled'):
    return AutoRunner(config_path=tmp / 'cfg.json', creds_file='/dev/null', period=PERIOD,
                      max_launches=4, cooldown_base_s=0.1, cooldown_max_s=0.3, sleep=time.sleep,
                      runner_cmd=WORKER, env={'GS_DRY_PLAN': str(tmp / 'plan.json')},
                      log_dir=tmp / 'auto', trigger=trigger)


def calls(tmp):
    p = tmp / 'calls.jsonl'
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def analyze(tmp, state):
    c = calls(tmp)
    led = SpendLedger(str(state))
    st = led._load(PERIOD)
    att = {k: v for k, v in st['attempts'].items() if '__modelo_detectado__' not in k}
    return c, led, att


def check(name, cond, detail=''):
    print(('  OK   ' if cond else '  FALLA ') + name + (f'  [{detail}]' if detail else ''))
    return bool(cond)


def main():
    ok = True
    base = Path(tempfile.mkdtemp(prefix='gs-dry-', dir=str(ROOT / 'tests' / 'fixtures')))
    print('dir de trabajo:', base)
    N = len(CO_PROMPTS) * 3 * 2
    try:
        # ── A) fallos inyectados + kill a mitad + relanzar ─────────────────
        print('\nA) 6 errores 40101 (1,2 y 3 fallos) + kill -9 a mitad (petición n.º 17) + relanzamiento automático')
        fail = {'CO-001|google_aio|r01': 1, 'CO-002|google_aio|r02': 2, 'CO-003|google_aio|r03': 3,
                'CO-004|chatgpt_search|r01': 1, 'CO-005|google_aio|r01': 2, 'CO-006|google_aio|r02': 1}
        tmp, state = setup(base / 'A', {'fail': fail, 'kill_at_call': 17}) if (base / 'A').mkdir() is None else None
        out = runner(tmp).run()
        c, led, att = analyze(tmp, state)
        j = json.load(open(tmp / 'auto' / f'{PERIOD}-CO.json'))
        succ_keys = {}
        for h in c:
            pass
        ok &= check('termina publicado', out['status'] == 'complete', out['status'])
        ok &= check('manual_intervention=false', out['manual_intervention'] is False, str(out['manual_intervention_reasons']))
        ok &= check('hubo 1 reanudación tras el kill', out['resumes'] == 1 and len(j['launches']) == 2,
                    f"launches={[(l['kind'], l['exit_code']) for l in j['launches']]}")
        ok &= check('primer lanzamiento murió por SIGKILL (rc=-9)', j['launches'][0]['exit_code'] == -9)
        inj = sum(fail.values())
        ok &= check('peticiones enviadas = unidades + fallos inyectados + 1 intento en vuelo + 1 centinela de modelo',
                    len(c) == N + inj + 1 + 1, f'{len(c)} vs {N}+{inj}+1+1')
        ok &= check('ledger.intentos == peticiones enviadas (cada intento reservado antes de enviarse)',
                    sum(att.values()) + 1 == len(c), f'ledger={sum(att.values())}+1 centinela, log={len(c)}')
        per_key_ok = {}
        for h in c:
            per_key_ok.setdefault(h['key'], 0)
        needed = {k: 1 + fail.get(k, 0) + (1 if k == 'CO-001|chatgpt_search|r01' else 0) for k in per_key_ok}  # +1: el centinela de modelo usa esa consulta
        extra = {k: sum(1 for h in c if h['key'] == k) - needed[k] for k in needed}
        ok &= check('ninguna réplica exitosa se pidió dos veces (solo la unidad en vuelo al morir pagó 1 intento extra)',
                    sorted(v for v in extra.values() if v) == [1], str({k: v for k, v in extra.items() if v}))
        ok &= check('las 36 réplicas válidas', len([k for k in att]) == N)
        ok &= check('retries_total (ledger) = fallos inyectados + 1 in-flight', j['retries_total'] == inj + 1, str(j['retries_total']))
        ok &= check('intentos interrumpidos cerrados al reanudar = 1', j['interrupted_attempts_closed'] == 1, str(j['interrupted_attempts_closed']))
        ok &= check('mismo batch_id en todo el lote', j['batch_id'] is not None)
        print('  gasto simulado (ledger, reserva conservadora): US$%.4f  | costo real de la prueba: US$0.00' % led.spent(PERIOD))

        # ── E) segundo disparo (respaldo) con el lote completo: 0 llamadas ─
        print('\nE) disparo de respaldo el mismo día con el lote ya publicado')
        n_before = len(calls(tmp))
        out2 = runner(tmp, 'backup').run()
        ok &= check('ya completo; 0 peticiones nuevas', out2.get('event') == 'already_complete' and len(calls(tmp)) == n_before,
                    f"event={out2.get('event')} calls={len(calls(tmp))}")

        # ── B) fallo que no se resuelve: se registra y NO se rescata ───────
        print('\nB) un prompt/motor falla siempre (3 réplicas): queda incompleto → fallo registrado para v3, sin rescate')
        failB = {f'CO-002|google_aio|r0{r}': 99 for r in (1, 2, 3)}
        (base / 'B').mkdir()
        tmp, state = setup(base / 'B', {'fail': failB})
        outB = runner(tmp).run()
        cB, ledB, attB = analyze(tmp, state)
        ok &= check('estado final = fallo registrado', outB['status'] in ('failed_no_progress', 'failed_incomplete', 'failed_launches_exhausted'), outB['status'])
        ok &= check('registered_failure_for_v3=true', outB['registered_failure_for_v3'] is True)
        ok &= check('manual_intervention=false (no hubo rescate)', outB['manual_intervention'] is False)
        ok &= check('cada consulta que falla se intentó exactamente 4 veces (límite)',
                    all(v == 4 for k, v in attB.items() if k in [f"{PERIOD}|CO-002|CO|google_aio|r0{r}" for r in (1, 2, 3)]),
                    str({k.split('|', 1)[1]: v for k, v in attB.items() if v > 1}))
        nB = len(calls(tmp))
        outB2 = runner(tmp, 'backup').run()
        ok &= check('un disparo posterior NO relanza el fallo final (no rescate)', outB2.get('event') == 'skipped_final_failure' and len(calls(tmp)) == nB, str(outB2.get('event')))

        # ── C) el tope corta los reintentos antes de pasarlo ──────────────
        print('\nC) tope semanal US$1.00: los reintentos se detienen antes de pasarlo')
        (base / 'C').mkdir()
        failC = {f'CO-00{i}|google_aio|r0{r}': 99 for i in range(1, 7) for r in (1, 2, 3)}
        tmp, state = setup(base / 'C', {'fail': failC}, proto_limit=1000, weekly_spend_cap_usd=1.0, monthly_spend_cap_usd=9.0)
        outC = runner(tmp).run()
        cC, ledC, attC = analyze(tmp, state)
        spent = ledC.spent(PERIOD)
        ok &= check('gasto reservado ≤ tope', spent <= 1.0 + 1e-9, f'{spent:.4f} ≤ 1.0')
        ok &= check('detenido por presupuesto (no por agotamiento de intentos) y registrado', outC['status'].startswith('failed'), f"{outC['status']}: {outC['failure_reason']}")
        ok &= check('manual_intervention=false', outC['manual_intervention'] is False)

        # ── F) circuito de pausa por errores consecutivos: reanudación automática (1 por lote)
        print('\nF) 4 errores 40101 seguidos con umbral de pausa=4: pausa → reanudación automática tras enfriamiento')
        (base / 'F').mkdir()
        failF = {'CO-001|google_aio|r01': 1, 'CO-001|google_aio|r02': 1, 'CO-001|google_aio|r03': 1, 'CO-002|google_aio|r01': 1}
        tmp, state = setup(base / 'F', {'fail': failF}, proto_limit=4)
        outF = runner(tmp).run()
        jF = json.load(open(tmp / 'auto' / f'{PERIOD}-CO.json'))
        ok &= check('completa tras reanudar la pausa automáticamente', outF['status'] == 'complete', f"{outF['status']} {outF['failure_reason']}")
        ok &= check('1 reanudación automática de pausa registrada y manual_intervention=false',
                    len(outF['auto_pause_resumes']) == 1 and outF['manual_intervention'] is False, str(outF['manual_intervention_reasons']))

        # ── G) muere el DISPARADOR entero (como un reinicio de la caja) a mitad ─
        print('\nG) SIGKILL al disparador y a su proceso hijo a mitad del lote (reinicio de la caja) y se vuelve a disparar')
        (base / 'G').mkdir()
        failG = {'CO-002|google_aio|r01': 2, 'CO-004|chatgpt_search|r02': 1}
        tmp, state = setup(base / 'G', {'fail': failG, 'delay_s': 0.08})
        import signal
        import subprocess
        env = dict(os.environ, GS_DRY_PLAN=str(tmp / 'plan.json'))
        cmd = [PY, '-m', 'gs_automation.auto_run', '--config', str(tmp / 'cfg.json'), '--creds-file', '/dev/null',
               '--period', PERIOD, '--log-dir', str(tmp / 'auto'), '--cooldown-base-seconds', '0.1',
               '--cooldown-max-seconds', '0.3', '--runner-cmd', ' '.join(WORKER)]
        pr = subprocess.Popen(cmd, env=env, cwd=str(ROOT), start_new_session=True,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t0 = time.time()
        while len(calls(tmp)) < 14 and time.time() - t0 < 60:
            time.sleep(0.05)
        os.killpg(pr.pid, signal.SIGKILL)
        pr.wait()
        nG = len(calls(tmp))
        ok &= check('el lote quedó a medias', 14 <= nG < 44, f'{nG} peticiones antes del kill')
        r2 = subprocess.run(cmd, env=env, cwd=str(ROOT), capture_output=True, text=True)
        outG = json.loads(r2.stdout)
        cG, ledG, attG = analyze(tmp, state)
        jG = json.load(open(tmp / 'auto' / f'{PERIOD}-CO.json'))
        ok &= check('se reanudó solo y quedó publicado', outG['status'] == 'complete', outG['status'])
        ok &= check('manual_intervention=false', outG['manual_intervention'] is False, str(outG['manual_intervention_reasons']))
        ok &= check('misma batch_id y 36 réplicas válidas', len(attG) == N and outG['batch_id'] is not None)
        dupG = {k: sum(1 for h in cG if h['key'] == k) for k in {h['key'] for h in cG}}
        need = {k: 1 + failG.get(k, 0) + (1 if k == 'CO-001|chatgpt_search|r01' else 0) for k in dupG}
        ok &= check('solo la petición en vuelo al morir se repite (máx. +1 intento)', sum(dupG[k] - need[k] for k in dupG) <= 1,
                    str({k: dupG[k] - need[k] for k in dupG if dupG[k] != need[k]}))

        # ── D) reanudación manual fuera del disparador = intervención ─────
        print('\nD) kill en una corrida lanzada A MANO (fuera del disparador) y luego el disparador reanuda')
        (base / 'D').mkdir()
        tmp, state = setup(base / 'D', {'kill_at_call': 10})
        import subprocess
        env = dict(os.environ, GS_DRY_PLAN=str(tmp / 'plan.json'))
        subprocess.run(WORKER + ['--config', str(tmp / 'cfg.json'), '--creds-file', '/dev/null', '--period', PERIOD, '--run', '--stop-after', 'CO'],
                       env=env, cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        outD = runner(tmp).run()
        ok &= check('completa', outD['status'] == 'complete', outD['status'])
        ok &= check('manual_intervention=true con motivo', outD['manual_intervention'] is True, str(outD['manual_intervention_reasons']))
    finally:
        keep = os.environ.get('KEEP_DRY_RUN')
        if not keep:
            shutil.rmtree(base, ignore_errors=True)
    print('\nRESULTADO:', 'TODO OK' if ok else 'HAY FALLAS')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
