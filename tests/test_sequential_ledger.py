"""Ledger de gasto durable: tope acumulado, reserva PREVIA y reintentos (offline).

Requisitos duros:
  * Cada intento se PRE-CARGA (se reserva el costo) ANTES de la llamada HTTP.
  * Un resultado DESCONOCIDO (timeout) NO se reembolsa: el proveedor puede
    haber facturado; el ledger lo mantiene conservadoramente.
  * Los intentos por unidad son durables a través de reinicios: una reanudación
    no puede superar `max_attempts` por unidad ni el tope mensual acumulado.
  * Se conservan estadísticas de costo por país y por minuto.
  * Un país detenido no "baja" en prioridad: el ledger sólo acumula, nunca
    reduce el total por debajo de lo ya reservado.
"""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from gs_automation.ledger import BudgetExceeded, SpendLedger

UTC = timezone.utc
T0 = datetime(2026, 10, 15, 15, 0, 0, tzinfo=UTC)


def led(td):
    return SpendLedger(td)


class TestReserveAndTotals(unittest.TestCase):
    def test_reserve_precharges_and_accumulates(self):
        with tempfile.TemporaryDirectory() as td:
            L = led(td)
            L.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 1, now=T0)
            L.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 2,
                      now=T0 + timedelta(seconds=30))
            self.assertAlmostEqual(L.spent("2026-10"), 0.008, places=9)

    def test_reserve_is_counted_before_the_call_exists(self):
        # No existe ninguna llamada; aun así el costo ya está reservado.
        with tempfile.TemporaryDirectory() as td:
            L = led(td)
            L.reserve("2026-10", "k1", "MX", "google_aio", 0.004, 1, now=T0)
            self.assertAlmostEqual(L.spent("2026-10"), 0.004, places=9)

    def test_cap_blocks_before_writing_and_leaves_total_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            L = led(td)
            L.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.6, 1, cap=1.0, now=T0)
            with self.assertRaises(BudgetExceeded):
                L.reserve("2026-10", "k2", "MX", "chatgpt_search", 0.6, 1,
                          cap=1.0, now=T0)
            self.assertAlmostEqual(L.spent("2026-10"), 0.6, places=9)

    def test_exact_cap_is_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            L = led(td)
            L.reserve("2026-10", "k1", "MX", "chatgpt_search", 1.0, 1, cap=1.0, now=T0)
            self.assertAlmostEqual(L.spent("2026-10"), 1.0, places=9)


class TestUnknownOutcomeIsConservative(unittest.TestCase):
    def test_timeout_unknown_is_not_refunded(self):
        with tempfile.TemporaryDirectory() as td:
            L = led(td)
            L.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 1, now=T0)
            L.record_outcome("2026-10", "k1", 1, "timeout_unknown", now=T0)
            self.assertAlmostEqual(L.spent("2026-10"), 0.004, places=9)
            self.assertIn("k1", L.unknown_units("2026-10"))

    def test_known_not_charged_can_settle_lower_only_when_explicit(self):
        # Único caso en que el total puede bajar: un rechazo DEFINITIVO en el
        # cliente (nunca se envió la petición). No aplica a timeouts.
        with tempfile.TemporaryDirectory() as td:
            L = led(td)
            L.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 1, now=T0)
            L.settle_not_charged("2026-10", "k1", 1, now=T0)
            self.assertAlmostEqual(L.spent("2026-10"), 0.0, places=9)


class TestDurableAttemptsAcrossRestart(unittest.TestCase):
    def test_attempts_persist_across_reopen(self):
        with tempfile.TemporaryDirectory() as td:
            L1 = led(td)
            L1.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 1, now=T0)
            L1.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 2, now=T0)
            L2 = led(td)                      # reinicio del proceso
            self.assertEqual(L2.attempts("2026-10", "k1"), 2)
            self.assertAlmostEqual(L2.spent("2026-10"), 0.008, places=9)

    def test_cap_holds_across_restart_with_retries(self):
        with tempfile.TemporaryDirectory() as td:
            cap = 0.008
            L1 = led(td)
            L1.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 1, cap=cap, now=T0)
            L1.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 2, cap=cap, now=T0)
            L2 = led(td)                      # reanudación
            with self.assertRaises(BudgetExceeded):
                L2.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 3,
                           cap=cap, now=T0)
            self.assertAlmostEqual(L2.spent("2026-10"), cap, places=9)


class TestPerCountryAndMinuteStats(unittest.TestCase):
    def test_spend_is_attributed_by_country(self):
        with tempfile.TemporaryDirectory() as td:
            L = led(td)
            L.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 1, now=T0)
            L.reserve("2026-10", "k2", "CO", "google_aio", 0.002, 1, now=T0)
            by = L.spent_by_country("2026-10")
            self.assertAlmostEqual(by["MX"], 0.004, places=9)
            self.assertAlmostEqual(by["CO"], 0.002, places=9)

    def test_spend_is_attributed_by_minute(self):
        with tempfile.TemporaryDirectory() as td:
            L = led(td)
            L.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 1, now=T0)
            L.reserve("2026-10", "k2", "MX", "chatgpt_search", 0.004, 1,
                      now=T0 + timedelta(minutes=1))
            by = L.spent_by_minute("2026-10")
            self.assertEqual(len(by), 2)
            self.assertAlmostEqual(by["2026-10-15T15:00"], 0.004, places=9)

    def test_summary_shape(self):
        with tempfile.TemporaryDirectory() as td:
            L = led(td)
            L.reserve("2026-10", "k1", "MX", "chatgpt_search", 0.004, 1, now=T0)
            s = L.summary("2026-10")
            self.assertAlmostEqual(s["spent"], 0.004, places=9)
            self.assertEqual(s["entries"], 1)
            self.assertIn("MX", s["by_country"])

    def test_returns_zero_for_unknown_period(self):
        with tempfile.TemporaryDirectory() as td:
            L = led(td)
            self.assertEqual(L.spent("1999-01"), 0.0)
            self.assertEqual(L.attempts("1999-01", "nope"), 0)

    def test_remaining_never_negative(self):
        with tempfile.TemporaryDirectory() as td:
            L = led(td)
            L.reserve("2026-10", "k1", "MX", "chatgpt_search", 5.0, 1, now=T0)
            self.assertEqual(L.remaining("2026-10", 3.0), 0.0)
            self.assertAlmostEqual(L.remaining("2026-10", 20.0), 15.0, places=9)


if __name__ == "__main__":
    unittest.main()
