"""Reintentos con espera exponencial + reanudación (offline, sin red, costo 0)."""
import os
import tempfile
import unittest
from datetime import datetime, timezone

from gs_automation.auto_run import parse_result_json
from gs_automation.config import ConfigError, load_config_dict
from tests.test_sequential_orchestrator import cfg_dict, country_rows, make


def _fail_n(n_fail, only=None):
    seen = {}

    def handler(engine, unit):
        k = (unit["prompt_id"], engine, unit["replicate_id"])
        seen[k] = seen.get(k, 0) + 1
        if (only is None or k == only) and seen[k] <= n_fail:
            return {"status": "error", "retryable": True, "message": "40101 Internal SE Server Error."}
        return {"ok": True}
    return handler, seen


class TestBackoff(unittest.TestCase):
    def test_schedule_and_limits(self):
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, *_ = make(td, rows, budget_over={"backoff_base_seconds": 30, "backoff_factor": 2,
                                                  "backoff_max_seconds": 100, "backoff_jitter": 0})
            self.assertEqual([orq._backoff_delay(n) for n in (1, 2, 3, 4)], [30, 60, 100, 100])

    def test_config_validation(self):
        with tempfile.TemporaryDirectory() as td:
            d = cfg_dict(td, country_rows(), gate_attempts=9)
            with self.assertRaises(ConfigError):
                load_config_dict(d)


class TestRetryRounds(unittest.TestCase):
    def _run(self, n_fail, max_attempts=4, **over):
        td = tempfile.mkdtemp()
        rows = country_rows()
        waits = []
        handler, seen = _fail_n(n_fail, only=("CO-001", "google_aio", 1))
        budget = {"max_attempts": max_attempts, "gate_attempts": 2, "backoff_base_seconds": 5,
                  "backoff_factor": 2, "backoff_max_seconds": 60, "weekly_spend_cap_usd": 20.0}
        budget.update(over)
        orq, cli, chk, ledger, alloc = make(td, rows, handler=handler, period="2026-W52", budget_over=budget)
        orq._sleep = waits.append
        orq._clock = lambda: datetime.now(timezone.utc)
        return orq, waits, seen, ledger

    def test_transient_errors_retry_with_exponential_wait_then_succeed(self):
        orq, waits, seen, ledger = self._run(2)
        res = orq.run(run_ts=datetime(2026, 12, 22, 15, tzinfo=timezone.utc), stop_after_country="CO", do_publish=False)
        co = res["countries"][0]
        self.assertEqual(waits, [5.0, 10.0])
        self.assertEqual(co["retries"], 2)
        self.assertEqual(co["retry_rounds"], 2)
        self.assertEqual(co["missing"], [])
        self.assertEqual(ledger.attempts("2026-W52", "2026-W52|CO-001|CO|google_aio|r01"), 3)

    def test_attempt_limit_is_total(self):
        orq, waits, seen, ledger = self._run(99)
        res = orq.run(run_ts=datetime(2026, 12, 22, 15, tzinfo=timezone.utc), stop_after_country="CO", do_publish=False)
        self.assertTrue(res["halted"])
        self.assertEqual(ledger.attempts("2026-W52", "2026-W52|CO-001|CO|google_aio|r01"), 4)
        self.assertEqual(len(waits), 3)

    def test_dangling_attempt_is_closed_not_refunded_and_counts(self):
        td = tempfile.mkdtemp()
        rows = country_rows()
        handler, seen = _fail_n(0)
        orq, cli, chk, ledger, alloc = make(td, rows, handler=handler, period="2026-W52",
                                            budget_over={"max_attempts": 4, "weekly_spend_cap_usd": 20.0})
        key = "2026-W52|CO-001|CO|google_aio|r01"
        ledger.reserve("2026-W52", key, "CO", "google_aio", 0.0138, 1, cap=20.0)    # proceso murió aquí
        spent = ledger.spent("2026-W52")
        self.assertEqual(ledger.dangling_attempts("2026-W52"), [(key, 1)])
        orq.run(run_ts=datetime(2026, 12, 22, 15, tzinfo=timezone.utc), stop_after_country="CO", do_publish=False)
        self.assertEqual(ledger.dangling_attempts("2026-W52"), [])
        self.assertEqual(ledger.attempts("2026-W52", key), 2)
        self.assertGreaterEqual(ledger.spent("2026-W52"), spent)     # nunca se reembolsa


class TestParse(unittest.TestCase):
    def test_json_after_progress_lines(self):
        text = 'CO | 0/249 | 0.0%\nCO | 13/249\n{\n  "halted": true,\n  "reason": "incomplete"\n}\n'
        self.assertEqual(parse_result_json(text)["reason"], "incomplete")
        self.assertIsNone(parse_result_json("sin json"))


if __name__ == "__main__":
    unittest.main()
