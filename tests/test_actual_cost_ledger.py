"""Provider-reported costs must not remain hidden behind smaller reservations."""
import tempfile
import unittest
from gs_automation.ledger import SpendLedger

class ActualCostLedgerTests(unittest.TestCase):
    def test_duplicate_reservation_cannot_erase_reported_cost(self):
        with tempfile.TemporaryDirectory() as td:
            ledger=SpendLedger(td)
            ledger.reserve('2026-10','unit','CO','google_aio',0.0046,1)
            ledger.record_outcome('2026-10','unit',1,'success',receipt={'reported_cost_usd':'0.002'})
            with self.assertRaises(ValueError):
                ledger.reserve('2026-10','unit','CO','google_aio',0.0046,1)
            self.assertAlmostEqual(ledger.summary('2026-10')['reported_cost_known_usd'],0.002)

    def test_refund_is_attempt_specific_and_cannot_refund_a_known_charge(self):
        with tempfile.TemporaryDirectory() as td:
            ledger=SpendLedger(td)
            ledger.reserve('2026-10','unit','CO','google_aio',0.0046,1)
            ledger.record_outcome('2026-10','unit',1,'success',receipt={'reported_cost_usd':'0.002'})
            with self.assertRaises(ValueError):
                ledger.settle_not_charged('2026-10','unit',1)
            ledger.reserve('2026-10','unit','CO','google_aio',0.0046,2)
            ledger.settle_not_charged('2026-10','unit',2)
            self.assertAlmostEqual(ledger.spent('2026-10'),0.0046)
            self.assertAlmostEqual(ledger.summary('2026-10')['reserved_usd'],0.0046)

    def test_explicit_cost_review_requires_the_new_bound_and_keeps_spend(self):
        from gs_automation.ledger import BudgetExceeded
        with tempfile.TemporaryDirectory() as td:
            ledger=SpendLedger(td)
            ledger.reserve('2026-10','unit','CO','google_aio',0.0046,1)
            ledger.record_outcome('2026-10','unit',1,'success',receipt={'reported_cost_usd':'0.012'})
            ledger.review_cost_deviation('2026-10','unit',1,
                approved_reservation_usd=0.012,reason='Explicit operator approval for fixture')
            self.assertEqual(ledger.cost_deviations('2026-10'),[])
            with self.assertRaises(BudgetExceeded):
                ledger.reserve('2026-10','next','CO','google_aio',0.0046,1,cap=1)
            ledger.reserve('2026-10','next','CO','google_aio',0.012,1,cap=1)
            self.assertAlmostEqual(ledger.spent('2026-10'),0.024)
            self.assertAlmostEqual(SpendLedger(td)._rebuild('2026-10')['spent'],0.024)
            with self.assertRaises(ValueError):
                ledger.review_cost_deviation('2026-10','unit',1,
                    approved_reservation_usd=0.012,reason='Cannot reuse review')

    def test_corrupt_journal_fails_closed_instead_of_resetting_cost(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            ledger=SpendLedger(td)
            ledger.reserve('2026-10','unit','CO','google_aio',0.0046,1)
            with Path(ledger._jsonl('2026-10')).open('a') as stream:
                stream.write('{truncated paid outcome')
            with self.assertRaises(RuntimeError):
                SpendLedger(td).spent('2026-10')

    def test_nonfinite_reservation_is_rejected_without_record(self):
        with tempfile.TemporaryDirectory() as td:
            ledger=SpendLedger(td)
            with self.assertRaises(ValueError):
                ledger.reserve('2026-10','unit','CO','google_aio',float('nan'),1)
            self.assertEqual(ledger.attempts('2026-10','unit'),0)

    def test_stale_index_cannot_hide_appended_provider_charge(self):
        import json
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            ledger=SpendLedger(td)
            ledger.reserve('2026-10','unit','CO','google_aio',0.0046,1)
            old_index=Path(ledger._index('2026-10')).read_bytes()
            ledger.record_outcome('2026-10','unit',1,'success',receipt={'reported_cost_usd':'0.012'})
            Path(ledger._index('2026-10')).write_bytes(old_index)
            self.assertAlmostEqual(SpendLedger(td).spent('2026-10'),0.012)

    def test_unreviewed_deviation_blocks_next_request_after_restart(self):
        with tempfile.TemporaryDirectory() as td:
            ledger=SpendLedger(td)
            ledger.reserve('2026-10','unit','CO','google_aio',0.0046,1)
            ledger.record_outcome('2026-10','unit',1,'success',receipt={'reported_cost_usd':'0.012'})
            from gs_automation.ledger import BudgetExceeded
            with self.assertRaises(BudgetExceeded):
                SpendLedger(td).reserve('2026-10','next','DO','google_aio',0.0046,1,cap=10)
            self.assertEqual(SpendLedger(td).attempts('2026-10','next'),0)

    def test_summary_distinguishes_unknown_from_known_zero_without_refund(self):
        with tempfile.TemporaryDirectory() as td:
            ledger=SpendLedger(td)
            ledger.reserve('2026-10','unknown','CO','google_aio',0.0046,1)
            ledger.record_outcome('2026-10','unknown',1,'timeout_unknown')
            ledger.reserve('2026-10','known','CO','google_aio',0.0046,1)
            ledger.record_outcome('2026-10','known',1,'success',receipt={'reported_cost_usd':'0'})
            summary=ledger.summary('2026-10')
            self.assertEqual(summary['reported_cost_known_usd'],0.0)
            self.assertEqual(summary['cost_unknown_attempts'],1)
            self.assertFalse(summary['reported_cost_complete'])
            self.assertAlmostEqual(summary['unknown_reserved_usd'],0.0046)
            self.assertAlmostEqual(summary['reserved_usd'],0.0092)
            self.assertAlmostEqual(summary['budget_used_usd'],0.0092)

    def test_higher_reported_cost_tops_up_durable_guard(self):
        with tempfile.TemporaryDirectory() as td:
            ledger=SpendLedger(td)
            ledger.reserve('2026-10','unit','CO','google_aio',0.0046,1)
            ledger.record_outcome('2026-10','unit',1,'success',
                receipt={'provider_task_id':'real-shape-fixture','reported_cost_usd':'0.012'})
            self.assertAlmostEqual(ledger.spent('2026-10'),0.012)
            self.assertAlmostEqual(SpendLedger(td).spent('2026-10'),0.012)
            self.assertAlmostEqual(ledger._rebuild('2026-10')['spent'],0.012)
