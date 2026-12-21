"""CLI del orquestador secuencial: check-only por defecto, sin red ni escrituras.

Regla: sin flags NO hay red ni escrituras. `--prepare` sólo hace el GET gratuito.
`--run` es la ruta PAGADA y exige autorización explícita (aquí NO se invoca).
"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from gs_automation import sequential_cli as cli
from gs_automation.catalog import catalog_hash, freeze_catalog
from tests.test_config import valid_dict
from tests.test_sequential_orchestrator import country_rows


def write_cfg(td, rows):
    cat = os.path.join(td, "frozen.csv")
    h = freeze_catalog(rows, cat)
    d = valid_dict()
    d["catalog"] = {"path": cat, "hash": h}
    d["checkpoint"] = {"dir": os.path.join(td, "state")}
    d["scope"]["order"] = ["MX", "CO", "DO", "CR"]
    d["period"] = "2026-10"
    d["budget"]["price_per_call_usd"] = {"chatgpt_search": 0.004, "google_aio": 0.004}
    d["budget"]["monthly_spend_cap_usd"] = 20.0
    p = os.path.join(td, "cfg.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(d, f)
    return p


class TestParserDefaults(unittest.TestCase):
    def test_default_mode_is_check_only(self):
        ns = cli.build_parser().parse_args([])
        self.assertEqual(cli.resolve_mode(ns), "check_only")
        self.assertFalse(ns.prepare)
        self.assertFalse(ns.run)

    def test_run_flag_exists_but_is_explicit(self):
        ns = cli.build_parser().parse_args(["--run"])
        self.assertEqual(cli.resolve_mode(ns), "run")

    def test_prepare_flag_is_explicit(self):
        ns = cli.build_parser().parse_args(["--prepare"])
        self.assertEqual(cli.resolve_mode(ns), "prepare")


class TestCliRun(unittest.TestCase):
    def test_check_only_writes_nothing_and_makes_no_calls(self):
        with tempfile.TemporaryDirectory() as td:
            cfgp = write_cfg(td, country_rows())
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["--config", cfgp])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["mode"], "check-only")
            self.assertEqual(out["order"], ["MX", "CO", "DO", "CR"])
            # sin artefactos de gasto/publicación
            self.assertFalse(os.path.exists(os.path.join(td, "state", "batches.json")))
            self.assertFalse(os.path.exists(
                os.path.join(td, "state", "ledger-2026-10.jsonl")))
            self.assertFalse(os.path.exists(
                os.path.join(td, "state", "published-2026-10-MX.json")))


if __name__ == "__main__":
    unittest.main()
