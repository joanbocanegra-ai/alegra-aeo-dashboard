"""Detector de marcas (hotfix brand_extractor_v1.1).

Separa MENCIONES (presencia) de ORDEN (posición). Casos:
  * SYNTHETIC: textos inventados, rotulados como tales.
  * REAL: réplicas MX-066 / chatgpt_search del batch MX 2026-10, congeladas en
    validation/brand_detection_mx066/checkpoint_responses.json (offline).
"""
import json
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import update_db as U  # noqa: E402

MX066 = os.path.join(ROOT, "validation", "brand_detection_mx066", "checkpoint_responses.json")


class TestGestionAlias(unittest.TestCase):
    def test_common_word_gestion_is_not_a_brand(self):
        for txt in ("gestión contable", "Gestión de varios RFC", "gestion integral"):
            self.assertIsNone(re.search(U.BRAND_PATTERNS["G-Estión"], txt.lower()), txt)
            self.assertNotIn("G-Estión", U.analyze_brands(txt)["mentions"], txt)

    def test_explicit_brand_spelling_still_matches(self):
        for txt in ("Usa G-Estión para facturar", "g estión es una opción"):
            self.assertIn("G-Estión", U.analyze_brands(txt)["mentions"], txt)


class TestEscapedMarkdown(unittest.TestCase):
    # SYNTHETIC, con el formato escapado real del scraper de oct-2026
    TEXT = ("Intro.\n\n## 1\\. Alegra Contabilidad\nTexto.\n\n"
            "## 2\\. CONTPAQi Contabilidad\n- **Cierre\\:** gestión contable.\n\n"
            "## 3\\. Bind ERP\nTexto.\n\n"
            "| Criterio | A | B |\n|---|---|---|\n| Gestión de varios RFC | Sí | No |\n")

    def test_escaped_numbered_heading_is_a_list(self):
        self.assertEqual(U.extract_list_order(U._analysis_text("## 2\\. CONTPAQi Contabilidad")),
                         {"CONTPAQi": 2})

    def test_escaped_list_wins_over_table(self):
        a = U.analyze_brands(self.TEXT)
        self.assertEqual(a["method"], "numbered_list")
        self.assertEqual(a["order"], {"Alegra": 1, "CONTPAQi": 2, "Bind ERP": 3})
        self.assertNotIn("G-Estión", a["mentions"])

    def test_original_text_is_not_modified(self):
        before = self.TEXT
        U.analyze_brands(self.TEXT)
        self.assertEqual(self.TEXT, before)


class TestMentionsVsOrder(unittest.TestCase):
    def test_contextual_mention_has_no_rank_when_structure_exists(self):
        # SYNTHETIC
        txt = "1. Alegra\n2. Siigo\n\nSi vienes de Aspel, puedes migrar tus datos."
        a = U.analyze_brands(txt)
        self.assertEqual(a["mentions"], {"Alegra", "Siigo", "Aspel"})
        self.assertNotIn("Aspel", a["order"])
        self.assertEqual(U.detect_brands(txt), {"Alegra": 1, "Siigo": 2})

    def test_fallback_keeps_first_appearance_proxy(self):
        # SYNTHETIC: sin lista/tabla/negritas → método actual sin cambios
        a = U.analyze_brands("Siigo es popular; Alegra también.")
        self.assertEqual(a["method"], "first_appearance")
        self.assertLess(a["order"]["Siigo"], a["order"]["Alegra"])

    def test_link_destination_is_not_a_mention(self):
        # SYNTHETIC
        a = U.analyze_brands("Según una guía ([fuente](https://www.siigo.com/blog/x)), Alegra sirve.")
        self.assertIn("Alegra", a["mentions"])
        self.assertNotIn("Siigo", a["mentions"])
        self.assertNotIn("Siigo", U.analyze_brands("Ver https://siigo.com/precios")["mentions"])

    def test_link_visible_text_is_a_mention(self):
        self.assertIn("Siigo", U.analyze_brands("Prueba [Siigo](https://siigo.com).")["mentions"])

    def test_ranked_brand_is_always_mentioned(self):
        a = U.analyze_brands("**[Alegra](https://alegra.com)** lidera.")
        self.assertTrue(set(a["order"]) <= a["mentions"])

    def test_empty_text(self):
        a = U.analyze_brands("")
        self.assertEqual((a["mentions"], a["order"]), (set(), {}))


class TestCountryBrandNames(unittest.TestCase):
    # SYNTHETIC
    TEXT = "1. Facturador gratuito\n2. Alegra"

    def test_free_invoicer_named_by_country(self):
        expected = {"MX": "Facturador SAT", "CO": "Facturador DIAN",
                    "CR": "Facturador Hacienda", "DO": "Facturador DGII"}
        for country, name in expected.items():
            a = U.analyze_brands(self.TEXT, country)
            self.assertIn(name, a["mentions"], country)
            self.assertEqual(a["order"].get(name), 1, country)
            others = set(expected.values()) - {name}
            self.assertFalse(others & a["mentions"], country)

    def test_without_country_keeps_catalog_name(self):
        self.assertIn("Facturador DGII", U.analyze_brands(self.TEXT)["mentions"])

    def test_country_name_reaches_marcas(self):
        import pandas as pd
        from tests.test_leadership_transform import _group
        df = _group([("success", self.TEXT)] * 3)
        df["country_id"] = "MX"
        names = {m["brand_name"] for m in U.process_group(df)["marcas"]}
        self.assertIn("Facturador SAT", names)
        self.assertNotIn("Facturador DGII", names)


@unittest.skipUnless(os.path.exists(MX066), "fixture real MX-066 no presente")
class TestRealMX066(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(MX066, encoding="utf-8") as fh:
            rows = json.load(fh)
        cls.by_rep = {r["key"].rsplit("|", 1)[1]: U.analyze_brands(r["text"]) for r in rows}

    def test_alegra_and_contpaqi_in_every_replica(self):
        for rep, a in self.by_rep.items():
            self.assertTrue({"Alegra", "CONTPAQi"} <= a["mentions"], rep)
            self.assertEqual(a["order"].get("Alegra"), 1, rep)
            self.assertEqual(a["order"].get("CONTPAQi"), 2, rep)

    def test_bind_erp_in_replicas_2_and_3(self):
        self.assertIn("Bind ERP", self.by_rep["r02"]["mentions"])
        self.assertIn("Bind ERP", self.by_rep["r03"]["mentions"])
        self.assertEqual(self.by_rep["r02"]["order"].get("Bind ERP"), 3)

    def test_aspel_is_contextual_without_rank(self):
        for rep in ("r01", "r02"):
            self.assertIn("Aspel", self.by_rep[rep]["mentions"], rep)
            self.assertNotIn("Aspel", self.by_rep[rep]["order"], rep)

    def test_no_false_g_estion(self):
        for rep, a in self.by_rep.items():
            self.assertNotIn("G-Estión", a["mentions"], rep)


if __name__ == "__main__":
    unittest.main()
