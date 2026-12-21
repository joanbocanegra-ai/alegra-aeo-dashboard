#!/usr/bin/env python3
"""Disparo AUTOMÁTICO de corridas MENSUALES de Golden Stack (DO, CR, MX) con reanudación.

Módulo aparte de `gs_automation.auto_run` (CO semanal, que queda intacto). Misma lógica
de reanudación, sin la exclusión de publicación semanal de CO ni la resolución de
"semana anterior incompleta".

Qué hace (idempotente; se puede disparar N veces para el mismo país/periodo):
  1. Valida `--country {DO,CR,MX}` y `--period YYYY-MM` (obligatorios) y toma un lock
     propio por país: `<checkpoint.dir>/auto-run-<PAÍS>.lock`.
  2. Si el país ya está PUBLICADO en el periodo → no hace nada (0 llamadas, 0 costo).
  3. Si el lote quedó INCOMPLETO (batch_id asignado, sin publicar, sin fallo final)
     lo REANUDA con el mismo batch_id: checkpoint/ledger saltan lo hecho.
  4. Antes de cada lanzamiento corre `sequential_cli --prepare` (GRATUITO) y solo
     lanza `--run` (PAGADO) si `countries.<PAÍS>.collection_preflight_ok == true`.
     Pasa siempre `--period <YYYY-MM> --stop-after <PAÍS>` al CLI.
  5. Si el proceso hijo muere o queda incompleto por errores transitorios, relanza
     con espera exponencial hasta `--max-launches` (4) y dentro de `--max-hours` (8).
  6. Bitácora durable `logs/monthly/auto/<periodo>-<PAÍS>.json` (+ INDEX.jsonl).
     Si al final queda incompleto se registra `status=failed_*`; un fallo final no
     se vuelve a lanzar solo.

Guardas propias de mensuales:
  * `--stop-after X` ejecuta todos los países ANTERIORES a X en `scope.order` de la
    config. Si alguno de esos países previos no está publicado en el periodo, se
    detiene con `failed_blocked` ANTES de `--prepare`/`--run` (evita pagar otro país).
  * Si la config tiene un `checkpoint.dir` distinto de `state/production` y NO se usó
    `--runner-cmd`, se rechaza: así una prueba con estado temporal nunca cae al CLI real.
  * `--dry-run`: exige `--runner-cmd` (nunca ejecuta el CLI real).
  * `run.lock` ocupado por otra corrida → `skipped_run_lock_busy` sin pisarla.

NO envía alertas: la vigilancia/alerta al dueño es responsabilidad aparte
(skill golden-stack-traspasos + tools/gs_status.py).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .batchid import BatchIdAllocator
from .checkpoint import CheckpointStore
from .ledger import SpendLedger, _atomic_write
from .lock import LockBusy, SingleInstanceLock

ROOT = Path(__file__).resolve().parents[1]
MONTHLY_COUNTRIES = ('DO', 'CR', 'MX')
PERIOD_RE = re.compile(r'^\d{4}-(0[1-9]|1[0-2])$')
DEFAULT_CONFIG = {
    'DO': ROOT / 'config' / 'golden_stack.do_cr_202612_box.json',
    'CR': ROOT / 'config' / 'golden_stack.do_cr_202612_box.json',
    'MX': ROOT / 'config' / 'golden_stack.mx_only_202612_box.json',
}
PRODUCTION_STATE = (ROOT / 'state' / 'production').resolve()
DEFAULT_LOG_DIR = ROOT / 'logs' / 'monthly' / 'auto'
# Estados finales: el disparador no los reintenta (se registran para la v3).
FINAL_FAIL = ('failed_incomplete', 'failed_blocked', 'failed_no_progress', 'failed_launches_exhausted')
NON_RESUMABLE_REASONS = {'blocked_budget', 'blocked_balance', 'cost_deviation', 'archive_error',
                         'price_mismatch', 'unknown_balance', 'db_not_ready', 'publish_blocked',
                         'fatal'}


class UsageError(ValueError):
    pass


def _now():
    return datetime.now(timezone.utc)


def _iso(dt=None):
    return (dt or _now()).isoformat(timespec='seconds')


def valid_monthly_period(period) -> bool:
    return isinstance(period, str) and bool(PERIOD_RE.match(period))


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
    def __init__(self, path: Path, period: str, country: str):
        self.path = Path(path)
        try:
            self.doc = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            self.doc = {
                'version': 1, 'kind': 'monthly_auto_run', 'period': period, 'country': country,
                'batch_id': None,
                'status': 'new', 'created_at': _iso(), 'triggers': [], 'launches': [],
                'driver_attempts_total': 0, 'attempts_total': 0, 'retries_total': 0,
                'retry_rounds_total': 0, 'resumes': 0, 'interrupted_attempts_closed': 0,
                'auto_pause_resumes': [], 'manual_intervention': False,
                'manual_intervention_reasons': [], 'registered_failure_for_v3': False,
                'failure_reason': None}
        self.doc.setdefault('auto_pause_resumes', [])
        self.doc.setdefault('manual_intervention_reasons', [])
        self.doc.setdefault('launches', [])
        self.doc.setdefault('driver_attempts_total', 0)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(str(self.path), json.dumps(self.doc, ensure_ascii=False, indent=2))

    def __getitem__(self, k):
        return self.doc[k]

    def __setitem__(self, k, v):
        self.doc[k] = v


class MonthlyAutoRunner:
    def __init__(self, *, country, period, config_path=None, creds_file=None, max_launches=4,
                 cooldown_base_s=300.0, cooldown_max_s=1800.0, max_hours=8.0,
                 max_auto_pause_resumes=1, sleep=None, runner_cmd=None, env=None,
                 log_dir=None, label='manual', dry_run=False):
        if country not in MONTHLY_COUNTRIES:
            raise UsageError(f'país no admitido para mensuales: {country!r} (solo DO, CR, MX)')
        if not valid_monthly_period(period):
            raise UsageError(f'periodo mensual inválido: {period!r} (se exige YYYY-MM)')
        self.country = country
        self.period = period
        self.config_path = str(config_path or DEFAULT_CONFIG[country])
        self.creds_file = creds_file or '/home/box/.secrets/golden-stack-credenciales.txt'
        self.max_launches = int(max_launches)
        if self.max_launches < 1:
            raise UsageError('--max-launches debe ser >= 1')
        self.cooldown_base_s = cooldown_base_s
        self.cooldown_max_s = cooldown_max_s
        self.max_hours = float(max_hours)
        if self.max_hours <= 0:
            raise UsageError('--max-hours debe ser > 0')
        self.deadline = _now() + timedelta(hours=self.max_hours)
        self.max_auto_pause_resumes = max_auto_pause_resumes
        self.sleep = sleep or time.sleep
        if dry_run and not runner_cmd:
            raise UsageError('--dry-run exige --runner-cmd (nunca ejecuta el CLI real)')
        self.dry_run = bool(dry_run or runner_cmd)
        self.runner_cmd = list(runner_cmd) if runner_cmd else [sys.executable, '-m', 'gs_automation.sequential_cli']
        self.env = dict(os.environ, **(env or {}))
        self.trigger = label or 'manual'
        try:
            with open(self.config_path, encoding='utf-8-sig') as f:
                doc = json.load(f)
        except (OSError, ValueError) as e:
            raise UsageError(f'no se pudo leer la config {self.config_path}: {e}')
        self.config_period = doc.get('period')
        scope = doc.get('scope') or {}
        self.order = list(scope.get('order') or scope.get('countries') or [])
        if country not in self.order:
            raise UsageError(f'la config {self.config_path} no incluye {country} en scope.order')
        ckpt = (doc.get('checkpoint') or {}).get('dir') or str(PRODUCTION_STATE)
        if not os.path.isabs(ckpt):
            ckpt = str(ROOT / ckpt)
        self.ckpt_dir = ckpt
        if Path(self.ckpt_dir).resolve() != PRODUCTION_STATE and not runner_cmd:
            raise UsageError(f'la config apunta a un estado no productivo ({self.ckpt_dir}); '
                             'solo se permite junto con --runner-cmd (pruebas)')
        self.monthly_cap = (doc.get('budget') or {}).get('monthly_spend_cap_usd')
        self.log_dir = Path(log_dir or DEFAULT_LOG_DIR)
        self.checkpoint = CheckpointStore(self.ckpt_dir)
        self.ledger = SpendLedger(self.ckpt_dir)
        self.allocator = BatchIdAllocator(os.path.join(self.ckpt_dir, 'batches.json'))

    # ── utilidades de estado ─────────────────────────────────────────────
    def _journal_path(self):
        return self.log_dir / f'{self.period}-{self.country}.json'

    def _country_attempts(self, period):
        """Intentos del ledger SOLO de este país (el ledger mensual agrega DO+CR+MX)."""
        st = self.ledger._load(period)
        out = {}
        for k, v in st['attempts'].items():
            parts = k.split('|')
            if len(parts) >= 5 and parts[2] == self.country:
                out[k] = int(v)
        return out

    def _ledger_attempts_total(self, period):
        return sum(v for k, v in self._country_attempts(period).items() if '__modelo_detectado__' not in k)

    def _retries_from_ledger(self, period):
        return sum(max(0, v - 1) for k, v in self._country_attempts(period).items()
                   if '__modelo_detectado__' not in k)

    def _sentinel_attempts(self, period):
        return sum(v for k, v in self._country_attempts(period).items() if '__modelo_detectado__' in k)

    def _spent_country(self, period):
        try:
            st = self.ledger._load(period)
            return round(float((st.get('by_country') or {}).get(self.country, 0.0)), 6)
        except Exception:
            return None

    def _protocol_state(self, period):
        p = Path(self.ckpt_dir) / f'error-protocol-{period}-{self.country}.json'
        try:
            return json.loads(p.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def _is_published(self, country=None):
        return self.checkpoint.is_country_published(self.period, country or self.country)

    def unpublished_predecessors(self):
        """Países anteriores a self.country en scope.order que aún no están publicados."""
        idx = self.order.index(self.country)
        return [c for c in self.order[:idx] if not self._is_published(c)]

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
        marker = Path(self.ckpt_dir) / f'manual-intervention-{period}-{self.country}.json'
        if marker.exists():
            reasons.append('marcador manual-intervention presente')
        return reasons

    # ── subprocesos ──────────────────────────────────────────────────────
    def _cli(self, mode_args, out_path):
        cmd = self.runner_cmd + ['--config', self.config_path, '--creds-file', self.creds_file,
                                 '--period', self.period, '--stop-after', self.country] + mode_args
        Path(str(out_path) + '.cmd').write_text(json.dumps(cmd, ensure_ascii=False) + '\n', encoding='utf-8')
        with open(str(out_path) + '.out', 'w', encoding='utf-8') as so, \
                open(str(out_path) + '.err', 'w', encoding='utf-8') as se:
            proc = subprocess.run(cmd, stdout=so, stderr=se, cwd=str(ROOT), env=self.env)
        text = Path(str(out_path) + '.out').read_text(encoding='utf-8', errors='replace')
        return proc.returncode, parse_result_json(text)

    def _prepare(self, tag):
        """`--prepare` es GRATUITO (GET de saldo/precios): se reintenta con espera si falla."""
        last = (None, None)
        for n in range(1, 4):
            rc, doc = self._cli(['--prepare'], self.log_dir / f'prepare-{tag}-{n}')
            if rc == 0 and doc and 'countries' in doc:
                return doc
            last = (rc, doc)
            if n < 3:
                self.sleep(30 * 2 ** (n - 1))
        return {'_prepare_failed': True, 'rc': last[0]}

    def _cooldown(self, n):
        return min(self.cooldown_max_s, self.cooldown_base_s * 2 ** max(0, n - 1))

    # ── flujo principal ──────────────────────────────────────────────────
    def run(self) -> dict:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        try:
            lock = SingleInstanceLock(os.path.join(self.ckpt_dir, f'auto-run-{self.country}.lock'))
            lock.acquire()
        except LockBusy:
            return self._index({'event': 'skipped_other_trigger_running', 'period': self.period,
                                'country': self.country, 'trigger': self.trigger, 'exit_code': 0})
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
        j['spent_usd_country'] = self._spent_country(j['period'])
        try:
            j['spent_usd_period'] = round(self.ledger.spent(j['period']), 6)
        except Exception:
            j['spent_usd_period'] = None
        j['monthly_cap_usd'] = self.monthly_cap
        j['operation_criterion'] = ('SIN intervención manual' if not j['manual_intervention']
                                    else 'CON intervención manual')
        if status in FINAL_FAIL:
            j['note'] = ('Fallo registrado; el disparador NO lo relanza solo. Avisar al dueño '
                         'del país (skill golden-stack-traspasos); no se rescata sin aprobación.')
        j['batch_id'] = self.allocator.get(j['period'], self.country) or j.doc.get('batch_id')
        j.save()
        out = {k: j.doc.get(k) for k in ('period', 'country', 'batch_id', 'status', 'failure_reason',
                                         'manual_intervention', 'manual_intervention_reasons',
                                         'resumes', 'attempts_total', 'retries_total',
                                         'retry_rounds_total', 'interrupted_attempts_closed',
                                         'auto_pause_resumes', 'registered_failure_for_v3',
                                         'spent_usd_country', 'spent_usd_period')}
        out['launches'] = len(j['launches'])
        out['journal'] = str(j.path)
        out['exit_code'] = exit_code
        self._index(dict(out, event='finished', trigger=self.trigger))
        return out

    def _run_locked(self) -> dict:
        period, country = self.period, self.country
        j = Journal(self._journal_path(), period, country)
        j['triggers'].append({'at': _iso(), 'trigger': self.trigger, 'config': self.config_path,
                              'config_period': self.config_period, 'dry_run': self.dry_run})
        j['batch_id'] = self.allocator.get(period, country)

        if self._is_published():
            if j['status'] != 'complete':
                # Publicado sin que el disparador lo viera (p. ej. a mano): se anota.
                j['manual_intervention_reasons'] += self.detect_manual(j, period)
                j['status'] = 'complete'
            j['ended_at'] = j.doc.get('ended_at') or _iso()
            j.save()
            out = self._finish(j, 'complete', exit_code=0)
            return dict(out, event='already_complete', calls=0)
        if j['status'] in FINAL_FAIL:
            j.save()
            return self._index({'event': 'skipped_final_failure', 'period': period, 'country': country,
                                'status': j['status'], 'exit_code': 20,
                                'note': 'Fallo final registrado: no se relanza solo.'})

        preds = self.unpublished_predecessors()
        if preds:
            return self._finish(j, 'failed_blocked',
                                f'--stop-after {country} también ejecutaría países previos sin publicar '
                                f'({", ".join(preds)}) según scope.order={self.order}; no se lanza', 10)

        if j['status'] == 'running':
            # El disparador anterior murió (kill/reinicio de la caja): se reanuda.
            j['triggers'][-1]['note'] = 'journal quedó en running: reanudación tras caída'
            for L in j['launches']:
                if 'ended_at' not in L and L.get('kind') != 'skip':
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
                return self._finish(j, 'failed_launches_exhausted', f'límite de {self.max_hours} h del disparo', 20)

            j['manual_intervention_reasons'] += self.detect_manual(j, period)
            j['driver_attempts_total'] = (self._ledger_attempts_total(period)
                                          + self._sentinel_attempts(period))

            tag = f"{period}-{country}-{_now().strftime('%Y%m%dT%H%M%S')}"
            prep = self._prepare(tag)
            if prep.get('_prepare_failed'):
                return self._finish(j, 'failed_blocked', f"prepare falló (rc={prep.get('rc')}) tras 3 intentos", 10)
            if prep.get('period') not in (None, period):
                return self._finish(j, 'failed_blocked',
                                    f"prepare devolvió periodo {prep.get('period')!r} distinto de {period}", 10)
            cc = prep['countries'].get(country)
            if cc is None:
                return self._finish(j, 'failed_blocked', f'prepare no reporta el país {country}', 10)
            if cc.get('would_skip'):
                j['launches'].append({'at': _iso(), 'kind': 'skip', 'reason': 'periodo ya medido (guardia anti re-pago)'})
                return self._finish(j, 'failed_incomplete',
                                    'prepare indica would_skip (ya medido) pero no hay marcador published; revisar', 20)
            if cc.get('collection_preflight_ok') is not True:
                return self._finish(j, 'failed_blocked',
                                    'collection_preflight_ok=false (saldo/presupuesto/insumos); no se corre', 10)

            before = self._ledger_attempts_total(period) + self._sentinel_attempts(period)
            prior_runs = [L for L in j['launches'] if L.get('kind') != 'skip']
            mode = 'fresh' if (not prior_runs and before == 0) else 'resume'
            args = ['--run']
            if pause_to_resume:
                args += ['--resume-error-pause', pause_to_resume]
                j['auto_pause_resumes'].append({'pause_id': pause_to_resume, 'at': _iso(),
                                                'authorized_by': 'auto_run_monthly (política: 1 por lote)'})
            L = {'n': len(j['launches']) + 1, 'kind': mode, 'started_at': _iso(),
                 'ledger_attempts_before': before, 'resume_error_pause': bool(pause_to_resume)}
            j['launches'].append(L)
            if mode == 'resume':
                j['resumes'] += 1
            j.save()
            pause_to_resume = None

            out_base = self.log_dir / f'run-{tag}-{L["n"]}'
            rc, res = self._cli(args, out_base)
            n_launch_this_trigger += 1
            after = self._ledger_attempts_total(period) + self._sentinel_attempts(period)
            L.update(ended_at=_iso(), exit_code=rc, attempts=after - before)
            j['driver_attempts_total'] = after
            j['attempts_total'] = after
            j['batch_id'] = self.allocator.get(period, country)
            countries = (res or {}).get('countries') or []
            c = next((x for x in countries if x.get('country') == country), countries[-1] if countries else {})
            L.update(halted=bool((res or {}).get('halted')), reason=(res or {}).get('reason'),
                     country_status=c.get('status'), result_found=res is not None)
            if isinstance(c.get('retry_rounds'), int):
                j['retry_rounds_total'] += c['retry_rounds']
            if isinstance(c.get('interrupted_attempts_closed'), int):
                j['interrupted_attempts_closed'] += c['interrupted_attempts_closed']
            j['retries_total'] = self._retries_from_ledger(period)
            L['retries_total_after'] = j['retries_total']
            j.save()

            if self._is_published():
                j['manual_intervention_reasons'] += self.detect_manual(j, period)
                return self._finish(j, 'complete', None, 0)

            reason = (res or {}).get('reason')
            if res is None:
                err = Path(str(out_base) + '.err').read_text(errors='replace')
                if 'lock ocupado' in err:
                    j['launches'].pop()
                    j['resumes'] = max(0, j['resumes'] - (1 if mode == 'resume' else 0))
                    j['status'] = 'skipped_run_lock_busy'
                    j.save()
                    return self._index({'event': 'skipped_run_lock_busy', 'period': period,
                                        'country': country, 'exit_code': 0,
                                        'note': 'run.lock ocupado por otra corrida: no se pisa ni se relanza.'})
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
                return self._finish(j, 'failed_blocked', f'detenido por {reason}; requiere revisión del dueño', 20)
            elif reason == 'incomplete':
                if L['attempts'] <= 0:
                    return self._finish(j, 'failed_no_progress',
                                        'incompleto y sin intentos disponibles (límite por consulta agotado)', 20)
            elif (res or {}).get('halted') is False and c.get('status') in ('complete_with_exclusion',):
                # MX puede publicar con exclusión; si no hay marcador published, se registra.
                return self._finish(j, 'failed_incomplete',
                                    f'estado {c.get("status")} sin marcador published-{period}-{country}.json', 20)
            else:
                return self._finish(j, 'failed_incomplete', f'estado inesperado: {reason}', 20)

            if n_launch_this_trigger >= self.max_launches:
                return self._finish(j, 'failed_launches_exhausted',
                                    f'{self.max_launches} lanzamientos sin publicar', 20)
            wait = self._cooldown(n_launch_this_trigger)
            L['cooldown_before_next_s'] = wait
            j.save()
            self.sleep(wait)


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--country', required=True, help='DO | CR | MX')
    ap.add_argument('--period', required=True, help='YYYY-MM')
    ap.add_argument('--config', default=None,
                    help='config JSON; por defecto DO/CR → golden_stack.do_cr_202612_box.json, '
                         'MX → golden_stack.mx_only_202612_box.json')
    ap.add_argument('--creds-file', default='/home/box/.secrets/golden-stack-credenciales.txt')
    ap.add_argument('--max-launches', type=int, default=4)
    ap.add_argument('--max-hours', type=float, default=8.0)
    ap.add_argument('--cooldown-base-seconds', type=float, default=300.0)
    ap.add_argument('--cooldown-max-seconds', type=float, default=1800.0)
    ap.add_argument('--label', '--trigger', dest='label', default='manual', help='etiqueta del disparo')
    ap.add_argument('--log-dir', default=None, help='(pruebas) carpeta de bitácora alterna')
    ap.add_argument('--runner-cmd', default=None,
                    help='(pruebas) comando alterno del CLI, p. ej. "python3 tools/dry_run_worker.py"')
    ap.add_argument('--dry-run', action='store_true', help='(pruebas) exige --runner-cmd; nunca usa el CLI real')
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        runner = MonthlyAutoRunner(
            country=args.country, period=args.period, config_path=args.config,
            creds_file=args.creds_file, max_launches=args.max_launches,
            cooldown_base_s=args.cooldown_base_seconds, cooldown_max_s=args.cooldown_max_seconds,
            max_hours=args.max_hours, label=args.label, log_dir=args.log_dir,
            runner_cmd=shlex.split(args.runner_cmd) if args.runner_cmd else None,
            dry_run=args.dry_run)
    except UsageError as e:
        print(json.dumps({'event': 'invalid_arguments', 'error': str(e), 'exit_code': 2},
                         ensure_ascii=False, indent=2))
        return 2
    out = runner.run()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return int(out.get('exit_code', 0) or 0)


if __name__ == '__main__':
    raise SystemExit(main())
