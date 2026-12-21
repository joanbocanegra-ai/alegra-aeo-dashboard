"""Registro de modelo_detectado en gs_automation (offline; sin red ni DB real)."""
import os
import tempfile
import unittest

import json

from gs_automation.modelo import (
    SENTINEL_PROMPT, STORE_NAME, detectar_modelo, empty_modelo_warning,
    inspect_modelo, is_sentinel_unit, load_detected, load_detected_record,
    normalize_modelo, save_detected, sentinel_unit_key,
    unrecognized_suffix, unrecognized_suffix_warning,
)
from gs_automation.publication_quality import (
    ensure_publication_quality, validate_publication,
)
from gs_automation.publish import rows_from_checkpoint
from gs_automation.catalog import build_manifest
from tests.fakes import FakeDB, FakeDfsClient
from tests.test_sequential_orchestrator import country_rows, make

UTC_PERIOD = "2026-12"


def _handler(engine, unit):
    if is_sentinel_unit(unit):
        return {"ok": True, "text": "Soy GPT-5.6 Luna, la versión gratuita de ChatGPT."}
    return {"ok": True}


class TestNormalizeModelo(unittest.TestCase):
    def test_known_identifiers(self):
        cases = {
            "Soy GPT-5.6 Luna": "gpt-5.6-luna",
            "GPT 5.5 Instant": "gpt-5.5-instant",
            "gpt-4o": "gpt-4o",
            "Me llamo o3-mini": "o3-mini",
            "soy o3 mini hoy": "o3-mini",
            "o1": "o1",
        }
        for text, expected in cases.items():
            self.assertEqual(normalize_modelo(text), expected, text)

    def test_no_match_or_empty_is_none(self):
        self.assertIsNone(normalize_modelo(""))
        self.assertIsNone(normalize_modelo(None))
        self.assertIsNone(normalize_modelo("soy un modelo de lenguaje de OpenAI"))

    def test_unrecognized_suffix_nova(self):
        text = "Soy GPT-5.6 Nova, un modelo nuevo."
        self.assertEqual(normalize_modelo(text), "gpt-5.6")
        self.assertEqual(unrecognized_suffix(text), "Nova")
        info = inspect_modelo(text)
        self.assertEqual(info["modelo"], "gpt-5.6")
        self.assertEqual(info["unrecognized_suffix"], "Nova")
        self.assertTrue(info["raw_excerpt"].startswith("Soy GPT-5.6 Nova"))

    def test_known_suffix_is_not_a_warning(self):
        self.assertIsNone(unrecognized_suffix("Soy GPT-5.6 Luna, la versión gratuita"))
        self.assertEqual(normalize_modelo("Soy GPT-5.6 Luna, la versión gratuita"),
                         "gpt-5.6-luna")


class TestDetectarModeloUnit(unittest.TestCase):
    def test_normalizes_sentinel_response(self):
        cli = FakeDfsClient(_handler)
        unit = {"prompt_text": "otro", "location_code": "2188",
                "language_code": "es", "country_iso": "CR"}
        self.assertEqual(detectar_modelo(cli, unit, "/v3/x"), "gpt-5.6-luna")
        self.assertEqual(len(cli.calls), 1)
        self.assertTrue(is_sentinel_unit(cli.calls[0]))

    def test_transport_error_returns_none_without_raising(self):
        class Boom:
            def post_unit(self, engine, unit, path):
                raise RuntimeError("timeout simulado")
        self.assertIsNone(detectar_modelo(Boom(), {"prompt_text": "x",
            "location_code": "2188", "language_code": "es"}, "/v3/x"))


class TestSequentialModeloDetectado(unittest.TestCase):
    def test_chatgpt_rows_have_modelo_and_aio_is_empty(self):
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            db = FakeDB()
            orq, cli, chk, ledger, alloc = make(
                td, rows, handler=_handler, db=db, period=UTC_PERIOD)
            res = orq.run()
            self.assertFalse(res["halted"], res)
            cr = next(c for c in res["countries"] if c["country"] == "CR")
            manifest = build_manifest(rows, countries=("CO", "MX", "DO", "CR"),
                                      priority="P1",
                                      engines=("chatgpt_search", "google_aio"),
                                      period=UTC_PERIOD)
            published, missing = rows_from_checkpoint(
                manifest, chk, UTC_PERIOD, batch_id=cr["batch_id"],
                country="CR")
            self.assertEqual(missing, [])
            gpt = [r for r in published if r["model_source"] == "chatgpt_search"]
            aio = [r for r in published if r["model_source"] == "google_aio"]
            self.assertTrue(gpt and aio)
            self.assertTrue(all(r["modelo_detectado"] == "gpt-5.6-luna" for r in gpt))
            self.assertTrue(all(r["modelo_detectado"] == "" for r in aio))
            sentinels = [c for c in cli.calls if is_sentinel_unit(c)]
            self.assertEqual(len(sentinels), 4)  # una por país
            self.assertEqual({c["country_iso"] for c in sentinels}, {"CO", "MX", "DO", "CR"})
            attempted, value = load_detected(td, UTC_PERIOD, "CR")
            self.assertTrue(attempted)
            self.assertEqual(value, "gpt-5.6-luna")
            self.assertEqual(ledger.attempts(UTC_PERIOD, sentinel_unit_key(UTC_PERIOD, "CR")), 1)

    def test_one_sentinel_for_many_chatgpt_units(self):
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            extra = {"prompt_id": "CO-002", "country_iso": "CO", "priority": "P1",
                     "is_active": "TRUE", "prompt_text": "p CO-002",
                     "location_code": "2170", "language_code": "es",
                     "device": "desktop", "n_replicates": "3",
                     "run_chatgpt": "TRUE", "run_ai_overview": "FALSE",
                     "product_category": "POS", "funnel_stage": "BOFU",
                     "source_producto_raw": "Alegra"}
            rows = rows + [extra]  # CO queda con 1+3 chatgpt y 1 aio; el resto 1+1
            orq, cli, chk, ledger, alloc = make(
                td, rows, handler=_handler, period=UTC_PERIOD)
            orq.run()
            self.assertEqual(sum(1 for c in cli.calls if is_sentinel_unit(c)), 4)
            co_sent = [c for c in cli.calls if is_sentinel_unit(c) and c["country_iso"] == "CO"]
            self.assertEqual(len(co_sent), 1)
            co_meas = [c for c in cli.calls if not is_sentinel_unit(c) and c["country_iso"] == "CO"
                       and c["model_source"] == "chatgpt_search"]
            self.assertEqual(len(co_meas), 4)  # 1 + 3 réplicas

    def test_failure_leaves_null_and_does_not_halt(self):
        def h(engine, unit):
            if is_sentinel_unit(unit):
                return {"ok": True, "text": "no puedo revelar esa información"}
            return {"ok": True}
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, cli, chk, ledger, alloc = make(
                td, rows, handler=h, period=UTC_PERIOD)
            res = orq.run()
            self.assertFalse(res["halted"], res)
            do = next(c for c in res["countries"] if c["country"] == "DO")
            manifest = build_manifest(rows, countries=("CO", "MX", "DO", "CR"),
                                      priority="P1",
                                      engines=("chatgpt_search", "google_aio"),
                                      period=UTC_PERIOD)
            published, missing = rows_from_checkpoint(
                manifest, chk, UTC_PERIOD, batch_id=do["batch_id"],
                country="DO")
            self.assertEqual(missing, [])
            gpt = [r for r in published if r["model_source"] == "chatgpt_search"]
            aio = [r for r in published if r["model_source"] == "google_aio"]
            self.assertTrue(all(r["modelo_detectado"] == "" for r in gpt))
            self.assertTrue(all(r["modelo_detectado"] == "" for r in aio))
            attempted, value = load_detected(td, UTC_PERIOD, "DO")
            self.assertTrue(attempted)
            self.assertIsNone(value)

    def test_resume_does_not_ask_again(self):
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            save_detected(td, UTC_PERIOD, "MX", "gpt-5.5-instant")
            orq, cli, chk, ledger, alloc = make(
                td, rows, handler=_handler, period=UTC_PERIOD)
            orq.run()
            mx_sent = [c for c in cli.calls if is_sentinel_unit(c) and c["country_iso"] == "MX"]
            self.assertEqual(mx_sent, [])
            # Los otros países sí preguntan una vez.
            self.assertEqual({c["country_iso"] for c in cli.calls if is_sentinel_unit(c)},
                             {"CO", "DO", "CR"})
            manifest = build_manifest(rows, countries=("CO", "MX", "DO", "CR"),
                                      priority="P1",
                                      engines=("chatgpt_search", "google_aio"),
                                      period=UTC_PERIOD)
            published, _ = rows_from_checkpoint(
                manifest, chk, UTC_PERIOD, batch_id=orq.allocator.get(UTC_PERIOD, "MX"),
                country="MX")
            gpt = [r for r in published if r["model_source"] == "chatgpt_search"]
            self.assertTrue(all(r["modelo_detectado"] == "gpt-5.5-instant" for r in gpt))

    def test_process_group_writes_modelo_only_on_chatgpt(self):
        import pandas as pd
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        import update_db as U
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, cli, chk, ledger, alloc = make(
                td, rows, handler=_handler, period=UTC_PERIOD)
            res = orq.run()
            cr = next(c for c in res["countries"] if c["country"] == "CR")
            manifest = build_manifest(rows, countries=("CO", "MX", "DO", "CR"),
                                      priority="P1",
                                      engines=("chatgpt_search", "google_aio"),
                                      period=UTC_PERIOD)
            published, _ = rows_from_checkpoint(
                manifest, chk, UTC_PERIOD, batch_id=cr["batch_id"],
                country="CR")
            df = pd.DataFrame(published)
            by_motor = {}
            for motor, grp in df.groupby("model_source"):
                out = U.process_group(grp)
                by_motor[motor] = out["metrica"]["modelo_detectado"]
            self.assertEqual(by_motor["chatgpt_search"], "gpt-5.6-luna")
            self.assertIsNone(by_motor["google_aio"])

    def test_empty_modelo_appears_in_coverage_and_quality_as_warning(self):
        def h(engine, unit):
            if is_sentinel_unit(unit):
                return {"ok": True, "text": "no puedo revelar esa información"}
            return {"ok": True}
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, cli, chk, ledger, alloc = make(
                td, rows, handler=h, period=UTC_PERIOD)
            res = orq.run()
            self.assertFalse(res["halted"], res)
            co = next(c for c in res["countries"] if c["country"] == "CO")
            msg = empty_modelo_warning("CO")
            self.assertIn(msg, co["modelo_detectado_warnings"])
            self.assertIn(msg, co["coverage"]["warnings"])
            manifest = build_manifest(rows, countries=("CO", "MX", "DO", "CR"),
                                      priority="P1",
                                      engines=("chatgpt_search", "google_aio"),
                                      period=UTC_PERIOD)
            published, _ = rows_from_checkpoint(
                manifest, chk, UTC_PERIOD, batch_id=co["batch_id"], country="CO")
            report = validate_publication(published)
            self.assertTrue(report["ok"])
            self.assertIn(msg, report["warnings"])
            # no bloquea la publicación
            ensure_publication_quality(published)

    def test_unrecognized_suffix_warning_and_raw_excerpt_are_stored(self):
        text = "Soy GPT-5.6 Nova, un modelo nuevo que acaba de salir."
        def h(engine, unit):
            if is_sentinel_unit(unit):
                return {"ok": True, "text": text}
            return {"ok": True}
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, cli, chk, ledger, alloc = make(
                td, rows, handler=h, period=UTC_PERIOD)
            res = orq.run()
            self.assertFalse(res["halted"], res)
            co = next(c for c in res["countries"] if c["country"] == "CO")
            msg = unrecognized_suffix_warning("CO", "Nova")
            self.assertIn(msg, co["modelo_detectado_warnings"])
            self.assertIn(msg, co["coverage"]["warnings"])
            rec = load_detected_record(td, UTC_PERIOD, "CO")
            self.assertEqual(rec["modelo"], "gpt-5.6")
            self.assertEqual(rec["unrecognized_suffix"], "Nova")
            self.assertTrue(rec["raw_excerpt"].startswith("Soy GPT-5.6 Nova"))
            self.assertLessEqual(len(rec["raw_excerpt"]), 300)
            store_path = os.path.join(td, STORE_NAME)
            stored = json.loads(open(store_path, encoding="utf-8").read())
            self.assertEqual(stored[UTC_PERIOD]["CO"]["raw_excerpt"][:20], "Soy GPT-5.6 Nova, un")
            manifest = build_manifest(rows, countries=("CO", "MX", "DO", "CR"),
                                      priority="P1",
                                      engines=("chatgpt_search", "google_aio"),
                                      period=UTC_PERIOD)
            published, _ = rows_from_checkpoint(
                manifest, chk, UTC_PERIOD, batch_id=co["batch_id"], country="CO")
            gpt = [r for r in published if r["model_source"] == "chatgpt_search"]
            self.assertTrue(all(r["modelo_detectado"] == "gpt-5.6" for r in gpt))
            self.assertTrue(all(r["modelo_unrecognized_suffix"] == "Nova" for r in gpt))
            report = validate_publication(published)
            self.assertTrue(report["ok"])
            self.assertIn(msg, report["warnings"])

    def test_fatal_401_is_not_saved_and_resume_gets_the_model(self):
        class Flip:
            def __init__(self):
                self.sentinels = 0
            def __call__(self, engine, unit):
                if is_sentinel_unit(unit):
                    self.sentinels += 1
                    if self.sentinels == 1:
                        return {"fatal": True, "kind": "auth",
                                "message": "401 Unauthorized",
                                "task_status_code": 40100}
                    return {"ok": True, "text": "Soy GPT-5.6 Luna"}
                return {"ok": True}

        handler = Flip()
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, cli, chk, ledger, alloc = make(
                td, rows, handler=handler, period=UTC_PERIOD)
            res = orq.run()
            self.assertTrue(res["halted"])
            self.assertEqual(res["reason"], "fatal")
            self.assertEqual(res["blocked_country"], "MX")
            attempted, value = load_detected(td, UTC_PERIOD, "MX")
            self.assertFalse(attempted)
            self.assertIsNone(value)
            self.assertEqual(handler.sentinels, 1)
            # Reanudación sobre el mismo checkpoint/ledger: vuelve a preguntar.
            orq2, cli2, chk2, ledger2, alloc2 = make(
                td, rows, handler=handler, period=UTC_PERIOD)
            res2 = orq2.run()
            self.assertFalse(res2["halted"], res2)
            # 1ª corrida: solo MX (401). Reanudación: MX otra vez + CO, DO y CR.
            self.assertEqual(handler.sentinels, 5)
            self.assertEqual(sum(1 for c in cli2.calls
                                 if is_sentinel_unit(c) and c["country_iso"] == "MX"), 1)
            mx = next(c for c in res2["countries"] if c["country"] == "MX")
            self.assertEqual(mx["modelo_detectado"], "gpt-5.6-luna")
            attempted, value = load_detected(td, UTC_PERIOD, "MX")
            self.assertTrue(attempted)
            self.assertEqual(value, "gpt-5.6-luna")
            manifest = build_manifest(rows, countries=("CO", "MX", "DO", "CR"),
                                      priority="P1",
                                      engines=("chatgpt_search", "google_aio"),
                                      period=UTC_PERIOD)
            published, missing = rows_from_checkpoint(
                manifest, chk2, UTC_PERIOD, batch_id=mx["batch_id"], country="MX")
            self.assertEqual(missing, [])
            gpt = [r for r in published if r["model_source"] == "chatgpt_search"]
            self.assertTrue(all(r["modelo_detectado"] == "gpt-5.6-luna" for r in gpt))

    def test_recovery_jobs_reuse_saved_modelo_without_a_new_call(self):
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            save_detected(td, UTC_PERIOD, "MX", "gpt-5.6-luna",
                          raw_text="Soy GPT-5.6 Luna")
            orq, cli, chk, ledger, alloc = make(
                td, rows, handler=_handler, period=UTC_PERIOD)
            orq._modelo_detection_enabled = lambda: False
            res = orq.run()
            self.assertFalse(res["halted"], res)
            self.assertEqual([c for c in cli.calls if is_sentinel_unit(c)], [])
            manifest = build_manifest(rows, countries=("CO", "MX", "DO", "CR"),
                                      priority="P1",
                                      engines=("chatgpt_search", "google_aio"),
                                      period=UTC_PERIOD)
            mx = next(c for c in res["countries"] if c["country"] == "MX")
            published, _ = rows_from_checkpoint(
                manifest, chk, UTC_PERIOD, batch_id=mx["batch_id"], country="MX")
            gpt = [r for r in published if r["model_source"] == "chatgpt_search"]
            aio = [r for r in published if r["model_source"] == "google_aio"]
            self.assertTrue(all(r["modelo_detectado"] == "gpt-5.6-luna" for r in gpt))
            self.assertTrue(all(not r["modelo_detectado"] for r in aio))
            # Países sin valor previo quedan vacíos, sin nueva llamada.
            co = next(c for c in res["countries"] if c["country"] == "CO")
            published_co, _ = rows_from_checkpoint(
                manifest, chk, UTC_PERIOD, batch_id=co["batch_id"], country="CO")
            gpt_co = [r for r in published_co if r["model_source"] == "chatgpt_search"]
            self.assertTrue(all(not r["modelo_detectado"] for r in gpt_co))
            from gs_automation.colombia_recovery_job import ColombiaRecoveryOrchestrator
            from gs_automation.costa_rica_recovery_job import CostaRicaRecoveryOrchestrator
            from gs_automation.mx_recovery_job import MexicoRecoveryOrchestrator
            for cls in (MexicoRecoveryOrchestrator, CostaRicaRecoveryOrchestrator,
                        ColombiaRecoveryOrchestrator):
                self.assertFalse(cls._modelo_detection_enabled(object.__new__(cls)))



if __name__ == "__main__":
    unittest.main()


# ── Proveedor como fuente primaria, centinela como contraste (23/11/2026) ────
from gs_automation.api import ApiOutcome, parse_engine_result
from gs_automation.modelo import (
    mismatch_modelo_warning, mixed_modelo_warning, modelo_family,
    modelos_coinciden, normalize_provider_model, resolve_modelo,
)


def _published(rows, chk, orq_res, country):
    manifest = build_manifest(rows, countries=("CO", "MX", "DO", "CR"),
                              priority="P1",
                              engines=("chatgpt_search", "google_aio"),
                              period=UTC_PERIOD)
    c = next(x for x in orq_res["countries"] if x["country"] == country)
    published, missing = rows_from_checkpoint(
        manifest, chk, UTC_PERIOD, batch_id=c["batch_id"], country=country)
    return c, published, missing


class TestProveedorModeloUnit(unittest.TestCase):
    def test_normalize_provider_model_keeps_literal(self):
        self.assertEqual(normalize_provider_model("gpt-6"), "gpt-6")
        self.assertEqual(normalize_provider_model(" GPT-6 "), "gpt-6")
        self.assertEqual(normalize_provider_model("GPT 6.1 Luna"), "gpt-6.1-luna")
        self.assertIsNone(normalize_provider_model(""))
        self.assertIsNone(normalize_provider_model(None))

    def test_family_and_comparison(self):
        self.assertEqual(modelo_family("gpt-6-luna"), "gpt-6")
        self.assertTrue(modelos_coinciden("gpt-6", "gpt-6-luna"))
        self.assertTrue(modelos_coinciden("GPT-6", "gpt-6"))
        self.assertFalse(modelos_coinciden("gpt-6", "gpt-5.6-luna"))
        self.assertTrue(modelos_coinciden("gpt-6", None))
        self.assertTrue(modelos_coinciden(None, "gpt-6"))

    def test_resolve_prefers_provider(self):
        self.assertEqual(resolve_modelo("gpt-6", "gpt-5.6-luna"), ("gpt-6", "proveedor"))
        self.assertEqual(resolve_modelo("", "gpt-6-luna"), ("gpt-6-luna", "centinela"))
        self.assertEqual(resolve_modelo(None, None), (None, None))

    def test_parse_engine_result_reads_result_model(self):
        out = ApiOutcome(True, task={"status_code": 20000},
                         result=[{"model": "gpt-6",
                                  "items": [{"markdown": "hola", "sources": []}]}])
        parsed = parse_engine_result("chatgpt_search", out)
        self.assertEqual(parsed["status"], "success")
        self.assertEqual(parsed["provider_model"], "gpt-6")
        out2 = ApiOutcome(True, task={"status_code": 20000},
                          result=[{"model": "", "items": [{"markdown": "hola"}]}])
        self.assertNotIn("provider_model", parse_engine_result("chatgpt_search", out2))


class TestSequentialProveedorModelo(unittest.TestCase):
    def test_provider_value_wins_and_sentinel_is_still_asked(self):
        def h(engine, unit):
            if is_sentinel_unit(unit):
                return {"ok": True, "text": "Soy GPT-6 Luna", "model": "gpt-6"}
            return {"ok": True, "model": "gpt-6"} if engine == "chatgpt_search" else {"ok": True}
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, cli, chk, ledger, alloc = make(td, rows, handler=h, period=UTC_PERIOD)
            res = orq.run()
            self.assertFalse(res["halted"], res)
            c, published, missing = _published(rows, chk, res, "CR")
            self.assertEqual(missing, [])
            gpt = [r for r in published if r["model_source"] == "chatgpt_search"]
            aio = [r for r in published if r["model_source"] == "google_aio"]
            self.assertTrue(all(r["modelo_detectado"] == "gpt-6" for r in gpt))
            self.assertTrue(all(r["modelo_fuente"] == "proveedor" for r in gpt))
            self.assertTrue(all(r["modelo_centinela"] == "gpt-6-luna" for r in gpt))
            self.assertTrue(all(r["modelo_detectado"] == "" for r in aio))
            # misma familia: sin aviso de discrepancia
            self.assertEqual(c["modelo_detectado_warnings"], [])
            self.assertEqual(c["modelo_detectado"], "gpt-6")
            self.assertEqual(sum(1 for x in cli.calls if is_sentinel_unit(x)), 4)
            self.assertEqual(validate_publication(published)["warnings"], [])

    def test_mismatch_between_provider_and_sentinel_warns_without_halting(self):
        def h(engine, unit):
            if is_sentinel_unit(unit):
                return {"ok": True, "text": "Soy GPT-5.6 Luna"}
            return {"ok": True, "model": "gpt-6"} if engine == "chatgpt_search" else {"ok": True}
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, cli, chk, ledger, alloc = make(td, rows, handler=h, period=UTC_PERIOD)
            res = orq.run()
            self.assertFalse(res["halted"], res)
            c, published, _ = _published(rows, chk, res, "DO")
            msg = mismatch_modelo_warning("DO", "gpt-6", "gpt-5.6-luna")
            self.assertIn(msg, c["modelo_detectado_warnings"])
            self.assertIn(msg, c["coverage"]["warnings"])
            gpt = [r for r in published if r["model_source"] == "chatgpt_search"]
            self.assertTrue(all(r["modelo_detectado"] == "gpt-6" for r in gpt))
            report = validate_publication(published)
            self.assertTrue(report["ok"])
            self.assertIn(msg, report["warnings"])
            ensure_publication_quality(published)

    def test_provider_present_and_sentinel_fails_has_no_empty_warning(self):
        def h(engine, unit):
            if is_sentinel_unit(unit):
                return {"ok": True, "text": "no puedo revelar esa información"}
            return {"ok": True, "model": "gpt-6"} if engine == "chatgpt_search" else {"ok": True}
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, cli, chk, ledger, alloc = make(td, rows, handler=h, period=UTC_PERIOD)
            res = orq.run()
            c, published, _ = _published(rows, chk, res, "CO")
            self.assertNotIn(empty_modelo_warning("CO"), c["modelo_detectado_warnings"])
            gpt = [r for r in published if r["model_source"] == "chatgpt_search"]
            self.assertTrue(all(r["modelo_detectado"] == "gpt-6" for r in gpt))
            self.assertTrue(all(r["modelo_centinela"] == "" for r in gpt))

    def test_empty_provider_falls_back_to_sentinel(self):
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, cli, chk, ledger, alloc = make(td, rows, handler=_handler, period=UTC_PERIOD)
            res = orq.run()
            _, published, _ = _published(rows, chk, res, "MX")
            gpt = [r for r in published if r["model_source"] == "chatgpt_search"]
            self.assertTrue(all(r["modelo_detectado"] == "gpt-5.6-luna" for r in gpt))
            self.assertTrue(all(r["modelo_fuente"] == "centinela" for r in gpt))


class TestProcessGroupProveedor(unittest.TestCase):
    """process_group: solo réplicas exitosas; el proveedor manda sobre el centinela."""

    def _group(self, replicas):
        """replicas: lista de (status, modelo_detectado, modelo_fuente)."""
        import pandas as pd
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        import update_db as U
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, cli, chk, ledger, alloc = make(td, rows, handler=_handler, period=UTC_PERIOD)
            res = orq.run()
            _, published, _ = _published(rows, chk, res, "CO")
        base = [dict(r) for r in published if r["model_source"] == "chatgpt_search"][0]
        grp = []
        for i, (status, valor, fuente) in enumerate(replicas, start=1):
            r = dict(base, replicate_id=i, status=status,
                     modelo_detectado=valor, modelo_fuente=fuente)
            if status != "success":
                r["raw_response_text"] = ""
            r["run_id"] = f"{base['run_id']}-{i}"
            grp.append(r)
        return U.process_group(pd.DataFrame(grp))["metrica"]

    def test_all_replicas_agree(self):
        m = self._group([("success", "gpt-6", "proveedor")] * 3)
        self.assertEqual(m["modelo_detectado"], "gpt-6")

    def test_failed_replica_with_inherited_sentinel_is_ignored(self):
        # La réplica fallida trae el valor del centinela, como lo dejaba el diff v1.
        m = self._group([("success", "gpt-6", "proveedor"),
                         ("error", "gpt-6-luna", "centinela"),
                         ("success", "gpt-6", "proveedor")])
        self.assertEqual(m["modelo_detectado"], "gpt-6")

    def test_co081_noviembre_two_provider_one_failed_sentinel_luna(self):
        # Caso real CO-081 de noviembre (metricas.id 3055): r01 fallida
        # (50401/50401/40107), r02 y r03 con gpt-6 del proveedor, centinela gpt-6-luna.
        m = self._group([("error", "gpt-6-luna", "centinela"),
                         ("success", "gpt-6", "proveedor"),
                         ("success", "gpt-6", "proveedor")])
        self.assertEqual(m["modelo_detectado"], "gpt-6")
        self.assertEqual(m["num_success"], 2)

    def test_success_without_provider_value_does_not_cancel_provider(self):
        # Réplica buena sin `model` (fallback al centinela por réplica).
        m = self._group([("success", "gpt-6", "proveedor"),
                         ("success", "gpt-6-luna", "centinela"),
                         ("success", "gpt-6", "proveedor")])
        self.assertEqual(m["modelo_detectado"], "gpt-6")

    def test_sentinel_only_when_no_provider_value(self):
        m = self._group([("success", "gpt-6-luna", "centinela")] * 3)
        self.assertEqual(m["modelo_detectado"], "gpt-6-luna")

    def test_legacy_rows_without_fuente(self):
        m = self._group([("success", "gpt-5.6-luna", "")] * 3)
        self.assertEqual(m["modelo_detectado"], "gpt-5.6-luna")

    def test_mixed_provider_values_leave_null(self):
        m = self._group([("success", "gpt-6", "proveedor"),
                         ("success", "gpt-6.1", "proveedor"),
                         ("success", "gpt-6", "proveedor")])
        self.assertIsNone(m["modelo_detectado"])

    def test_mixed_provider_values_warn_in_quality(self):
        rows = [
            {"model_source": "chatgpt_search", "country_id": "CO",
             "modelo_detectado": "gpt-6", "modelo_fuente": "proveedor"},
            {"model_source": "chatgpt_search", "country_id": "CO",
             "modelo_detectado": "gpt-6.1", "modelo_fuente": "proveedor"},
        ]
        from gs_automation.publication_quality import _modelo_detectado_warnings
        self.assertIn(mixed_modelo_warning("CO", {"gpt-6", "gpt-6.1"}),
                      _modelo_detectado_warnings(rows))


class TestFallidaNoHeredaCentinela(unittest.TestCase):
    def test_runner_error_record_has_no_modelo(self):
        from gs_automation.checkpoint import CheckpointStore
        from gs_automation.config import load_config_dict
        from gs_automation.runner import Runner
        from tests.test_sequential_orchestrator import cfg_dict

        def h(engine, unit):
            if is_sentinel_unit(unit):
                return {"ok": True, "text": "Soy GPT-6 Luna", "model": "gpt-6"}
            if engine == "chatgpt_search" and unit.get("country_iso") == "CO":
                return {"status": "error", "message": "Internal Error - Timeout."}
            return {"ok": True, "model": "gpt-6"} if engine == "chatgpt_search" else {"ok": True}

        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            c = load_config_dict(cfg_dict(td, rows))
            c.period = UTC_PERIOD
            chk = CheckpointStore(td)
            runner = Runner(c, client=FakeDfsClient(h, balance=1000.0), checkpoint=chk,
                            catalog_rows=rows, lock_path=os.path.join(td, "run.lock"))
            runner.execute()
            state = chk.load(UTC_PERIOD)
            gpt = {k: v for k, v in state.items() if "|chatgpt_search|" in k}
            failed = [v for k, v in gpt.items() if "|CO|" in k]
            ok = [v for k, v in gpt.items() if "|CO|" not in k]
            self.assertTrue(failed and ok)
            for v in failed:
                self.assertNotEqual(v["status"], "success")
                self.assertNotIn("modelo_detectado", v["payload"])
                self.assertNotIn("modelo_fuente", v["payload"])
            for v in ok:
                self.assertEqual(v["payload"]["modelo_detectado"], "gpt-6")
                self.assertEqual(v["payload"]["modelo_fuente"], "proveedor")
            store = json.load(open(os.path.join(td, STORE_NAME), encoding="utf-8"))
            self.assertEqual(store[UTC_PERIOD]["CR"]["fuente_modelo"], "proveedor")
            # v3: CO no tiene ChatGPT terminado, así que no se toca fuente_modelo.
            self.assertNotIn("fuente_modelo", store[UTC_PERIOD]["CO"])


class TestStoreProveedorYCentinela(unittest.TestCase):
    def test_sequential_store_keeps_both_values_and_fuente(self):
        def h(engine, unit):
            if is_sentinel_unit(unit):
                return {"ok": True, "text": "Soy GPT-6 Luna"}
            return {"ok": True, "model": "gpt-6"} if engine == "chatgpt_search" else {"ok": True}
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            orq, cli, chk, ledger, alloc = make(td, rows, handler=h, period=UTC_PERIOD)
            orq.run()
            rec = load_detected_record(td, UTC_PERIOD, "CR")
            self.assertEqual(rec["modelo"], "gpt-6-luna")
            self.assertEqual(rec["modelo_centinela"], "gpt-6-luna")
            self.assertEqual(rec["modelo_proveedor"], "gpt-6")
            self.assertEqual(rec["modelo_proveedor_valores"], ["gpt-6"])
            self.assertEqual(rec["fuente_modelo"], "proveedor")

    def test_update_without_sentinel_record_does_not_create_one(self):
        from gs_automation.modelo import update_detected_provider
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(update_detected_provider(td, UTC_PERIOD, "MX", {"gpt-6"}, None))
            attempted, _ = load_detected(td, UTC_PERIOD, "MX")
            self.assertFalse(attempted)

    def test_resave_of_sentinel_keeps_provider_keys_and_mixed(self):
        from gs_automation.modelo import update_detected_provider
        with tempfile.TemporaryDirectory() as td:
            save_detected(td, UTC_PERIOD, "DO", "gpt-6-luna")
            self.assertTrue(update_detected_provider(td, UTC_PERIOD, "DO",
                                                     {"gpt-6", "gpt-6.1"}, "gpt-6-luna"))
            rec = load_detected_record(td, UTC_PERIOD, "DO")
            self.assertEqual(rec["fuente_modelo"], "mixto")
            self.assertIsNone(rec["modelo_proveedor"])
            self.assertEqual(rec["modelo_proveedor_valores"], ["gpt-6", "gpt-6.1"])
            save_detected(td, UTC_PERIOD, "DO", "gpt-6-luna")
            self.assertEqual(load_detected_record(td, UTC_PERIOD, "DO")["fuente_modelo"], "mixto")


class TestRunnerReanudacionConservaProveedor(unittest.TestCase):
    """runner.py: una reanudación no sobrescribe modelo_proveedor/fuente_modelo (v3)."""

    EXTRA_CO = {"prompt_id": "CO-002", "country_iso": "CO", "priority": "P1",
                "is_active": "TRUE", "prompt_text": "p CO-002",
                "location_code": "2170", "language_code": "es",
                "device": "desktop", "n_replicates": "3",
                "run_chatgpt": "TRUE", "run_ai_overview": "FALSE",
                "product_category": "POS", "funnel_stage": "BOFU",
                "source_producto_raw": "Alegra"}

    def _runner(self, td, rows, handler):
        from gs_automation.checkpoint import CheckpointStore
        from gs_automation.config import load_config_dict
        from gs_automation.runner import Runner
        from tests.test_sequential_orchestrator import cfg_dict
        c = load_config_dict(cfg_dict(td, rows))
        c.period = UTC_PERIOD
        return Runner(c, client=FakeDfsClient(handler, balance=1000.0),
                      checkpoint=CheckpointStore(td), catalog_rows=rows,
                      lock_path=os.path.join(td, "run.lock"))

    def _assert_proveedor(self, td):
        rec = load_detected_record(td, UTC_PERIOD, "CO")
        self.assertEqual(rec["modelo"], "gpt-6-luna")
        self.assertEqual(rec["modelo_proveedor"], "gpt-6")
        self.assertEqual(rec["fuente_modelo"], "proveedor")

    def test_resume_with_all_chatgpt_done_keeps_provider(self):
        # Corrida 1: todo ChatGPT de CO termina con gpt-6; el AIO de CO falla.
        # Corrida 2 (reanudación): solo queda el AIO de CO.
        fase = {"n": 1}

        def h(engine, unit):
            if is_sentinel_unit(unit):
                return {"ok": True, "text": "Soy GPT-6 Luna", "model": "gpt-6"}
            if engine == "google_aio" and unit.get("country_iso") == "CO" and fase["n"] == 1:
                return {"status": "error", "message": "Internal Error."}
            return {"ok": True, "model": "gpt-6"} if engine == "chatgpt_search" else {"ok": True}

        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            self._runner(td, rows, h).execute()
            self._assert_proveedor(td)
            fase["n"] = 2
            self._runner(td, rows, h).execute()
            self._assert_proveedor(td)

    def test_resume_with_remaining_chatgpt_replica_failing_keeps_provider(self):
        # CO-001 r01 y CO-002 r01/r02 terminan con gpt-6 en la corrida 1; CO-002 r03
        # falla en las dos corridas. En la reanudación el único ChatGPT pendiente
        # de CO falla: con la v2 el conjunto quedaba vacío y fuente_modelo pasaba a
        # «centinela»; con la v3 se lee del checkpoint (TERMINAL_OK).
        def h(engine, unit):
            if is_sentinel_unit(unit):
                return {"ok": True, "text": "Soy GPT-6 Luna", "model": "gpt-6"}
            if (engine == "chatgpt_search" and unit.get("prompt_id") == "CO-002"
                    and int(unit.get("replicate_id") or 0) == 3):
                return {"status": "error", "message": "Internal Error - Timeout."}
            return {"ok": True, "model": "gpt-6"} if engine == "chatgpt_search" else {"ok": True}

        with tempfile.TemporaryDirectory() as td:
            rows = country_rows() + [dict(self.EXTRA_CO)]
            self._runner(td, rows, h).execute()
            self._assert_proveedor(td)
            self._runner(td, rows, h).execute()
            self._assert_proveedor(td)

    def test_no_terminal_chatgpt_does_not_touch_record(self):
        from gs_automation.modelo import update_detected_provider  # noqa: F401
        def h(engine, unit):
            if is_sentinel_unit(unit):
                return {"ok": True, "text": "Soy GPT-6 Luna"}
            if engine == "chatgpt_search" and unit.get("country_iso") == "CO":
                return {"status": "error", "message": "Internal Error."}
            return {"ok": True, "model": "gpt-6"} if engine == "chatgpt_search" else {"ok": True}
        with tempfile.TemporaryDirectory() as td:
            rows = country_rows()
            self._runner(td, rows, h).execute()
            rec = load_detected_record(td, UTC_PERIOD, "CO")
            self.assertEqual(rec["modelo"], "gpt-6-luna")
            self.assertNotIn("fuente_modelo", rec)
