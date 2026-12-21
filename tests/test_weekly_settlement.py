"""Liquidación auditable (closed_run_settlement) en periodos semanales — OFFLINE."""
import itertools
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from gs_automation.errors import classify_response
from gs_automation.ledger import SpendLedger
from gs_automation.settlement_review import build_review, settle
from tests.fakes import FakeDfsClient
from tests.test_sequential_orchestrator import country_rows
from tests.test_weekly_periods import DBWithRange, _w

_ids = itertools.count(1)
_TMP = []


def _revdir():
    d = tempfile.mkdtemp(prefix="gs-reviews-")
    _TMP.append(d)
    return d


def tearDownModule():
    import shutil
    for d in _TMP:
        shutil.rmtree(d, ignore_errors=True)


class ReceiptClient(FakeDfsClient):
    """Cliente fake que devuelve cuerpos DataForSEO con task id y costo (como DfsClient)."""

    def __init__(self, cost="0.004", **kw):
        super().__init__(lambda e, u: {"ok": True}, **kw)
        self.cost = cost

    def post_unit(self, engine, unit, path):
        self.calls.append(dict(unit))
        tid = f"task-{next(_ids)}"
        item = ({"items": [{"markdown": "texto", "sources": []}]} if engine == "chatgpt_search"
                else {"items": [{"type": "ai_overview", "markdown": "aio", "references": []}]})
        body = json.dumps({"version": "0.1", "status_code": 20000, "status_message": "Ok.",
                           "cost": float(self.cost),
                           "tasks": [{"id": tid, "status_code": 20000, "status_message": "Ok.",
                                      "cost": float(self.cost), "result": [item]}]})
        out = classify_response(200, body)
        out.response_text, out.http_status = body, 200
        out.provider_task_id, out.reported_cost_usd = tid, self.cost
        return out


def run_weekly(td, auto=True, cost="0.004", budget=None):
    orq, cli, chk, ledger, alloc = _w(td, db=DBWithRange(), budget=budget)
    orq.client = ReceiptClient(cost=cost, balance=1000.0)
    orq.config.budget.auto_settle_after_publish = auto
    orq.config.budget.settlement_reviews_dir = _revdir()
    res = orq.run(run_ts=datetime(2026, 11, 24, 15, tzinfo=timezone.utc))
    return orq, res, ledger


class TestAutoSettlement(unittest.TestCase):
    def test_weekly_publish_then_auto_settle_to_confirmed(self):
        with tempfile.TemporaryDirectory() as td:
            orq, res, ledger = run_weekly(td)
            self.assertEqual(res["countries"][0]["status"], "published", res)
            s = res["settlement"]["CO"]
            self.assertTrue(s["applied"], s)
            # 3 intentos (1 centinela + 2 motores): reservas 0.004*1.15 = 0.0046 c/u → liquidado a 0.004 c/u
            self.assertAlmostEqual(s["budget_before_usd"], 0.0138, places=9)
            self.assertAlmostEqual(ledger.spent("2026-W48"), 0.012, places=9)
            self.assertEqual(s["released_usd"], "0.0018")
            self.assertEqual(s["protected_attempts"], 0)
            # historial intacto: intentos y reservas originales se conservan
            self.assertEqual(ledger.summary("2026-W48")["entries"], 3)
            self.assertAlmostEqual(ledger.summary("2026-W48")["reserved_usd"], 0.0138)
            bd = ledger.budget_breakdown("2026-W48")
            self.assertAlmostEqual(bd["confirmed_settled_usd"], 0.012)
            self.assertAlmostEqual(bd["open_reservations_usd"], 0.0)
            # evidencia auditable fuera del estado
            rd = Path(s["review_dir"])
            for f in ("review.json", "attempts_audit.json", "application.json"):
                self.assertTrue((rd / f).is_file(), f)
            # el agregado mensual ve lo confirmado
            v = orq._budget_view("2026-W49")
            self.assertAlmostEqual(v["spent_month_aggregate_usd"], 0.012, places=6)
            self.assertAlmostEqual(v["month_confirmed_settled_usd"], 0.012, places=6)

    def test_auto_settle_disabled_keeps_reservations(self):
        with tempfile.TemporaryDirectory() as td:
            orq, res, ledger = run_weekly(td, auto=False)
            self.assertNotIn("settlement", res)
            self.assertAlmostEqual(ledger.spent("2026-W48"), 0.0138, places=9)
            self.assertAlmostEqual(ledger.budget_breakdown("2026-W48")["open_reservations_usd"], 0.0138)

    def test_settlement_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            orq, res, ledger = run_weekly(td)
            before = Path(ledger._jsonl("2026-W48")).read_bytes()
            rec = settle(td, "2026-W48", "CO", _revdir(), reason="re-intento manual")
            self.assertFalse(rec["applied"])                       # ya no hay excedente
            self.assertEqual(Path(ledger._jsonl("2026-W48")).read_bytes(), before)

    def test_unknown_cost_stays_protected(self):
        with tempfile.TemporaryDirectory() as td:
            led = SpendLedger(td)
            key = "2026-W48|CO-001|CO|google_aio|r01"
            led.reserve("2026-W48", key, "CO", "google_aio", 0.0138, 1)
            led.record_outcome("2026-W48", key, 1, "timeout_unknown")
            Path(td, "published-2026-W48-CO.json").write_text(json.dumps(
                {"period": "2026-W48", "country": "CO", "batch_id": "20261124T150000Z"}))
            rec = settle(td, "2026-W48", "CO", _revdir(),
                         reason="prueba")
            self.assertFalse(rec["applied"])
            self.assertAlmostEqual(led.spent("2026-W48"), 0.0138)
            self.assertEqual(rec["review"]["countries"]["CO"]["protected_attempts"], 1)

    def test_not_closed_country_not_settled(self):
        with tempfile.TemporaryDirectory() as td:
            led = SpendLedger(td)
            key = "2026-W48|CO-001|CO|google_aio|r01"
            led.reserve("2026-W48", key, "CO", "google_aio", 0.0138, 1)
            led.record_outcome("2026-W48", key, 1, "success", receipt={"reported_cost_usd": "0.002"})
            rev = build_review(td, "2026-W48", "CO", os.path.join(_revdir(), "r"))
            self.assertEqual(rev["candidate_release_usd"], "0")
            self.assertIn("country_not_closed", rev["countries"]["CO"]["reasons"])

    def test_review_refuses_to_write_inside_state(self):
        with tempfile.TemporaryDirectory() as td:
            SpendLedger(td).reserve("2026-W48", "2026-W48|CO-001|CO|google_aio|r01",
                                    "CO", "google_aio", 0.01, 1)
            with self.assertRaises(ValueError):
                build_review(td, "2026-W48", "CO", os.path.join(td, "rev"))

    def test_settled_week_frees_room_for_next_week_gate(self):
        """Con reservas abiertas la semana siguiente no cabe; tras liquidar sí."""
        with tempfile.TemporaryDirectory() as td:
            # cota CO = 2 u × 0.0046 × 3 + centinela 0.0046 = 0.0322; tope mensual 0.04
            budget = {"monthly_spend_cap_usd": 0.04, "weekly_spend_cap_usd": 0.04}
            orq, res, ledger = run_weekly(td, auto=False, budget=budget)
            orq.config.period = "2026-W49"
            # abierto: 0.04 - 0.0138 = 0.0262 ; tras liquidar: 0.04 - 0.012 = 0.028
            self.assertAlmostEqual(orq._budget_view("2026-W49")["remaining_usd"], 0.0262, places=6)
            settle(td, "2026-W48", "CO", _revdir(), reason="manual")
            self.assertAlmostEqual(orq._budget_view("2026-W49")["remaining_usd"], 0.028, places=6)
            self.assertAlmostEqual(orq._budget_view("2026-W49")["spent_month_aggregate_usd"], 0.012, places=6)


if __name__ == "__main__":
    unittest.main()
