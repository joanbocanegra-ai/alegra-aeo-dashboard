"""Pruebas de configuración fail-closed (offline).

Regla: si falta un límite de presupuesto o el precio por llamada, la carga
DEBE fallar. Nunca se inventan precios ni se asumen defaults silenciosos.
"""
import json
import os
import tempfile
import unittest

from gs_automation.config import (
    REQUIRED_COUNTRIES, BudgetConfig, ConfigError, MonitorConfig,
    load_config, load_config_dict,
)


def valid_dict():
    return {
        "period": None,
        "scope": {"countries": ["CO", "MX", "DO", "CR"], "priority": "P1"},
        "catalog": {"path": "catalog/frozen.csv", "hash": "sha256:abc"},
        "checkpoint": {"dir": "state"},
        "endpoints": {
            "base_url": "https://api.dataforseo.com",
            "chatgpt_search": "/v3/ai_optimization/chat_gpt/llm_scraper/live/advanced",
            "google_aio": "/v3/serp/google/organic/live/advanced",
        },
        "budget": {
            "currency": "USD",
            "price_per_call_usd": {"chatgpt_search": 0.0025, "google_aio": 0.002},
            "reserve_usd": 5.0,
            "max_attempts": 3,
            "retry_cost_modifier": 1.0,
            "min_balance_required_usd": 1.0,
        },
        "notifications": {"enabled": False},
    }


class TestCountryScope(unittest.TestCase):
    def test_exact_four_countries_ok(self):
        cfg = load_config_dict(valid_dict())
        self.assertEqual(set(cfg.countries), set(REQUIRED_COUNTRIES))

    def test_missing_country_is_rejected_no_fallback(self):
        d = valid_dict(); d["scope"]["countries"] = ["CO", "MX", "DO"]
        with self.assertRaises(ConfigError):
            load_config_dict(d)

    def test_extra_country_is_rejected(self):
        d = valid_dict(); d["scope"]["countries"] = ["CO", "MX", "DO", "CR", "PE"]
        with self.assertRaises(ConfigError):
            load_config_dict(d)

    def test_priority_must_be_p1(self):
        d = valid_dict(); d["scope"]["priority"] = "P2"
        with self.assertRaises(ConfigError):
            load_config_dict(d)


class TestBudgetFailClosed(unittest.TestCase):
    def test_missing_budget_section_is_rejected(self):
        d = valid_dict(); del d["budget"]
        with self.assertRaises(ConfigError):
            load_config_dict(d)

    def test_missing_price_for_endpoint_is_rejected(self):
        d = valid_dict(); del d["budget"]["price_per_call_usd"]["google_aio"]
        with self.assertRaises(ConfigError):
            load_config_dict(d)

    def test_negative_or_zero_price_is_rejected(self):
        d = valid_dict(); d["budget"]["price_per_call_usd"]["google_aio"] = 0
        with self.assertRaises(ConfigError):
            load_config_dict(d)

    def test_zero_max_attempts_is_rejected(self):
        d = valid_dict(); d["budget"]["max_attempts"] = 0
        with self.assertRaises(ConfigError):
            load_config_dict(d)

    def test_upper_bound_counts_attempts_and_modifier(self):
        b = BudgetConfig(currency="USD",
                         price_per_call_usd={"chatgpt_search": 0.0025, "google_aio": 0.002},
                         reserve_usd=5.0, max_attempts=3,
                         retry_cost_modifier=2.0, min_balance_required_usd=1.0)
        # 10 chatgpt + 5 aio, 3 intentos, x2 modificador
        ub = b.upper_bound_usd({"chatgpt_search": 10, "google_aio": 5})
        self.assertAlmostEqual(ub, (10 * 0.0025 + 5 * 0.002) * 3 * 2.0, places=9)
        self.assertAlmostEqual(b.required_balance_usd({"chatgpt_search": 10, "google_aio": 5}),
                               ub + 5.0, places=9)


class TestConfigIO(unittest.TestCase):
    def test_load_from_json_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "cfg.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump(valid_dict(), f)
            cfg = load_config(p)
            self.assertIsInstance(cfg, MonitorConfig)
            self.assertEqual(cfg.priority, "P1")

    def test_endpoints_must_define_both_engines(self):
        d = valid_dict(); del d["endpoints"]["google_aio"]
        with self.assertRaises(ConfigError):
            load_config_dict(d)

    def test_prices_verified_false_is_rejected(self):
        d = valid_dict(); d["budget"]["prices_verified"] = False
        with self.assertRaises(ConfigError):
            load_config_dict(d)

    def test_prices_verified_true_is_accepted(self):
        d = valid_dict(); d["budget"]["prices_verified"] = True
        cfg = load_config_dict(d)
        self.assertEqual(cfg.priority, "P1")


if __name__ == "__main__":
    unittest.main()
