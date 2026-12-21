#!/usr/bin/env python3
"""Disparo AUTOMÁTICO de la corrida semanal (Golden Stack CO): sin intervención manual.

Qué hace (idempotente; se puede disparar N veces el mismo día):
  1. Resuelve el periodo (`current-week` = semana ISO en hora Colombia) y toma un
     lock de instancia única (dos disparos —principal y respaldo— no se pisan).
  2. Si el lote del periodo ya está PUBLICADO → no hace nada (0 llamadas, 0 costo).
  3. Si hay un lote INCOMPLETO (batch_id ya asignado, sin publicar, sin fallo final
     registrado) lo REANUDA con el mismo batch_id: el checkpoint/ledger saltan lo
     hecho y solo se piden las réplicas faltantes. No empieza otro lote.
  4. Lanza `sequential_cli --run` (con `--prepare` gratuito antes). Si el proceso
     muere (kill/reinicio de la caja) o queda incompleto por errores transitorios,
     relanza con espera exponencial hasta `--max-launches`. Los reintentos por
     consulta (hasta budget.max_attempts, con espera exponencial entre rondas) y el
     tope de costo viven en el orquestador: cada intento se reserva en el ledger
     ANTES de enviarse y, si pasaría el tope, NO se envía.
  5. Bitácora durable `logs/weekly/auto/<periodo>-CO.json` con `manual_intervention`,
     reintentos y reanudaciones contados. Si al final queda incompleto se registra
     `status=failed_*` y `registered_failure_for_v3=true`; NO se rescata a mano
     (un fallo final no se vuelve a lanzar solo).

`manual_intervention` se calcula, no se declara: es true si en el ledger hay intentos
que este disparador no lanzó (p. ej. tools/recover_*.py), si hay una autorización de
pausa de errores que no emitió el disparador, o si existe el marcador
`state/production/manual-intervention-<periodo>-CO.json`.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .batchid import BatchIdAllocator
from .checkpoint import CheckpointStore
from .ledger import SpendLedger, _atomic_write
from .lock import LockBusy, SingleInstanceLock
from .periods import current_week, is_valid_period, is_weekly, week_range

ROOT = Path(__file__).resolve().parents[1]
COUNTRY = 'CO'
# Estados finales: el disparador no los reintenta (se registran para la v3).
FINAL_FAIL = ('failed_incomplete', 'failed_blocked', 'failed_no_progress', 'failed_launches_exhausted')
NON_RESUMABLE_REASONS = {'blocked_budget', 'blocked_balance', 'cost_deviation', 'archive_error',
                         'price_mismatch', 'unknown_balance', 'db_not_ready', 'publish_blocked',
                         'fatal'}


def _now():
    return datetime.now(timezone.utc)


def _iso(dt=None):
    return (dt or _now()).isoformat(timespec='seconds')


def parse_result_json(text: str):
    """Extrae el JSON final de la salida del CLI (puede haber líneas de progreso antes)."""
    dec = json.JSONDecoder()
    starts = [0] if text.lstrip().startswith('{') else []
    pos = 0
    while True:
        i = text.find('\n{', pos)
        if i < 0:
            break
        starts.append(i + 1)
        pos = i + 1
    for i in starts:
        try:
            obj, _ = dec.raw_decode(text[i:].lstrip())
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    return None


class Journal:
    def __init__(self, path: Path, period: str):
        self.path = Path(path)
        try:
            self.doc = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            self.doc = {
                'version': 1, 'period': period, 'country': COUNTRY, 'batch_id': None,
                'status': 'new', 'created_at': _iso(), 'triggers': [], 'launches': [],
                'driver_attempts_total': 0, 'attempts_total': 0, 'retries_total': 0,
                'retry_rounds_total': 0, 'resumes': 0, 'interrupted_attempts_closed': 0,
                'auto_pause_resumes': [], 'manual_intervention': False,
                'manual_intervention_reasons': [], 'registered_failure_for_v3': False,
                'failure_reason': None}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(str(self.path), json.dumps(self.doc, ensure_ascii=False, indent=2))

    def __getitem__(self, k):
        return self.doc[k]

    def __setitem__(self, k, v):
        self.doc[k] = v


class AutoRunner:
    def __init__(self, *, config_path, creds_file, period='current-week', max_launches=4,
                 cooldown_base_s=300.0, cooldown_max_s=1800.0, deadline_hours=8.0,
                 max_auto_pause_resumes=1, sleep=None, runner_cmd=None, env=None, now=None,
                 log_dir=None, trigger='scheduled'):
        self.config_path = str(config_path)
        self.creds_file = creds_file
        self.max_launches = max_launches
        self.cooldown_base_s = cooldown_base_s
        self.cooldown_max_s = cooldown_max_s
        self.deadline = _now() + timedelta(hours=deadline_hours)
        self.max_auto_pause_resumes = max_auto_pause_resumes
        self.sleep = sleep or time.sleep
        self.runner_cmd = runner_cmd or [sys.executable, '-m', 'gs_automation.sequential_cli']
        self.env = dict(os.environ, **(env or {}))
        self.trigger = trigger
        with open(self.config_path, encoding='utf-8-sig') as f:
            doc = json.load(f)
        self.ckpt_dir = (doc.get('checkpoint') or {}).get('dir') or str(ROOT / 'state' / 'production')
        self.cap_weekly = (doc.get('budget') or {}).get('weekly_spend_cap_usd')
        self.log_dir = Path(log_dir or ROOT / 'logs' / 'weekly' / 'auto')
        self.checkpoint = CheckpointStore(self.ckpt_dir)
        self.ledger = SpendLedger(self.ckpt_dir)
        self.allocator = BatchIdAllocator(os.path.join(self.ckpt_dir, 'batches.json'))
        self.requested_period = period
        self.now = now

    # ── utilidades de estado ─────────────────────────────────────────────
    def _journal_path(self, period):
        return self.log_dir / f'{period}-{COUNTRY}.json'

    def _is_final(self, period):
        try:
            d = json.loads(self._journal_path(period).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return False
        return d.get('status') in FINAL_FAIL

    def resolve_period(self):
        """Periodo a trabajar: el pedido, o un lote semanal INCOMPLETO reanudable, o la semana actual."""
        req = self.requested_period
        target = current_week(self.now) if req == 'current-week' else req
        if not is_valid_period(target) or not is_weekly(target):
            raise SystemExit(f'periodo semanal inválido: {req!r}')
        if req != 'current-week':
            return target, 'explicit'
        today = (self.now or _now()).astimezone(timezone(timedelta(hours=-5))).date()
        for key in sorted(self.allocator._load(), reverse=True):
            period, _, country = key.partition('|')
            if country != COUNTRY or not is_weekly(period) or period == target:
                continue
            monday, _ = week_range(period)
            if (today - monday).days > 10:
                continue
            if self.checkpoint.is_country_published(period, COUNTRY) or self._is_final(period):
                continue
            return period, 'resume_previous_week_incomplete'
        return target, 'current_week'

    def _ledger_attempts_total(self, period):
        st = self.ledger._load(period)
        return sum(int(v) for k, v in st['attempts'].items() if '__modelo_detectado__' not in k)

    def _retries_from_ledger(self, period):
        st = self.ledger._load(period)
        return sum(max(0, int(v) - 1) for k, v in st['attempts'].items()
                   if '__modelo_detectado__' not in k)

    def _sentinel_attempts(self, period):
        st = self.ledger._load(period)
        return sum(int(v) for k, v in st['attempts'].items() if '__modelo_detectado__' in k)

    def _protocol_state(self, period):
        p = Path(self.ckpt_dir) / f'error-protocol-{period}-{COUNTRY}.json'
        try:
            return json.loads(p.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def detect_manual(self, j: Journal, period):
        reasons = []
        total = self._ledger_attempts_total(period) + self._sentinel_attempts(period)
        outside = total - int(j['driver_attempts_total'])
        if outside > 0:
            reasons.append(f'{outside} intento(s) en el ledger que este disparador no lanzó')
        auto_ids = {r['pause_id'] for r in j['auto_pause_resumes']}
        for h in self._protocol_state(period).get('resume_history', []):
            if h.get('id') not in auto_ids:
                reasons.append(f"pausa de errores {h.get('id')} reanudada fuera del disparador")
        marker = Path(self.ckpt_dir) / f'manual-intervention-{period}-{COUNTRY}.json'
        if marker.exists():
            reasons.append('marcador manual-intervention presente')
        return reasons

    # ── subprocesos ──────────────────────────────────────────────────────
    def _cli(self, period, mode_args, out_path):
        cmd = self.runner_cmd + ['--config', self.config_path, '--creds-file', self.creds_file,
                                 '--period', period] + mode_args
        with open(str(out_path) + '.out', 'w', encoding='utf-8') as so, \
                open(str(out_path) + '.err', 'w', encoding='utf-8') as se:
            proc = subprocess.run(cmd, stdout=so, stderr=se, cwd=str(ROOT), env=self.env)
        text = Path(str(out_path) + '.out').read_text(encoding='utf-8', errors='replace')
        return proc.returncode, parse_result_json(text)

    def _prepare(self, period, tag):
        """`--prepare` es GRATUITO (GET de saldo/precios): se reintenta con espera si falla."""
        last = (None, None)
        for n in range(1, 4):
            rc, doc = self._cli(period, ['--prepare'], self.log_dir / f'prepare-{tag}-{n}')
            if rc == 0 and doc and 'countries' in doc:
                return doc
            last = (rc, doc)
            self.sleep(30 * 2 ** (n - 1))
        return {'_prepare_failed': True, 'rc': last[0]}

    def _cooldown(self, n):
        return min(self.cooldown_max_s, self.cooldown_base_s * 2 ** max(0, n - 1))

    # ── flujo principal ──────────────────────────────────────────────────
    def run(self) -> dict:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        os.makedirs(self.ckpt_dir, exist_ok=True)
        try:
            lock = SingleInstanceLock(os.path.join(self.ckpt_dir, f'auto-run-{COUNTRY}.lock'))
            lock.acquire()
        except LockBusy:
            return self._index({'event': 'skipped_other_trigger_running', 'trigger': self.trigger})
        try:
            return self._run_locked()
        finally:
            lock.release()

    def _index(self, rec):
        rec = dict(rec, at=_iso())
        with open(self.log_dir / 'INDEX.jsonl', 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
            f.flush()
            os.fsync(f.fileno())
        return rec

    def _finish(self, j: Journal, status, reason=None, exit_code=0):
        j['status'] = status
        j['ended_at'] = _iso()
        j['failure_reason'] = reason
        j['registered_failure_for_v3'] = status in FINAL_FAIL
        j['manual_intervention_reasons'] = sorted(set(j['manual_intervention_reasons']))
        j['manual_intervention'] = bool(j['manual_intervention_reasons'])
        j['spent_usd'] = round(self.ledger.spent(j['period']), 6)
        j['weekly_cap_usd'] = self.cap_weekly
        j['operation_criterion'] = ('SIN intervención manual' if not j['manual_intervention']
                                    else 'CON intervención manual')
        if status in FINAL_FAIL:
            j['note'] = 'Fallo registrado como dato para la v3; NO se rescata a mano.'
        j['batch_id'] = self.allocator.get(j['period'], COUNTRY) or j.get('batch_id')
        j.save()
        out = {k: j[k] for k in ('period', 'country', 'batch_id', 'status', 'failure_reason',
                                 'manual_intervention', 'manual_intervention_reasons',
                                 'resumes', 'attempts_total', 'retries_total',
                                 'retry_rounds_total', 'interrupted_attempts_closed',
                                 'auto_pause_resumes', 'registered_failure_for_v3', 'spent_usd')}
        out['launches'] = len(j['launches'])
        if j.doc.get('publish_exclusion') is not None:
            pe = j.doc['publish_exclusion']
            out['publish_exclusion'] = {'status': pe.get('status'), 'reason': pe.get('reason'),
                                        'excluded_pairs': [f"{p['prompt_id']}/{p['engine']}"
                                                           for p in pe.get('excluded_pairs', [])]}
        out['exit_code'] = exit_code
        self._index(dict(out, event='finished', trigger=self.trigger))
        return out

    def _try_publish_exclusion(self, j: Journal, period):
        """CO semanal desde 2026-W52 (Vania, 15/12/2026): regla de exclusión como MX.

        Solo se llama cuando el lote quedó incompleto y sin intentos disponibles. Si la
        política está activa y la exclusión es elegible (pocos pares prompt×motor bajo el
        mínimo, intentos agotados) y la compuerta de publicación pasa, publica sin esos
        pares y cierra como ``complete_with_exclusion``. Si no aplica o no publica,
        devuelve None y el llamador registra ``failed_no_progress`` como antes.
        """
        try:
            from . import co_weekly_publish_exclusion as cpe
            with open(self.config_path, encoding='utf-8-sig') as f:
                pol = cpe.policy_from_document(json.load(f))
            if not cpe.policy_active(pol, period):
                return None
            res = cpe.apply(self.config_path, period, self.creds_file)
        except Exception as exc:  # nunca convierte un fallo registrado en otra cosa
            from .sanitize import sanitize_text
            res = {'status': 'error', 'error': sanitize_text(type(exc).__name__ + ': ' + str(exc), max_len=400)}
        j.doc['publish_exclusion'] = {k: v for k, v in res.items() if k != 'publication'}
        if res.get('status') == 'published_with_exclusion' and self.checkpoint.is_country_published(period, COUNTRY):
            pairs = ', '.join(f"{p['prompt_id']}/{p['engine']}" for p in res.get('excluded_pairs', []))
            j['manual_intervention_reasons'] += self.detect_manual(j, period)
            j['note_exclusion'] = f'Publicado con exclusión de pares sin dato: {pairs}.'
            return self._finish(j, 'complete_with_exclusion', None, 0)
        j.save()
        return None

    def _run_locked(self) -> dict:
        period, how = self.resolve_period()
        j = Journal(self._journal_path(period), period)
        j['triggers'].append({'at': _iso(), 'trigger': self.trigger, 'resolved': how})
        j['batch_id'] = self.allocator.get(period, COUNTRY)

        if self.checkpoint.is_country_published(period, COUNTRY):
            if j['status'] not in ('complete', 'complete_with_exclusion'):
                # Publicado sin que el disparador lo viera (p. ej. a mano): se anota.
                j['manual_intervention_reasons'] += self.detect_manual(j, period)
                j['status'] = 'complete'
            j['ended_at'] = j.doc.get('ended_at') or _iso()
            j.save()
            keep = 'complete_with_exclusion' if j['status'] == 'complete_with_exclusion' else 'complete'
            out = self._finish(j, keep, exit_code=0)
            return dict(out, event='already_complete', calls=0)
        if j['status'] in FINAL_FAIL:
            j.save()
            return self._index({'event': 'skipped_final_failure', 'period': period,
                                'status': j['status'], 'note': 'No se rescata solo ni a mano.'})

        if j['status'] == 'running':
            # El disparador anterior murió (kill/reinicio de la caja): se reanuda.
            j['triggers'][-1]['note'] = 'journal quedó en running: reanudación tras caída'
            for L in j['launches']:
                if 'ended_at' not in L and L.get('kind') != 'skip':
                    # Lanzamiento cortado junto con el disparador: sus intentos son del disparador.
                    now_total = self._ledger_attempts_total(period) + self._sentinel_attempts(period)
                    L.update(ended_at=_iso(), exit_code=None, interrupted_with_driver=True,
                             attempts=now_total - int(L.get('ledger_attempts_before', now_total)))
                    j['driver_attempts_total'] = now_total
                    j['resumes_after_driver_death'] = j.doc.get('resumes_after_driver_death', 0) + 1
        j['status'] = 'running'
        j['started_at'] = j.doc.get('started_at') or _iso()
        j.save()

        pause_to_resume = None
        n_launch_this_trigger = 0
        while True:
            if n_launch_this_trigger >= self.max_launches:
                return self._finish(j, 'failed_launches_exhausted',
                                    f'{self.max_launches} lanzamientos en este disparo sin publicar', 20)
            if _now() > self.deadline:
                return self._finish(j, 'failed_launches_exhausted', 'deadline del disparo', 20)

            # Intervención manual detectada ANTES de lanzar (lo que pasó desde el último cierre).
            j['manual_intervention_reasons'] += self.detect_manual(j, period)
            j['driver_attempts_total'] = (self._ledger_attempts_total(period)
                                          + self._sentinel_attempts(period))  # re-base: no contar dos veces

            tag = f"{period}-{_now().strftime('%Y%m%dT%H%M%S')}"
            prep = self._prepare(period, tag)
            if prep.get('_prepare_failed'):
                return self._finish(j, 'failed_blocked', f"prepare falló (rc={prep.get('rc')}) tras 3 intentos", 10)
            co = prep['countries'].get(COUNTRY, {})
            if co.get('would_skip'):
                j['launches'].append({'at': _iso(), 'kind': 'skip', 'reason': 'semana ya medida (guardia anti re-pago)'})
                return self._finish(j, 'complete', None, 0)
            if co.get('collection_preflight_ok') is not True:
                return self._finish(j, 'failed_blocked',
                                    'collection_preflight_ok=false (saldo/presupuesto/insumos); no se corre', 10)

            before = self._ledger_attempts_total(period) + self._sentinel_attempts(period)
            mode = 'fresh' if (n_launch_this_trigger == 0 and not j['launches'] and before == 0) else 'resume'
            args = ['--run', '--stop-after', COUNTRY]
            if pause_to_resume:
                args += ['--resume-error-pause', pause_to_resume]
                j['auto_pause_resumes'].append({'pause_id': pause_to_resume, 'at': _iso(),
                                                'authorized_by': 'auto_run (política: 1 por lote)'})
            L = {'n': len(j['launches']) + 1, 'kind': mode, 'started_at': _iso(),
                 'ledger_attempts_before': before, 'resume_error_pause': bool(pause_to_resume)}
            j['launches'].append(L)
            if mode == 'resume':
                j['resumes'] += 1
            j.save()
            pause_to_resume = None

            rc, res = self._cli(period, args, self.log_dir / f'run-{tag}-{L["n"]}')
            n_launch_this_trigger += 1
            after = self._ledger_attempts_total(period) + self._sentinel_attempts(period)
            L.update(ended_at=_iso(), exit_code=rc, attempts=after - before)
            j['driver_attempts_total'] = after
            j['attempts_total'] = after
            j['batch_id'] = self.allocator.get(period, COUNTRY)
            c = ((res or {}).get('countries') or [{}])[-1] if res else {}
            L.update(halted=bool((res or {}).get('halted')), reason=(res or {}).get('reason'),
                     result_found=res is not None)
            if isinstance(c.get('retry_rounds'), int):
                j['retry_rounds_total'] += c['retry_rounds']
            if isinstance(c.get('interrupted_attempts_closed'), int):
                j['interrupted_attempts_closed'] += c['interrupted_attempts_closed']
            # Reintentos desde el ledger (robusto a kills: cuenta intentos 2.º en adelante).
            j['retries_total'] = self._retries_from_ledger(period)
            L['retries_total_after'] = j['retries_total']
            j.save()

            if self.checkpoint.is_country_published(period, COUNTRY):
                j['manual_intervention_reasons'] += self.detect_manual(j, period)
                return self._finish(j, 'complete', None, 0)

            reason = (res or {}).get('reason')
            if res is None:
                # Proceso muerto (kill/OOM/reinicio) sin resultado: se reanuda con el mismo batch.
                err = Path(str(self.log_dir / f'run-{tag}-{L["n"]}') + '.err').read_text(errors='replace')
                if 'lock ocupado' in err:
                    j['launches'].pop()
                    j['resumes'] = max(0, j['resumes'] - (1 if mode == 'resume' else 0))
                    j.save()
                    return self._index({'event': 'skipped_run_lock_busy', 'period': period})
                if rc in (2, 3, 5, 6):
                    return self._finish(j, 'failed_blocked',
                                        f'salida {rc} sin resultado (config/credenciales/fatal/preflight/estado); no se reintenta', 20)
                L['note'] = 'sin resultado (proceso interrumpido): se reanuda'
            elif reason == 'error_protocol':
                if len(j['auto_pause_resumes']) >= self.max_auto_pause_resumes:
                    return self._finish(j, 'failed_incomplete',
                                        'pausa de errores repetida: se agotó la reanudación automática (1 por lote)', 20)
                pid = (self._protocol_state(period).get('pause') or {}).get('id')
                if not pid:
                    return self._finish(j, 'failed_incomplete', 'pausa de errores sin id', 20)
                pause_to_resume = pid
                L['note'] = 'pausa de errores: reanudación automática tras enfriamiento'
            elif reason in NON_RESUMABLE_REASONS:
                return self._finish(j, 'failed_blocked', f'detenido por {reason}; no se rescata a mano', 20)
            elif reason == 'incomplete':
                if L['attempts'] <= 0:
                    excl = self._try_publish_exclusion(j, period)
                    if excl is not None:
                        return excl
                    return self._finish(j, 'failed_no_progress',
                                        'incompleto y sin intentos disponibles (límite por consulta agotado)', 20)
            else:
                return self._finish(j, 'failed_incomplete', f'estado inesperado: {reason}', 20)

            if n_launch_this_trigger >= self.max_launches:
                return self._finish(j, 'failed_launches_exhausted',
                                    f'{self.max_launches} lanzamientos sin publicar', 20)
            wait = self._cooldown(n_launch_this_trigger)
            L['cooldown_before_next_s'] = wait
            j.save()
            self.sleep(wait)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--config', default=str(ROOT / 'config' / 'golden_stack.co_weekly.json'))
    ap.add_argument('--creds-file', default='/home/box/.secrets/golden-stack-credenciales.txt')
    ap.add_argument('--period', default='current-week')
    ap.add_argument('--max-launches', type=int, default=4)
    ap.add_argument('--cooldown-base-seconds', type=float, default=300.0)
    ap.add_argument('--cooldown-max-seconds', type=float, default=1800.0)
    ap.add_argument('--deadline-hours', type=float, default=8.0)
    ap.add_argument('--trigger', default='scheduled', help='etiqueta: scheduled | backup | …')
    ap.add_argument('--log-dir', default=None)
    ap.add_argument('--runner-cmd', default=None, help='(pruebas) comando alterno del CLI, separado por espacios')
    args = ap.parse_args(argv)
    runner = AutoRunner(
        config_path=args.config, creds_file=args.creds_file, period=args.period,
        max_launches=args.max_launches, cooldown_base_s=args.cooldown_base_seconds,
        cooldown_max_s=args.cooldown_max_seconds, deadline_hours=args.deadline_hours,
        trigger=args.trigger, log_dir=args.log_dir,
        runner_cmd=args.runner_cmd.split() if args.runner_cmd else None)
    out = runner.run()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return int(out.get('exit_code', 0) or 0)


if __name__ == '__main__':
    raise SystemExit(main())
