"""Orquestador SECUENCIAL MX→CO→DO→CR (offline; dobles etiquetados).

Política del usuario:
  * Secuencial, NO simultáneo. Orden de prioridad MX→CO→DO→CR.
  * Antes de CADA país: GET gratuito de saldo y presupuesto mensual restante.
    Si no alcanza: DETENER y alertar (TMD-SEO), sin saltar de prioridad ni
    repetir países ya publicados.
  * Publicar por país tras 100% válido, con lote único y aislado.
  * Tope de gasto acumulado durable: cada intento se pre-carga; los reintentos
    cuentan; un timeout es gasto incierto y NO se reembolsa.
"""
import os
import tempfile
import unittest
from datetime import datetime, timezone

from gs_automation.batchid import BatchIdAllocator, is_valid_batch_id
from gs_automation.catalog import catalog_hash
from gs_automation.checkpoint import CheckpointStore, ManifestMismatch
from gs_automation.config import load_config_dict
from gs_automation.ledger import SpendLedger
from gs_automation.sequential import SequentialOrchestrator
from tests.fakes import FakeDB, FakeDfsClient, FakeNotifier
from tests.test_config import valid_dict

UTC = timezone.utc
COT = ("MX", "CO", "DO", "CR")


def country_rows(flavor="A"):
    def r(pid, iso):
        return {"prompt_id": pid, "country_iso": iso, "priority": "P1",
                "is_active": "TRUE", "prompt_text": f"p {pid} [{flavor}]",
                "location_code": {"CO": "2170", "MX": "2484", "DO": "2214",
                                  "CR": "2188"}[iso],
                "language_code": "es", "device": "desktop", "n_replicates": "1",
                "run_chatgpt": "TRUE", "run_ai_overview": "TRUE",
                "product_category": "POS", "funnel_stage": "BOFU",
                "source_producto_raw": "Alegra"}
    return [r("MX-001", "MX"), r("CO-001", "CO"), r("DO-001", "DO"), r("CR-001", "CR")]


def cfg_dict(td, rows, **budget_over):
    d = valid_dict()
    d["checkpoint"]["dir"] = td
    d["catalog"]["path"] = os.path.join(td, "frozen.csv")
    d["catalog"]["hash"] = catalog_hash(rows)
    d["scope"]["order"] = list(COT)
    d["budget"]["price_per_call_usd"] = {"chatgpt_search": 0.004, "google_aio": 0.004}
    d["budget"]["retry_cost_modifier"] = 1.15
    d["budget"]["reserve_usd"] = 5.0
    d["budget"]["max_attempts"] = 3
    d["budget"]["monthly_spend_cap_usd"] = 20.0
    d["budget"].update(budget_over)
    return d


def make(td, rows, handler=lambda e, u: {"ok": True}, balance=1000.0,
         balances=None, notifier=None, db=None, period="2026-10",
         budget_over=None):
    c = load_config_dict(cfg_dict(td, rows, **(budget_over or {})))
    c.period = period
    if balances is not None:
        cli = QueueBalanceClient(handler, balances)
    else:
        cli = FakeDfsClient(handler, balance=balance)
    chk = CheckpointStore(td)
    ledger = SpendLedger(td)
    alloc = BatchIdAllocator(os.path.join(td, "batches.json"))
    orq = SequentialOrchestrator(
        c, client=cli, db=db or FakeDB(), checkpoint=chk, ledger=ledger,
        allocator=alloc, notifier=notifier, catalog_rows=rows,
        lock_path=os.path.join(td, "run.lock"))
    return orq, cli, chk, ledger, alloc


class QueueBalanceClient(FakeDfsClient):
    """Cliente fake cuyo saldo cambia por GET (para probar cortes por país)."""

    def __init__(self, handler, balances):
        super().__init__(handler, balance=balances[0] if balances else 0.0)
        self._balances = list(balances)

    def get_user_data(self):
        self.user_data_calls += 1
        bal = self._balances[min(self.user_data_calls - 1,
                                 len(self._balances) - 1)] if self._balances else None
        return {"balance": bal, "total": bal, "limits": {}, "statistics": {},
                "prices": {}}


class TestPlanNoSideEffects(unittest.TestCase):
    def test_check_only_no_network_and_no_files(self):
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = make(td, country_rows())
            rep = orq.check_only()
            self.assertEqual(cli.calls, [])
            self.assertEqual(cli.user_data_calls, 0)
            self.assertEqual(list(rep["order"]), list(COT))
            self.assertEqual(rep["units_total"], 8)          # 4 países × 2 motores
            self.assertFalse(os.path.exists(os.path.join(td, "batches.json")))
            self.assertFalse(os.path.exists(os.path.join(td, "ledger-2026-10.jsonl")))
            self.assertFalse(os.path.exists(os.path.join(td, "checkpoint-2026-10.jsonl")))

    def test_plan_reports_per_country_upper_bound(self):
        with tempfile.TemporaryDirectory() as td:
            orq, *_ = make(td, country_rows())
            rep = orq.check_only()
            # 2 unidades × 0.004 × 3 intentos × 1.15 + 1 centinela × 0.004 × 1.15 = 0.0322
            mx = rep["countries"]["MX"]
            self.assertAlmostEqual(mx["upper_bound_usd"], 0.0322, places=6)
            self.assertAlmostEqual(mx["required_balance_usd"], 5.0322, places=6)


class TestOrderedRun(unittest.TestCase):
    def test_fully_funded_publishes_four_in_order_with_distinct_batches(self):
        with tempfile.TemporaryDirectory() as td:
            db = FakeDB()
            orq, cli, chk, ledger, alloc = make(td, country_rows(), db=db)
            res = orq.run()
            self.assertFalse(res["halted"])
            self.assertEqual([c["country"] for c in res["countries"]], list(COT))
            bids = [c["batch_id"] for c in res["countries"]]
            self.assertEqual(len(set(bids)), 4)
            for b in bids:
                self.assertTrue(is_valid_batch_id(b), msg=b)
            self.assertEqual(chk.published_countries("2026-10"), sorted(COT))
            self.assertEqual({b for b, _ in db.upsert_calls}, set(bids))

    def test_user_data_checked_once_per_country_not_once_total(self):
        with tempfile.TemporaryDirectory() as td:
            orq, cli, *_ = make(td, country_rows())
            orq.run()
            self.assertEqual(cli.user_data_calls, 4)

    def test_mx_failure_stops_before_other_countries(self):
        with tempfile.TemporaryDirectory() as td:
            def h(e, u):
                if u["country_iso"] == "MX":
                    return {"fatal": True, "task_status_code": 40200, "message": "pay"}
                return {"ok": True}
            orq, cli, chk, ledger, alloc = make(td, country_rows(), handler=h)
            res = orq.run()
            self.assertTrue(res["halted"])
            self.assertEqual(res["blocked_country"], "MX")
            self.assertEqual({u["country_iso"] for u in cli.calls}, {"MX"})
            self.assertFalse(chk.is_country_published("2026-10", "MX"))

    def test_second_country_blocked_balance_halts_without_skip_or_repeat(self):
        with tempfile.TemporaryDirectory() as td:
            # saldo alto para MX (≥5.03) y muy bajo para CO.
            orq, cli, chk, ledger, alloc = make(
                td, country_rows(), balances=[50.0, 1.0])
            res = orq.run()
            self.assertTrue(res["halted"])
            self.assertEqual(res["blocked_country"], "CO")
            self.assertEqual(res["reason"], "blocked_balance")
            self.assertEqual(res["next_country"], "DO")
            self.assertAlmostEqual(res["next_required_usd"], 5.0322, places=6)
            # MX publicado; CO/DO/CR no se tocaron.
            self.assertEqual(chk.published_countries("2026-10"), ["MX"])
            self.assertEqual({u["country_iso"] for u in cli.calls}, {"MX"})

    def test_resume_skips_published_country_and_continues(self):
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = make(
                td, country_rows(), balances=[50.0, 1.0])
            orq.run()                                     # MX publicado, CO bloqueado
            cli2 = FakeDfsClient(lambda e, u: {"ok": True}, balance=1000.0)
            orq2 = SequentialOrchestrator(
                orq.config, client=cli2, db=orq.db, checkpoint=chk, ledger=ledger,
                allocator=alloc, catalog_rows=country_rows(),
                lock_path=os.path.join(td, "run.lock"))
            res = orq2.run()
            self.assertEqual({u["country_iso"] for u in cli2.calls},
                             {"CO", "DO", "CR"})            # MX NO se repite
            self.assertEqual(chk.published_countries("2026-10"),
                             sorted(["MX", "CO", "DO", "CR"]))

    def test_cap_across_restart_blocks_lower_priority(self):
        with tempfile.TemporaryDirectory() as td:
            # tope que alcanza para MX y CO (0.0322 c/u) pero NO para DO.
            orq, cli, chk, ledger, alloc = make(
                td, country_rows(), budget_over={"monthly_spend_cap_usd": 0.05})
            res = orq.run()
            self.assertTrue(res["halted"])
            self.assertEqual(res["blocked_country"], "DO")
            self.assertEqual(res["reason"], "blocked_budget")
            self.assertEqual(chk.published_countries("2026-10"), ["CO", "MX"])
            # El gasto acumulado persiste entre instancias del ledger.
            self.assertGreaterEqual(SpendLedger(td).spent("2026-10"), 0.0184 - 1e-9)

    def test_ledger_precharges_every_attempt_including_retries(self):
        with tempfile.TemporaryDirectory() as td:
            def h(e, u):
                if u["country_iso"] == "DO" and e == "chatgpt_search":
                    return {"status": "error", "retryable": True, "message": "500"}
                return {"ok": True}
            orq, cli, chk, ledger, alloc = make(
                td, country_rows(), handler=h,
                budget_over={"max_attempts": 2})
            orq.run()
            key = "2026-10|DO-001|DO|chatgpt_search|r01"
            self.assertEqual(ledger.attempts("2026-10", key), 2)
            self.assertAlmostEqual(ledger.reserved("2026-10", key),
                                   2 * 0.004 * 1.15, places=9)

    def test_timeout_unknown_is_charged_and_quarantined(self):
        with tempfile.TemporaryDirectory() as td:
            def h(e, u):
                if u["country_iso"] == "CO":
                    return {"status": "error", "retryable": True,
                            "message": "timeout", "unknown": True}
                return {"ok": True}
            orq, cli, chk, ledger, alloc = make(
                td, country_rows(), handler=h, budget_over={"max_attempts": 2})
            orq.run()
            key = "2026-10|CO-001|CO|chatgpt_search|r01"
            self.assertEqual(ledger.attempts("2026-10", key), 2)   # no se reembolsa
            self.assertIn(key, ledger.unknown_units("2026-10"))


class TestResumeSafety(unittest.TestCase):
    def test_changed_catalog_on_resume_is_rejected_without_calls(self):
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = make(td, country_rows("A"),
                                                balances=[50.0, 1.0])
            orq.run()
            # reanudación con OTRO catálogo (hash distinto)
            orq2, cli2, *_ = make(td, country_rows("B"))
            with self.assertRaises(ManifestMismatch):
                orq2.run()
            self.assertEqual(cli2.calls, [])

    def test_duplicate_units_abort_before_any_paid_call(self):
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows() + [country_rows()[0]]     # fila duplicada
            orq, cli, chk, ledger, alloc = make(td, rows)
            with self.assertRaises(ValueError):
                orq.run()
            self.assertEqual(cli.calls, [])

    def test_published_period_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as td:
            orq, cli, chk, ledger, alloc = make(td, country_rows())
            chk.mark_published("2026-10", "20261015T150000Z", {"ok": True})
            res = orq.run()
            self.assertTrue(res.get("already_published"))
            self.assertEqual(cli.calls, [])


class TestNotifications(unittest.TestCase):
    def test_blocked_balance_notifies_blocked_and_next_threshold(self):
        with tempfile.TemporaryDirectory() as td:
            n = FakeNotifier()
            orq, cli, chk, ledger, alloc = make(
                td, country_rows(), balances=[50.0, 1.0], notifier=n)
            orq.run()
            events = [s for _, s in n.sent]
            blocked = [s for s in events if s.get("event") == "bloqueado_saldo"]
            self.assertTrue(blocked)
            b = blocked[0]
            self.assertEqual(b["country"], "CO")
            self.assertEqual(b["next_country"], "DO")
            self.assertIn("next_required_usd", b)

    def test_completion_notifies_once(self):
        with tempfile.TemporaryDirectory() as td:
            n = FakeNotifier()
            orq, cli, chk, ledger, alloc = make(td, country_rows(), notifier=n)
            orq.run()
            done = [s for _, s in n.sent if s.get("event") == "secuencia_completa"]
            self.assertEqual(len(done), 1)

    def test_alert_failure_does_not_block_publication_or_rerun_db(self):
        with tempfile.TemporaryDirectory() as td:
            from gs_automation.outbox import Outbox
            db = FakeDB()
            ob = Outbox(os.path.join(td, "outbox"))
            orq, cli, chk, ledger, alloc = make(
                td, country_rows(), notifier=FakeNotifier(fail=True), db=db)
            orq.outbox = ob
            orq.run()
            self.assertEqual(chk.published_countries("2026-10"), sorted(COT))
            self.assertEqual(len(db.upsert_calls), 4)
            self.assertGreaterEqual(len(ob.pending()), 1)


if __name__ == "__main__":
    unittest.main()
