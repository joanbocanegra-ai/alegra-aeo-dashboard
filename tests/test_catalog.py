"""Pruebas del catálogo congelado + manifest esperado (offline)."""
import os
import tempfile
import unittest

from gs_automation.catalog import (
    Manifest, build_manifest, catalog_hash, freeze_catalog, load_frozen,
    verify_catalog,
)


def rows():
    def r(pid, iso, prio, active, chat=True, aio=True, reps="3"):
        return {
            "prompt_id": pid, "country_iso": iso, "priority": prio,
            "is_active": active, "prompt_text": f"prompt {pid}",
            "location_code": {"CO": "2170", "MX": "2484", "DO": "2214", "CR": "2188"}.get(iso, "2484"),
            "language_code": "es", "device": "desktop", "n_replicates": reps,
            "run_chatgpt": "TRUE" if chat else "FALSE",
            "run_ai_overview": "TRUE" if aio else "FALSE",
            "product_category": "POS", "funnel_stage": "BOFU",
            "source_producto_raw": "Alegra",
        }
    return [
        r("CO-001", "CO", "P1", "TRUE"),
        r("MX-001", "MX", "P1", "TRUE"),
        r("DO-001", "DO", "P1", "TRUE"),
        r("CR-001", "CR", "P1", "TRUE"),
        r("MX-002", "MX", "P1", "TRUE", chat=True, aio=False),   # AIO desactivado en catálogo
        r("MX-P2", "MX", "P2", "TRUE"),                          # fuera de prioridad
        r("CO-OFF", "CO", "P1", "FALSE"),                        # inactivo
        r("PE-001", "PE", "P1", "TRUE"),                         # país fuera de alcance
    ]


class TestHashAndFreeze(unittest.TestCase):
    def test_hash_is_stable_and_order_independent(self):
        a = catalog_hash(rows())
        b = catalog_hash(list(reversed(rows())))
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("sha256:"))

    def test_freezing_then_verifying(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "frozen.csv")
            h = freeze_catalog(rows(), p)
            self.assertTrue(os.path.isfile(p))
            loaded, loaded_hash = load_frozen(p)
            self.assertEqual(loaded_hash, h)
            self.assertTrue(verify_catalog(p, h))
            self.assertFalse(verify_catalog(p, "sha256:deadbeef"))


class TestManifest(unittest.TestCase):
    def test_counts_by_country_and_engine(self):
        m = build_manifest(rows(), countries=("CO", "MX", "DO", "CR"),
                           priority="P1", engines=("chatgpt_search", "google_aio"),
                           period="2026-10")
        self.assertIsInstance(m, Manifest)
        # CO-001: 3 chatgpt + 3 aio ; MX-001 igual ; MX-002 solo 3 chatgpt
        chat = sum(1 for u in m.units if u["model_source"] == "chatgpt_search")
        aio = sum(1 for u in m.units if u["model_source"] == "google_aio")
        self.assertEqual(chat, 5 * 3)        # CO,MX,DO,CR + MX-002
        self.assertEqual(aio, 4 * 3)         # MX-002 no dispara AIO
        self.assertEqual(m.counts[("MX", "google_aio")], 3)
        self.assertEqual(m.counts[("MX", "chatgpt_search")], 6)

    def test_out_of_scope_rows_are_excluded(self):
        m = build_manifest(rows(), countries=("CO", "MX", "DO", "CR"),
                           priority="P1", engines=("chatgpt_search", "google_aio"),
                           period="2026-10")
        ids = {u["prompt_id"] for u in m.units}
        self.assertNotIn("MX-P2", ids)
        self.assertNotIn("CO-OFF", ids)
        self.assertNotIn("PE-001", ids)
        self.assertEqual({u["country_iso"] for u in m.units},
                         {"CO", "MX", "DO", "CR"})

    def test_manifest_hash_matches_catalog_hash(self):
        m = build_manifest(rows(), countries=("CO", "MX", "DO", "CR"),
                           priority="P1", engines=("chatgpt_search", "google_aio"),
                           period="2026-10")
        self.assertEqual(m.catalog_hash, catalog_hash(rows()))

    def test_missing_required_country_is_error(self):
        partial = [r for r in rows() if r["country_iso"] != "CR"]
        with self.assertRaises(ValueError):
            build_manifest(partial, countries=("CO", "MX", "DO", "CR"),
                           priority="P1", engines=("chatgpt_search", "google_aio"),
                           period="2026-10")


if __name__ == "__main__":
    unittest.main()
