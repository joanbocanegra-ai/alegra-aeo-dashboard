"""Cadencia SEMANAL (ISO YYYY-Www) junto a la mensual — pruebas OFFLINE."""
import json
import os
import shutil
import tempfile
import unittest
from datetime import date, datetime, timezone

from gs_automation import periods as P
from gs_automation.batchid import make_batch_id
from gs_automation.config import ConfigError, load_config_dict
from gs_automation.error_protocol import ErrorProtocol, ErrorProtocolError
from gs_automation.ledger import SpendLedger
from gs_automation.sequential import SequentialError
from tests.fakes import FakeDB
from tests.test_config import valid_dict
from tests.test_sequential_orchestrator import country_rows, make, cfg_dict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
W = {"weekly_spend_cap_usd": 2.5, "monthly_spend_cap_usd": 9.0}


class TestPeriods(unittest.TestCase):
    def test_formats(self):
        self.assertTrue(P.is_monthly("2026-11"))
        self.assertTrue(P.is_weekly("2026-W48"))
        self.assertTrue(P.is_weekly("2026-W53"))           # 2026 tiene 53 semanas ISO
        self.assertFalse(P.is_weekly("2025-W53"))          # 2025 no
        for bad in ("2026-11-23", "2026-W8", "2026-W00", "2026-13", "2026W48", None):
            self.assertFalse(P.is_valid_period(bad), bad)

    def test_ranges_and_month(self):
        self.assertEqual(P.week_range("2026-W48"), (date(2026, 11, 23), date(2026, 11, 29)))
        self.assertEqual(P.month_of("2026-W49"), "2026-11")    # lunes 30/11
        self.assertEqual(P.month_of("2026-W50"), "2026-12")
        self.assertEqual(P.month_range("2026-02"), (date(2026, 2, 1), date(2026, 2, 28)))

    def test_current_week_colombia(self):
        self.assertEqual(P.current_week(datetime(2026, 11, 18, 15, tzinfo=timezone.utc)), "2026-W47")
        # domingo 22/11 22:00 COT == lunes 23/11 03:00 UTC → sigue siendo W47 en Colombia
        self.assertEqual(P.current_week(datetime(2026, 11, 23, 3, tzinfo=timezone.utc)), "2026-W47")
        self.assertEqual(P.resolve_alias("current-week", datetime(2026, 11, 24, tzinfo=timezone.utc)),
                         "2026-W48")

    def test_weekly_never_substring_of_monthly(self):
        # state_artifacts_for_period usa `period in filename`
        self.assertNotIn("2026-11", "published-2026-W48-CO.json")
        self.assertNotIn("2026-11", "ledger-2026-W49.jsonl")


class TestConfig(unittest.TestCase):
    def test_accepts_weekly_and_alias(self):
        d = valid_dict(); d["period"] = "2026-W48"
        self.assertEqual(load_config_dict(d).period, "2026-W48")
        d["period"] = "current-week"
        self.assertTrue(P.is_weekly(load_config_dict(d).period))

    def test_rejects_monday_date_and_bad_caps(self):
        d = valid_dict(); d["period"] = "2026-11-23"
        with self.assertRaises(ConfigError):
            load_config_dict(d)
        d = valid_dict(); d["budget"]["monthly_spend_cap_usd"] = 2.0
        d["budget"]["weekly_spend_cap_usd"] = 2.5
        with self.assertRaises(ConfigError):
            load_config_dict(d)
        d = valid_dict(); d["cadence"] = {"weekly_countries": ["XX"]}
        with self.assertRaises(ConfigError):
            load_config_dict(d)

    def test_defaults(self):
        c = load_config_dict(valid_dict())
        self.assertEqual(c.weekly_countries, ("CO",))
        self.assertFalse(c.allow_existing_week_batch)

    def test_example_weekly_config_loads(self):
        with open(os.path.join(ROOT, "config", "golden_stack.co_weekly.json")) as f:
            d = json.load(f)
        d["catalog"]["hash"] = None
        c = load_config_dict(d)
        self.assertTrue(P.is_weekly(c.period))
        self.assertEqual(c.budget.weekly_spend_cap_usd, 6.0)
        # 22/12/2026: 4 intentos TOTALES por consulta (Vania: 3 corridas sin intervención manual);
        # la cota de preflight sigue en 2 intentos y el tope real se aplica en cada intento.
        self.assertEqual(c.budget.max_attempts, 4)
        self.assertEqual(c.budget.gate_attempts, 2)
        self.assertEqual(c.budget.backoff_base_seconds, 30)
        self.assertTrue(c.budget.auto_settle_after_publish)
        self.assertEqual(c.budget.monthly_spend_cap_usd, 9.0)
        self.assertEqual(c.minimum_valid_replicates_by_country, {"CO": 2})


class TestOtherModulesAcceptWeekly(unittest.TestCase):
    def test_error_protocol(self):
        with tempfile.TemporaryDirectory() as td:
            ep = ErrorProtocol(td, "2026-W48", "CO")
            self.assertTrue(ep.path.endswith("error-protocol-2026-W48-CO.json"))
            with self.assertRaises(ErrorProtocolError):
                ErrorProtocol(td, "2026-11-23", "CO")

    def test_response_archive_period(self):
        from gs_automation.response_archive import _validate_period, ArchiveValidationError
        self.assertEqual(_validate_period("2026-W48"), "2026-W48")
        with self.assertRaises(ArchiveValidationError):
            _validate_period("2026-11-23")

    def test_ledger_month_aggregate(self):
        with tempfile.TemporaryDirectory() as td:
            led = SpendLedger(td)
            now = datetime(2026, 11, 20, tzinfo=timezone.utc)
            led.reserve("2026-11", "u1", "CO", "google_aio", 1.0, 1, now=now)
            led.reserve("2026-W48", "u2", "CO", "google_aio", 0.5, 1, now=now)
            led.reserve("2026-W49", "u3", "CO", "google_aio", 0.25, 1, now=now)   # lunes 30/11
            led.reserve("2026-W50", "u4", "CO", "google_aio", 4.0, 1, now=now)    # diciembre
            self.assertAlmostEqual(led.spent_in_month("2026-11"), 1.75)
            self.assertAlmostEqual(led.spent_in_month("2026-12"), 4.0)


class TestCatalogReuse(unittest.TestCase):
    def test_weekly_reuses_monthly_snapshot_offline(self):
        from gs_automation.monthly_catalog import resolve_document
        src = os.path.join(ROOT, "catalog", "monthly", "2026-11")
        if not os.path.isdir(src):
            self.skipTest("sin snapshot 2026-11 local")
        with tempfile.TemporaryDirectory() as td:
            shutil.copytree(src, os.path.join(td, "2026-11"))
            with open(os.path.join(ROOT, "config", "golden_stack.co_weekly.json")) as f:
                doc = json.load(f)
            doc["period"] = "2026-W48"
            doc["catalog"]["source"]["snapshots_root"] = td
            doc["checkpoint"]["dir"] = os.path.join(td, "state")
            resolved, info = resolve_document(doc, allow_fetch=False)
            self.assertEqual(resolved["period"], "2026-W48")
            self.assertEqual(info["catalog_period"], "2026-11")
            self.assertTrue(resolved["catalog"]["path"].startswith(os.path.join(td, "2026-11")))


class DBWithRange(FakeDB):
    def __init__(self, existing=None):
        super().__init__()
        self.existing = existing or []
        self.range_calls = []

    def batches_in_range(self, country, start, end):
        self.range_calls.append((country, start, end))
        return list(self.existing)


def _w(td, rows=None, period="2026-W48", db=None, budget=None, **kw):
    b = dict(W); b.update(budget or {})
    return make(td, rows or country_rows(), db=db or DBWithRange(), period=period,
                budget_over=b, **kw)


class TestWeeklyRun(unittest.TestCase):
    def test_weekly_measures_only_co_with_own_state(self):
        with tempfile.TemporaryDirectory() as td:
            db = DBWithRange()
            orq, cli, chk, ledger, alloc = _w(td, db=db)
            res = orq.run(run_ts=datetime(2026, 11, 24, 15, tzinfo=timezone.utc))
            self.assertFalse(res["halted"], res)
            self.assertEqual([c["country"] for c in res["countries"]], ["CO"])
            self.assertEqual(len(cli.calls), 3)                   # 1 centinela ChatGPT + CO × 2 motores
            self.assertEqual({c["country_iso"] for c in cli.calls}, {"CO"})
            self.assertTrue(all(c["period"] == "2026-W48" for c in cli.calls))
            self.assertTrue(os.path.isfile(os.path.join(td, "published-2026-W48-CO.json")))
            self.assertTrue(os.path.isfile(os.path.join(td, "ledger-2026-W48.jsonl")))
            self.assertTrue(os.path.isfile(os.path.join(td, "checkpoint-2026-W48.jsonl")))
            self.assertFalse(any("2026-11" in n for n in os.listdir(td)), os.listdir(td))
            self.assertEqual(alloc.get("2026-W48", "CO"), "20261124T150000Z")
            self.assertIsNone(alloc.get("2026-W48", "MX"))
            self.assertEqual(len(db.upsert_calls), 1)
            self.assertTrue(res["sequence_complete"])

    def test_monthly_published_elsewhere_does_not_block_other_week(self):
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = _w(td)
            chk.mark_country_published("2026-11", "CO", "20261117T222306Z", {"x": 1})
            chk.mark_published("2026-11", "20261117T222306Z", {"x": 1})
            res = orq.run(run_ts=datetime(2026, 11, 24, 15, tzinfo=timezone.utc))
            self.assertEqual(res["countries"][0]["status"], "published")
            self.assertTrue(chk.is_country_published("2026-W48", "CO"))

    def test_guard_skips_week_already_covered_by_monthly_state(self):
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = _w(td, period="2026-W47")
            chk.mark_country_published("2026-11", "CO", "20261117T222306Z", {"x": 1})
            res = orq.run(run_ts=datetime(2026, 11, 18, 15, tzinfo=timezone.utc))
            self.assertEqual(res["countries"][0]["status"], "skipped_already_measured_week")
            self.assertEqual(ledger.spent("2026-W47"), 0.0)
            self.assertEqual(cli.user_data_calls, 0)
            self.assertFalse(os.path.exists(os.path.join(td, "published-2026-W47-CO.json")))

    def test_guard_skips_when_db_has_foreign_batch_in_week(self):
        with tempfile.TemporaryDirectory() as td:
            db = DBWithRange(existing=["20261117T222306Z"])
            orq, cli, chk, ledger, alloc = _w(td, period="2026-W47", db=db)
            res = orq.run(run_ts=datetime(2026, 11, 18, 15, tzinfo=timezone.utc))
            self.assertEqual(res["countries"][0]["status"], "skipped_already_measured_week")
            self.assertEqual(db.range_calls[0], ("CO", date(2026, 11, 16), date(2026, 11, 22)))
            self.assertEqual(ledger.spent("2026-W47"), 0.0)

    def test_guard_can_be_disabled_explicitly(self):
        with tempfile.TemporaryDirectory() as td:
            db = DBWithRange(existing=["20261117T222306Z"])
            orq, *_ = _w(td, period="2026-W47", db=db)
            orq.config.allow_existing_week_batch = True
            res = orq.run(run_ts=datetime(2026, 11, 18, 15, tzinfo=timezone.utc))
            self.assertEqual(res["countries"][0]["status"], "published")

    def test_rerun_same_week_does_not_pay_again(self):
        with tempfile.TemporaryDirectory() as td:
            db = DBWithRange()
            orq, cli, chk, ledger, alloc = _w(td, db=db)
            orq.run(run_ts=datetime(2026, 11, 24, 15, tzinfo=timezone.utc))
            spent, calls = ledger.spent("2026-W48"), len(cli.calls)
            db.existing = [alloc.get("2026-W48", "CO")]          # su propio batch no cuenta
            res = orq.run(run_ts=datetime(2026, 11, 25, 15, tzinfo=timezone.utc))
            self.assertTrue(res.get("already_published") or
                            res["countries"][0]["status"] == "skipped_published", res)
            self.assertEqual(len(cli.calls), calls)
            self.assertEqual(ledger.spent("2026-W48"), spent)

    def test_weekly_requires_weekly_cap(self):
        with tempfile.TemporaryDirectory() as td:
            orq, *_ = _w(td)
            orq.config.budget.weekly_spend_cap_usd = None
            with self.assertRaises(SequentialError):
                orq.run(run_ts=datetime(2026, 11, 24, tzinfo=timezone.utc))

    def test_stop_after_unauthorized_country_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            orq, *_ = _w(td)
            with self.assertRaises(SequentialError):
                orq.run(run_ts=datetime(2026, 11, 24, tzinfo=timezone.utc), stop_after_country="DO")

    def test_weekly_cap_blocks_before_spending(self):
        with tempfile.TemporaryDirectory() as td:
            # CO: 2 unidades × 0.004 × 1.15 × 3 intentos = 0.0276 > tope 0.02
            orq, cli, chk, ledger, alloc = _w(td, budget={"weekly_spend_cap_usd": 0.02})
            res = orq.run(run_ts=datetime(2026, 11, 24, tzinfo=timezone.utc))
            self.assertTrue(res["halted"])
            self.assertEqual(res["reason"], "blocked_budget")
            self.assertEqual(ledger.spent("2026-W48"), 0.0)

    def test_monthly_aggregate_cap_counts_previous_weeks_and_month(self):
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = _w(td, budget={"monthly_spend_cap_usd": 1.0,
                                                          "weekly_spend_cap_usd": 0.5})
            now = datetime(2026, 11, 20, tzinfo=timezone.utc)
            ledger.reserve("2026-11", "m", "MX", "google_aio", 0.6, 1, now=now)
            ledger.reserve("2026-W47", "w", "CO", "google_aio", 0.39, 1, now=now)
            v = orq._budget_view("2026-W48")
            self.assertAlmostEqual(v["remaining_usd"], 0.01, places=6)   # 1.0 - 0.99
            res = orq.run(run_ts=datetime(2026, 11, 24, tzinfo=timezone.utc))
            self.assertEqual(res["reason"], "blocked_budget")
            # el mensual también ve el gasto semanal
            self.assertAlmostEqual(orq._budget_view("2026-11")["spent_month_aggregate_usd"], 0.99)

    def test_weekly_cap_scope_weekly_countries_counts_only_co(self):
        """Flag weekly_monthly_cap_scope=weekly_countries: el subtope mensual del
        semanal CO ignora MX/DO/CR; el mensual (y el agregado) siguen sumando todo."""
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = _w(td, budget={"monthly_spend_cap_usd": 1.0,
                                                          "weekly_spend_cap_usd": 0.5,
                                                          "weekly_monthly_cap_scope": "weekly_countries"})
            now = datetime(2026, 11, 20, tzinfo=timezone.utc)
            ledger.reserve("2026-11", "m1", "MX", "google_aio", 0.6, 1, now=now)
            ledger.reserve("2026-11", "m2", "DO", "google_aio", 0.2, 1, now=now)
            ledger.reserve("2026-11", "c1", "CO", "google_aio", 0.1, 1, now=now)
            ledger.reserve("2026-W47", "w", "CO", "google_aio", 0.3, 1, now=now)
            v = orq._budget_view("2026-W48")
            self.assertEqual(v["monthly_cap_scope"], "weekly_countries:CO")
            self.assertAlmostEqual(v["spent_month_for_cap_usd"], 0.4, places=6)      # CO 0.1 + 0.3
            self.assertAlmostEqual(v["spent_month_aggregate_usd"], 1.2, places=6)    # 4 países
            self.assertAlmostEqual(v["remaining_usd"], 0.5, places=6)                # min(0.5, 1.0-0.4)
            # el periodo MENSUAL sigue agregando todos los países contra su tope
            vm = orq._budget_view("2026-11")
            self.assertEqual(vm["monthly_cap_scope"], "all")
            self.assertAlmostEqual(vm["spent_month_for_cap_usd"], 1.2, places=6)
            self.assertAlmostEqual(vm["remaining_usd"], 0.0, places=6)
            res = orq.run(run_ts=datetime(2026, 11, 24, tzinfo=timezone.utc))
            self.assertFalse(res["halted"], res)

    def test_weekly_cap_scope_default_all_and_invalid(self):
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = _w(td, budget={"monthly_spend_cap_usd": 1.0,
                                                          "weekly_spend_cap_usd": 0.5})
            ledger.reserve("2026-11", "m1", "MX", "google_aio", 0.9, 1,
                           now=datetime(2026, 11, 20, tzinfo=timezone.utc))
            v = orq._budget_view("2026-W48")
            self.assertEqual(v["monthly_cap_scope"], "all")
            self.assertAlmostEqual(v["remaining_usd"], 0.1, places=6)
        d = valid_dict(); d["budget"]["weekly_monthly_cap_scope"] = "CO"
        with self.assertRaises(ConfigError):
            load_config_dict(d)

    def test_coverage_minimum_two_applies_weekly(self):
        rows = country_rows()
        for r in rows:
            r["n_replicates"] = "3"
        def handler(engine, unit):
            if unit["country_iso"] == "CO" and int(unit["replicate_id"]) == 3:
                return {"status": "error", "message": "boom", "retryable": False}
            return {"ok": True}
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = _w(td, rows=rows, handler=handler)
            orq.config.minimum_valid_replicates_by_country = {"CO": 2}
            res = orq.run(run_ts=datetime(2026, 11, 24, tzinfo=timezone.utc))
            self.assertFalse(res["halted"], res)
            self.assertEqual(res["countries"][0]["status"], "published")
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = _w(td, rows=rows, handler=handler)
            orq.config.minimum_valid_replicates_by_country = {}
            res = orq.run(run_ts=datetime(2026, 11, 24, tzinfo=timezone.utc))
            self.assertTrue(res["halted"])

    def test_check_only_weekly_reports_only_co(self):
        with tempfile.TemporaryDirectory() as td:
            orq, cli, *_ = _w(td)
            rep = orq.check_only()
            self.assertEqual(list(rep["countries"]), ["CO"])
            self.assertEqual(rep["budget"]["kind"], "weekly")
            self.assertEqual(cli.calls, [])

    def test_monthly_run_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = make(td, country_rows(), db=FakeDB(), period="2026-10")
            res = orq.run()
            self.assertEqual([c["country"] for c in res["countries"]], ["MX", "CO", "DO", "CR"])


if __name__ == "__main__":
    unittest.main()
