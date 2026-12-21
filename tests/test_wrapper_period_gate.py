"""Fallo temprano en corridas nuevas si el periodo medido no es legible."""
import json
import os
import tempfile
import unittest

from gs_automation.aio_citations import (
    EXCLUDED_GOOGLE, extract_aio_citations, google_wrapper_rule_applies,
    measured_period_month, require_measured_period_month,
)
from gs_automation.checkpoint import CheckpointStore
from gs_automation.config import load_config_dict
from gs_automation.periods import is_monthly, is_valid_period, is_weekly, month_of
from gs_automation.runner import Runner
from gs_automation.sequential_cli import build_parser as build_sequential_parser
from tests.fakes import FakeDfsClient
from tests.test_sequential_orchestrator import country_rows, cfg_dict, make

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MSG = "la corrida no puede aplicar la regla de envolturas de Google; no se continúa."
BAD_PERIODS = (None, "", "202612", "dic-2026", "20261119T155506Z")
GOOD_PERIODS = ("2026-11", "2026-12")


def _force_period(obj, value):
    """Fija el periodo de la corrida sin el default YYYY-MM de _period()."""
    obj.config.period = value
    obj._period = lambda: value


def _make_runner(td, period="2026-11"):
    rows = country_rows()
    c = load_config_dict(cfg_dict(td, rows))
    c.period = period
    cli = FakeDfsClient(lambda e, u: {"ok": True}, balance=1000.0)
    runner = Runner(
        c, client=cli, checkpoint=CheckpointStore(td), catalog_rows=rows,
        lock_path=os.path.join(td, "run.lock"))
    return runner, cli


class TestRequireMeasuredPeriodMonth(unittest.TestCase):
    def test_rejects_unreadable(self):
        for value in BAD_PERIODS:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as cm:
                    require_measured_period_month(value)
                self.assertIn(repr(value), str(cm.exception))
                self.assertIn("periodo medido ilegible", str(cm.exception))
                self.assertIn(MSG, str(cm.exception))

    def test_accepts_month_and_weekly(self):
        self.assertEqual(require_measured_period_month("2026-11"), "2026-11")
        self.assertEqual(require_measured_period_month("2026-12"), "2026-12")
        self.assertEqual(require_measured_period_month("2026-12-01"), "2026-12")
        self.assertEqual(require_measured_period_month("2026-W48"), "2026-11")
        self.assertEqual(require_measured_period_month("2026-W49"), "2026-11")
        self.assertEqual(require_measured_period_month("2026-W50"), "2026-12")



    def test_w49_is_november_w50_applies_wrapper_rule(self):
        """W49 (30/11–6/12) es noviembre: la regla no aplica. W50 (lunes 7/12) sí."""
        refs = {'references': [
            {'url': 'https://www.google.com/searchviewer/10?svid=x', 'title': 'GOM'},
        ]}
        month_w49 = require_measured_period_month("2026-W49")
        self.assertEqual(month_w49, "2026-11")
        self.assertFalse(google_wrapper_rule_applies(month_w49))
        c = extract_aio_citations(refs, period=month_w49)
        self.assertEqual(c[0]["domain"], "google.com")

        month_w50 = require_measured_period_month("2026-W50")
        self.assertEqual(month_w50, "2026-12")
        self.assertTrue(google_wrapper_rule_applies(month_w50))
        c = extract_aio_citations(refs, period=month_w50)
        self.assertEqual(c[0]["domain"], EXCLUDED_GOOGLE)


class TestRunnerPeriodGate(unittest.TestCase):
    def test_execute_rejects_unreadable_period_before_any_engine(self):
        for value in BAD_PERIODS:
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as td:
                    runner, cli = _make_runner(td)
                    _force_period(runner, value)
                    with self.assertRaises(ValueError) as cm:
                        runner.execute()
                    self.assertIn("periodo medido ilegible", str(cm.exception))
                    self.assertIn(MSG, str(cm.exception))
                    self.assertEqual(cli.calls, [])
                    self.assertEqual(cli.user_data_calls, 0)

    def test_execute_starts_with_readable_month(self):
        for value in GOOD_PERIODS:
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as td:
                    runner, cli = _make_runner(td, period=value)
                    out = runner.execute()
                    self.assertEqual(out["period"], value)
                    self.assertGreater(len(cli.calls), 0)
                    self.assertGreater(cli.user_data_calls, 0)


class TestSequentialPeriodGate(unittest.TestCase):
    def test_run_rejects_unreadable_period_before_any_engine(self):
        for value in BAD_PERIODS:
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as td:
                    orq, cli, *_ = make(td, country_rows(), period="2026-11")
                    _force_period(orq, value)
                    with self.assertRaises(ValueError) as cm:
                        orq.run()
                    self.assertIn("periodo medido ilegible", str(cm.exception))
                    self.assertIn(MSG, str(cm.exception))
                    self.assertEqual(cli.calls, [])
                    self.assertEqual(cli.user_data_calls, 0)

    def test_run_starts_with_readable_month(self):
        for value in GOOD_PERIODS:
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as td:
                    orq, cli, *_ = make(td, country_rows(), period=value)
                    out = orq.run()
                    self.assertEqual(out.get("period"), value)
                    self.assertGreater(len(cli.calls), 0)
                    self.assertGreater(cli.user_data_calls, 0)


class TestPipelinePeriodFormat(unittest.TestCase):
    """Fija el formato real de `period` en el pipeline.

    No es solo YYYY-MM: las corridas semanales usan YYYY-Www (ISO).
    YYYY-MM-DD lo acepta measured_period_month, pero el pipeline no lo usa
    (periods.py lo rechaza a propósito: 2026-11 sería subcadena de 2026-11-23).
    """

    # Si este valor cambiara, la prueba debe fallar y mostrar el formato nuevo.
    PIPELINE_PERIOD_FORMATS = ("YYYY-MM", "YYYY-Www")

    def test_pipeline_period_format(self):
        monthly_cfg = os.path.join(ROOT, "config", "golden_stack.co_202611_box.json")
        with open(monthly_cfg, encoding="utf-8") as f:
            monthly = json.load(f)
        self.assertEqual(monthly["period"], "2026-11")
        self.assertTrue(is_monthly(monthly["period"]))
        self.assertNotRegex(monthly["period"], r"^\d{4}-\d{2}-\d{2}$")

        weekly_cfg = os.path.join(ROOT, "config", "golden_stack.co_weekly.json")
        with open(weekly_cfg, encoding="utf-8") as f:
            weekly = json.load(f)
        self.assertEqual(weekly["period"], "current-week")
        help_text = build_sequential_parser().format_help()
        self.assertIn("YYYY-Www", help_text)
        sh = open(os.path.join(ROOT, "tools", "weekly_co.sh"), encoding="utf-8").read()
        self.assertIn('--period "${1:-current-week}"', sh)

        self.assertFalse(is_valid_period("2026-11-23"),
                         "el pipeline rechaza YYYY-MM-DD como period")
        self.assertEqual(measured_period_month("2026-11-23"), "2026-11")
        self.assertTrue(is_weekly("2026-W48"))
        self.assertEqual(month_of("2026-W48"), "2026-11")
        self.assertEqual(month_of("2026-W50"), "2026-12")
        self.assertEqual(require_measured_period_month("2026-W48"), "2026-11")
        self.assertEqual(require_measured_period_month("2026-W50"), "2026-12")

        self.assertEqual(
            self.PIPELINE_PERIOD_FORMATS, ("YYYY-MM", "YYYY-Www"),
            "formato real del period del pipeline: %s "
            "(YYYY-MM-DD no se usa en corridas)" % (self.PIPELINE_PERIOD_FORMATS,))
        self.assertNotIn("YYYY-MM-DD", self.PIPELINE_PERIOD_FORMATS)
