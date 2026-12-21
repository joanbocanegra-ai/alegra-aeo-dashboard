"""Pruebas del cargador seguro de credenciales (offline).

Debe parsear SOLO asignaciones exactas y nunca ejecutar el contenido.
"""
import os
import tempfile
import unittest

from gs_automation.creds import (
    REQUIRED_KEYS, CredentialError, load_credentials, parse_env_file, redact,
)

SAMPLE = """\
@echo off
rem comentario con DATAFORSEO_LOGIN=no-debe-leerse
set OPENAI_API_KEY=sk-xxxx
set DATAFORSEO_LOGIN=growth@alegra.com
set DATAFORSEO_PASSWORD=secretpw
set DATABASE_URL=postgresql://user:pw@host:6543/postgres
echo DATAFORSEO_PASSWORD=ignorado-por-echo
"""


class TestParseEnvFile(unittest.TestCase):
    def _write(self, td, text, name="set-credenciales.txt"):
        p = os.path.join(td, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def test_only_exact_assignments_are_read(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._write(td, SAMPLE)
            d = parse_env_file(p)
            self.assertEqual(set(d), set(REQUIRED_KEYS))
            self.assertEqual(d["DATAFORSEO_LOGIN"], "growth@alegra.com")
            self.assertEqual(d["DATABASE_URL"], "postgresql://user:pw@host:6543/postgres")

    def test_echo_line_is_not_treated_as_assignment(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._write(td, SAMPLE)
            d = parse_env_file(p)
            self.assertNotEqual(d.get("DATAFORSEO_PASSWORD"), "ignorado-por-echo")

    def test_missing_required_key_raises(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._write(td, "set DATAFORSEO_LOGIN=a\nset DATAFORSEO_PASSWORD=b\n")
            with self.assertRaises(CredentialError):
                parse_env_file(p, require_all=True)

    def test_quotes_are_stripped(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._write(td, 'set DATAFORSEO_LOGIN="quoted"\n')
            self.assertEqual(parse_env_file(p)["DATAFORSEO_LOGIN"], "quoted")

    def test_values_without_leaking(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._write(td, SAMPLE)
            d = parse_env_file(p)
            self.assertNotIn("secretpw", redact(d["DATAFORSEO_PASSWORD"]))


class TestLoadCredentialsPrecedence(unittest.TestCase):
    def test_private_config_wins_over_env_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "priv.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write('{"DATAFORSEO_LOGIN":"priv@x.com","DATAFORSEO_PASSWORD":"p","DATABASE_URL":"d"}')
            envf = os.path.join(td, "set-credenciales.txt")
            with open(envf, "w", encoding="utf-8") as f:
                f.write("set DATAFORSEO_LOGIN=env@x.com\n")
            creds = load_credentials(env_file=envf, private_config=p)
            self.assertEqual(creds["DATAFORSEO_LOGIN"], "priv@x.com")

    def test_missing_everything_raises(self):
        with self.assertRaises(CredentialError):
            load_credentials(env_file=None, private_config=None, environ={})


if __name__ == "__main__":
    unittest.main()
