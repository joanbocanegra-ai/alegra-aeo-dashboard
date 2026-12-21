"""Offline tests for the authorized MX 2026-11 exhausted-retry recovery job.

Scratch state only (temp checkpoint/ledger/batches), fake DFS client and fake
read-only DB. No paid API, no real DB, no production state, no notification.

Scope under test (Joan's approval, 20/11/2026):
  * period 2026-11, country MX, the 69 exhausted unit keys only;
  * per-unit limit = attempts already used + 2, persisted once; global max_attempts stays 2;
  * own job cap US$2 (checked before reserving) plus the monthly cap US$22;
  * never publishes.
"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gs_automation.batchid import BatchIdAllocator
from gs_automation.catalog import build_manifest
from gs_automation.checkpoint import CheckpointStore
from gs_automation.error_protocol import ErrorProtocol
from gs_automation.ledger import BudgetExceeded, SpendLedger
from gs_automation.planner import unit_key
from gs_automation import mx_recovery_job as job_mod
from gs_automation.mx_recovery_job import (APPROVED_UNIT_KEYS, JobCapLedger,
                                           MexicoRecoveryOrchestrator,
                                           RecoveryAuthorizationError,
                                           load_recovery_config, make_authorization,
                                           validate_authorization)
from tests.fakes import FakeDB, FakeDfsClient
from tests.test_sequential_orchestrator import cfg_dict

PERIOD = '2026-11'
ENGINES = ('chatgpt_search', 'google_aio')
APPROVED = frozenset(APPROVED_UNIT_KEYS)
MX_PROMPTS = sorted({k.split('|')[1] for k in APPROVED_UNIT_KEYS} | {'MX-200'})


def rows_fixture():
    def row(pid, iso, reps):
        return {'prompt_id': pid, 'country_iso': iso, 'priority': 'P1', 'is_active': 'TRUE',
                'prompt_text': 'Pregunta sintética ' + pid,
                'location_code': {'CO': '2170', 'MX': '2484', 'DO': '2214', 'CR': '2188'}[iso],
                'language_code': 'es', 'device': 'desktop', 'n_replicates': reps,
                'run_chatgpt': 'TRUE', 'run_ai_overview': 'TRUE', 'product_category': 'POS',
                'funnel_stage': 'BOFU', 'source_producto_raw': 'fixture'}
    return ([row('CO-001', 'CO', '1'), row('DO-001', 'DO', '1'), row('CR-001', 'CR', '1')]
            + [row(pid, 'MX', '3') for pid in MX_PROMPTS])


class RetryClient(FakeDfsClient):
    """`fail_keys` answer with a retryable provider 40101 error."""

    def __init__(self, *args, fail_keys=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fail_keys = set(fail_keys)

    def post_unit(self, engine, unit, path):
        if unit_key(unit) not in self.fail_keys:
            return super().post_unit(engine, unit, path)
        from gs_automation.errors import ApiOutcome, DfsError
        self.calls.append(dict(unit))
        err = DfsError(kind='retryable', retryable=True, http_code=200, top_status_code=20000,
                       task_status_code=40101, task_status_message='Internal SE Server Error.',
                       message='Internal SE Server Error.')
        return ApiOutcome(False, error=err, provider_task_id='t', reported_cost_usd='0',
                          http_status=200)


def reserve_attempts(path):
    out = {}
    p = Path(path)
    if not p.exists():
        return out
    for line in p.read_text(encoding='utf-8').splitlines():
        e = json.loads(line)
        if e.get('kind') == 'reserve':
            out.setdefault(e['unit_key'], []).append(int(e['attempt']))
    return out


class Fixture:
    def __init__(self, td, *, publish_others=('CO', 'DO', 'CR'), skip_complete=(),
                 extra_spent=0.0, max_attempts=2, published_mx=False):
        self.td = Path(td)
        self.state = self.td / 'state'
        self.rows = rows_fixture()
        doc = cfg_dict(td, self.rows, monthly_spend_cap_usd=22.0, max_attempts=max_attempts,
                       price_per_call_usd={'chatgpt_search': 0.008, 'google_aio': 0.012})
        doc['checkpoint'] = {'dir': str(self.state)}
        doc.update(period=PERIOD,
                   publication={'minimum_valid_replicates_by_country': {'MX': 2, 'CO': 2, 'DO': 2, 'CR': 2}},
                   error_protocol_by_country={'MX': {'consecutive_limit': 20, 'window_failure_limit': None}})
        self.config_path = self.td / 'config.json'
        self.config_path.write_text(json.dumps(doc), encoding='utf-8')
        self.config_sha = hashlib.sha256(self.config_path.read_bytes()).hexdigest()
        self.manifest = build_manifest(self.rows, ('CO', 'MX', 'DO', 'CR'), 'P1', ENGINES, PERIOD)
        self.cp = CheckpointStore(str(self.state))
        self.ledger = SpendLedger(str(self.state))
        self.alloc = BatchIdAllocator(str(self.state / 'batches.json'))
        for iso in publish_others:
            self.cp.mark_country_published(PERIOD, iso, self.alloc.allocate(PERIOD, iso), {'fixture': True})
        self.batch = self.alloc.allocate(PERIOD, 'MX')
        if published_mx:
            self.cp.mark_country_published(PERIOD, 'MX', self.batch, {'fixture': True})
        for u in self.manifest.units:
            k = unit_key(u)
            if k not in APPROVED and k not in skip_complete:
                self.cp.record(PERIOD, k, 'success', {'text': 'synthetic'}, country=u['country_iso'])
        for k in APPROVED_UNIT_KEYS:
            engine = k.split('|')[3]
            for attempt in (1, 2):
                self.ledger.reserve(PERIOD, k, 'MX', engine, 0.0138 if engine == 'google_aio' else 0.0092,
                                    attempt, cap=22)
                self.ledger.record_outcome(PERIOD, k, attempt, 'retryable',
                                           receipt={'reported_cost_usd': '0', 'task_status_code': 40101})
        if extra_spent:
            self.ledger.reserve(PERIOD, '2026-11|CO-001|CO|google_aio|r01', 'CO', 'google_aio',
                                extra_spent, 99, cap=None)
        self.auth = self.build_auth()
        self.cfg = load_recovery_config(self.config_path, authorization=self.auth)
        # Freeze the manifest as the production run did.
        self.cp.assert_manifest(PERIOD, self.manifest.catalog_hash, {'units': len(self.manifest.units)})

    def build_auth(self, **over):
        kw = dict(config_sha256=self.config_sha, catalog_hash=self.manifest.catalog_hash,
                  batch_id=self.batch, user_authorization='Apruebo 2 intentos adicionales (fixture)')
        kw.update(over)
        return make_authorization(**kw)

    def job(self, client=None, db=None, auth=None, cfg=None):
        return MexicoRecoveryOrchestrator(
            cfg or self.cfg, authorization=auth or self.auth,
            client=client or FakeDfsClient(lambda e, u: {'ok': True}, balance=1000.0),
            db=db or FakeDB(), checkpoint=self.cp, ledger=self.ledger, allocator=self.alloc,
            catalog_rows=self.rows, lock_path=str(self.td / 'run.lock'))

    def protocol(self):
        return ErrorProtocol(str(self.state), PERIOD, 'MX', consecutive_limit=20, window_failure_limit=None)

    @property
    def journal(self):
        return self.state / 'ledger-2026-11.jsonl'


class MxRecoveryTests(unittest.TestCase):
    def test_only_the_69_units_are_measured_and_nothing_is_published(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td)
            client = FakeDfsClient(lambda e, u: {'ok': True}, balance=1000.0)
            result = fx.job(client=client).run(stop_after_country='MX')
            self.assertEqual(len(client.calls), 69)
            self.assertEqual({unit_key(u) for u in client.calls}, APPROVED)
            self.assertTrue(all(u['country_iso'] == 'MX' for u in client.calls))
            self.assertFalse(fx.cp.is_country_published(PERIOD, 'MX'))
            self.assertEqual(result['countries'][0]['status'], 'measured_not_published')
            attempts = reserve_attempts(fx.journal)
            self.assertTrue(all(attempts[k] == [1, 2, 3] for k in APPROVED))
            self.assertAlmostEqual(result['job_reserved_usd'], 68 * 0.0138 + 0.0092, places=6)

    def test_limits_are_used_plus_two_written_once_and_global_max_attempts_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td)
            failing = set(APPROVED_UNIT_KEYS[:5])
            client = RetryClient(lambda e, u: {'ok': True}, balance=1000.0, fail_keys=failing)
            result = fx.job(client=client).run(stop_after_country='MX')
            self.assertTrue(result['halted'])
            self.assertEqual(result['reason'], 'incomplete')
            self.assertEqual(len(client.calls), 64 + 5 * 2)
            attempts = reserve_attempts(fx.journal)
            self.assertTrue(all(attempts[k] == [1, 2, 3, 4] for k in failing))
            self.assertTrue(all(attempts[k] == [1, 2, 3] for k in APPROVED - failing))
            state = fx.protocol().state
            self.assertEqual({state['attempt_limits'][k] for k in APPROVED}, {4})
            self.assertEqual(len(state['targeted_retry_authorizations']), 1)
            self.assertEqual(fx.cfg.budget.max_attempts, 2)
            # Restart: grant is verified, never refilled; no new paid call.
            again = fx.job(client=client).run(stop_after_country='MX')
            self.assertTrue(again['halted'])
            self.assertEqual(len(client.calls), 64 + 5 * 2)
            self.assertEqual({fx.protocol().state['attempt_limits'][k] for k in APPROVED}, {4})

    def test_job_cap_is_enforced_before_reserving(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td)
            client = RetryClient(lambda e, u: {'ok': True}, balance=1000.0, fail_keys=APPROVED)
            with mock.patch.object(MexicoRecoveryOrchestrator, 'job_cap_usd', 0.05):
                job = fx.job(client=client)
            result = job.run(stop_after_country='MX')
            self.assertTrue(result['halted'])
            self.assertEqual(result['reason'], 'blocked_budget')
            self.assertLessEqual(job.ledger.job_reserved(PERIOD), 0.05 + 1e-12)
            self.assertEqual(len(client.calls), 3)   # 3 x 0.0138 = 0.0414; the 4th would be 0.0552

    def test_job_cap_ledger_refuses_foreign_keys_and_overflow(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = SpendLedger(td)
            key = APPROVED_UNIT_KEYS[0]
            proxy = JobCapLedger(ledger, [key], 0.02)
            proxy.baseline = {key: 0}
            proxy.reserve(PERIOD, key, 'MX', 'google_aio', 0.0138, 1, cap=22)
            with self.assertRaises(BudgetExceeded):
                proxy.reserve(PERIOD, key, 'MX', 'google_aio', 0.0138, 2, cap=22)
            with self.assertRaises(RecoveryAuthorizationError):
                proxy.reserve(PERIOD, '2026-11|MX-200|MX|google_aio|r01', 'MX', 'google_aio', 0.001, 1)
            self.assertEqual(ledger.attempts(PERIOD, key), 1)

    def test_dry_run_sends_nothing_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td)
            before_journal = fx.journal.read_bytes()
            proto_path = fx.state / 'error-protocol-2026-11-MX.json'
            client = FakeDfsClient(lambda e, u: {'ok': True}, balance=1000.0)
            out = fx.job(client=client).dry_run()
            self.assertEqual(client.calls, [])
            self.assertEqual(fx.journal.read_bytes(), before_journal)
            self.assertFalse(proto_path.exists())
            self.assertEqual(out['unit_keys'], 69)
            self.assertTrue(out['pending_keys_match'])
            self.assertEqual(out['resulting_limits'], {4: 69})
            self.assertAlmostEqual(out['max_job_reserve_usd'], 2 * (68 * 0.0138 + 0.0092), places=6)
            self.assertTrue(out['job_cap_ok'])
            self.assertTrue(out['monthly_cap_ok'])

    def test_monthly_cap_is_respected(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td, extra_spent=21.0)
            client = FakeDfsClient(lambda e, u: {'ok': True}, balance=1000.0)
            with self.assertRaises(RecoveryAuthorizationError):
                fx.job(client=client).run(stop_after_country='MX')
            self.assertEqual(client.calls, [])

    def test_stray_pending_unit_is_refused_before_any_call(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td, skip_complete=('2026-11|MX-200|MX|google_aio|r01',))
            client = FakeDfsClient(lambda e, u: {'ok': True}, balance=1000.0)
            with self.assertRaises(RecoveryAuthorizationError):
                fx.job(client=client).run(stop_after_country='MX')
            self.assertEqual(client.calls, [])

    def test_other_countries_must_be_published_and_never_measured(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td, publish_others=('CO', 'DO'))
            client = FakeDfsClient(lambda e, u: {'ok': True}, balance=1000.0)
            with self.assertRaises(RecoveryAuthorizationError):
                fx.job(client=client).run(stop_after_country='MX')
            with self.assertRaises(RecoveryAuthorizationError):
                fx.job(client=client).run(stop_after_country='CR')
            self.assertEqual(client.calls, [])

    def test_already_published_mx_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td, published_mx=True)
            client = FakeDfsClient(lambda e, u: {'ok': True}, balance=1000.0)
            out = fx.job(client=client).run(stop_after_country='MX')
            self.assertTrue(out['already_published'])
            self.assertEqual(client.calls, [])

    def test_global_max_attempts_other_than_two_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td, max_attempts=3)
            client = FakeDfsClient(lambda e, u: {'ok': True}, balance=1000.0)
            with self.assertRaises(RecoveryAuthorizationError):
                fx.job(client=client).run(stop_after_country='MX')
            self.assertEqual(client.calls, [])

    def test_tampered_approval_and_config_are_refused(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td)
            bad = dict(fx.auth, unit_keys=fx.auth['unit_keys'][:-1])
            with self.assertRaises(RecoveryAuthorizationError):
                validate_authorization(bad)
            forged = dict(fx.auth, user_authorization='otro texto')
            with self.assertRaises(RecoveryAuthorizationError):
                validate_authorization(forged)
            other = fx.build_auth(config_sha256='0' * 64)
            with self.assertRaises(RecoveryAuthorizationError):
                load_recovery_config(fx.config_path, authorization=other)

    def test_tampered_persisted_limits_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td)
            client = RetryClient(lambda e, u: {'ok': True}, balance=1000.0,
                                 fail_keys=set(APPROVED_UNIT_KEYS[:3]))
            fx.job(client=client).run(stop_after_country='MX')
            proto = fx.protocol()
            proto.state['attempt_limits'][APPROVED_UNIT_KEYS[0]] = 9
            proto._save()
            n = len(client.calls)
            with self.assertRaises(RecoveryAuthorizationError):
                fx.job(client=client).run(stop_after_country='MX')
            self.assertEqual(len(client.calls), n)


if __name__ == '__main__':
    unittest.main()


class MxRecoveryErrorBreakerTests(unittest.TestCase):
    def test_twenty_consecutive_failures_pause_the_job(self):
        with tempfile.TemporaryDirectory() as td:
            fx = Fixture(td)
            client = RetryClient(lambda e, u: {'ok': True}, balance=1000.0, fail_keys=APPROVED)
            result = fx.job(client=client).run(stop_after_country='MX')
            self.assertTrue(result['halted'])
            self.assertEqual(result['reason'], 'error_protocol')
            self.assertLessEqual(len(client.calls), 2 * 69)
            self.assertIsNotNone(fx.protocol().pause)
