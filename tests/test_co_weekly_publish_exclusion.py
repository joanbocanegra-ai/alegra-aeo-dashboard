"""CO semanal: exclusión de publicación como MX (desde 2026-W52). Offline, costo 0.

Usa una COPIA temporal del estado real de la semana 51 (solo lectura del original).
"""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from gs_automation import co_weekly_publish_exclusion as cpe

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'state' / 'production'
CONFIG = ROOT / 'config' / 'golden_stack.co_weekly.json'
PERIOD = '2026-W51'
HAVE_W51 = (SRC / 'checkpoint-2026-W51.jsonl').exists()


def _copy_state(td, drop_pairs=()):
    st = Path(td) / 'state'
    st.mkdir()
    for p in SRC.glob(f'*{PERIOD}*'):
        if p.is_file():
            shutil.copy2(p, st / p.name)
    shutil.copy2(SRC / 'batches.json', st / 'batches.json')
    if (SRC / 'modelo_detectado.json').exists():
        shutil.copy2(SRC / 'modelo_detectado.json', st / 'modelo_detectado.json')
    shutil.copytree(SRC / 'responses' / PERIOD, st / 'responses' / PERIOD)
    if drop_pairs:
        # Simula pares adicionales sin réplicas válidas: se quitan sus registros del checkpoint.
        cp = st / f'checkpoint-{PERIOD}.jsonl'
        keep = []
        for line in cp.read_text(encoding='utf-8').splitlines():
            k = json.loads(line)['unit_key'].split('|')
            if (k[1], k[3]) in drop_pairs:
                continue
            keep.append(line)
        cp.write_text('\n'.join(keep) + '\n', encoding='utf-8')
        idx = st / f'checkpoint-{PERIOD}.index.json'
        if idx.exists():
            idx.unlink()  # se reconstruye desde el jsonl
    return st


def _config_copy(td, **excl):
    d = json.loads(CONFIG.read_text(encoding='utf-8'))
    d['checkpoint']['dir'] = str(Path(td) / 'state')
    d['budget']['auto_settle_after_publish'] = False
    d['budget']['settlement_reviews_dir'] = str(Path(td) / 'reviews')
    d['catalog']['source']['snapshots_root'] = str(ROOT / 'catalog' / 'monthly')
    if excl:
        d['publication']['co_weekly_publish_exclusion'].update(excl)
    p = Path(td) / 'co_weekly.json'
    p.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')
    return p


class TestPolicy(unittest.TestCase):
    def test_real_config_enables_from_w52_only(self):
        pol = cpe.policy_from_document(json.loads(CONFIG.read_text(encoding='utf-8')))
        self.assertTrue(pol['enabled'])
        self.assertEqual(pol['max_excluded_pairs'], 2)
        self.assertFalse(cpe.policy_active(pol, '2026-W51'))
        self.assertTrue(cpe.policy_active(pol, '2026-W52'))
        self.assertTrue(cpe.policy_active(pol, '2027-W01'))
        self.assertFalse(cpe.policy_active(pol, '2026-12'))  # mensual nunca

    def test_other_configs_do_not_enable(self):
        for name in ('golden_stack.mx_only_202611_box.json', 'golden_stack.do_cr_mx_202611_box.json'):
            p = ROOT / 'config' / name
            if p.exists():
                pol = cpe.policy_from_document(json.loads(p.read_text(encoding='utf-8')))
                self.assertFalse(pol['enabled'], name)


def _units(pairs, reps=3):
    out = []
    for pid, eng in pairs:
        for r in range(1, reps + 1):
            out.append({'period': '2026-W52', 'prompt_id': pid, 'country_iso': 'CO',
                        'model_source': eng, 'replicate_id': r})
    return out


class TestPlan(unittest.TestCase):
    POL = dict(cpe.DEFAULTS, enabled=True)

    def _state(self, units, invalid):
        from gs_automation.planner import unit_key
        return {unit_key(u): {'status': 'error' if unit_key(u) in invalid else 'success'} for u in units}

    def test_one_pair_excluded(self):
        pairs = [(f'CO-{i:03d}', e) for i in range(40) for e in ('chatgpt_search', 'google_aio')]
        units = _units(pairs)
        bad = {f'2026-W52|CO-005|CO|chatgpt_search|r0{r}' for r in (1, 2, 3)}
        plan = cpe.plan_exclusion(units, self._state(units, bad), 2, lambda k: 4, 4, self.POL)
        self.assertTrue(plan['eligible'], plan.get('reason'))
        self.assertEqual(plan['deficient_pairs'], [['CO-005', 'chatgpt_search']])
        self.assertEqual(len(plan['_excluded_keys']), 3)

    def test_three_pairs_exceed_threshold(self):
        pairs = [(f'CO-{i:03d}', e) for i in range(40) for e in ('chatgpt_search', 'google_aio')]
        units = _units(pairs)
        bad = {f'2026-W52|CO-00{i}|CO|chatgpt_search|r0{r}' for i in (1, 2, 3) for r in (1, 2, 3)}
        plan = cpe.plan_exclusion(units, self._state(units, bad), 2, lambda k: 4, 4, self.POL)
        self.assertFalse(plan['eligible'])
        self.assertIn('umbral', plan['reason'])

    def test_not_exhausted_attempts_block(self):
        pairs = [(f'CO-{i:03d}', e) for i in range(40) for e in ('chatgpt_search', 'google_aio')]
        units = _units(pairs)
        bad = {f'2026-W52|CO-005|CO|chatgpt_search|r0{r}' for r in (1, 2, 3)}
        plan = cpe.plan_exclusion(units, self._state(units, bad), 2, lambda k: 2, 4, self.POL)
        self.assertFalse(plan['eligible'])
        self.assertIn('intentos', plan['reason'])

    def test_pair_with_two_valid_is_not_deficient(self):
        pairs = [(f'CO-{i:03d}', e) for i in range(40) for e in ('chatgpt_search', 'google_aio')]
        units = _units(pairs)
        bad = {'2026-W52|CO-005|CO|chatgpt_search|r01'}
        plan = cpe.plan_exclusion(units, self._state(units, bad), 2, lambda k: 4, 4, self.POL)
        self.assertFalse(plan['eligible'])
        self.assertEqual(plan['deficient_pairs'], [])


@unittest.skipUnless(HAVE_W51, 'sin estado W51')
class TestW51Copy(unittest.TestCase):
    def test_dry_run_w51_would_publish_excluding_co081_chatgpt(self):
        with tempfile.TemporaryDirectory() as td:
            st = _copy_state(td)
            cfg = _config_copy(td)
            res = cpe.dry_run(str(cfg), PERIOD, checkpoint_dir=str(st))
            self.assertEqual(res['status'], 'would_publish_with_exclusion', res)
            self.assertEqual(res['deficient_pairs'], [['CO-081', 'chatgpt_search']])
            self.assertTrue(res['coverage_after_exclusion']['accepted'])
            self.assertEqual(res['local_checks']['rows_to_publish'], 244)
            self.assertEqual(res['local_checks']['rows_from_excluded_pairs'], 0)
            self.assertFalse((st / f'published-{PERIOD}-CO.json').exists())

    def test_three_deficient_pairs_fail_as_before(self):
        with tempfile.TemporaryDirectory() as td:
            st = _copy_state(td, drop_pairs={('CO-013', 'google_aio'), ('CO-021', 'chatgpt_search')})
            cfg = _config_copy(td)
            res = cpe.dry_run(str(cfg), PERIOD, checkpoint_dir=str(st))
            self.assertEqual(res['status'], 'not_eligible')
            self.assertEqual(len(res['deficient_pairs']), 3)

    def test_apply_publishes_to_fake_db_and_records_exclusion(self):
        from tests.fakes import FakeDB
        with tempfile.TemporaryDirectory() as td:
            _copy_state(td)
            cfg = _config_copy(td, effective_from_period=PERIOD)
            db = FakeDB()
            res = cpe.apply(str(cfg), PERIOD, 'unused', db=db)
            self.assertEqual(res['status'], 'published_with_exclusion', res)
            marker = json.loads((Path(td) / 'state' / f'published-{PERIOD}-CO.json').read_text())
            self.assertEqual(marker['batch_id'], '20261215T130140Z')
            ex = marker['publish_exclusion']
            self.assertEqual([(p['prompt_id'], p['engine']) for p in ex['excluded_pairs']],
                             [('CO-081', 'chatgpt_search')])
            stored = db._rows['20261215T130140Z']
            self.assertFalse(any(r['prompt_id'] == 'CO-081' and r['model_source'] == 'chatgpt_search'
                                 for r in stored))
            self.assertEqual(len(stored), 244)

    def test_apply_inactive_before_effective_period(self):
        from tests.fakes import FakeDB
        with tempfile.TemporaryDirectory() as td:
            _copy_state(td)
            cfg = _config_copy(td)
            db = FakeDB()
            res = cpe.apply(str(cfg), PERIOD, 'unused', db=db)
            self.assertEqual(res['status'], 'not_active')
            self.assertEqual(db.upsert_calls, [])


if __name__ == '__main__':
    unittest.main()
