"""Pruebas del checkpoint durable (offline).

Requisitos: escritura atómica por resultado, no sobrescribir éxitos previos,
reanudación idempotente y bloqueo de publicación del periodo.
"""
import json
import os
import tempfile
import unittest

from gs_automation.checkpoint import CheckpointStore


class TestCheckpointStore(unittest.TestCase):
    def _store(self, td):
        return CheckpointStore(td)

    def test_record_then_read_back(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._store(td)
            s.record("2026-10", "k1", "success", {"text": "hola"})
            rec = s.get_state("2026-10", "k1")
            self.assertEqual(rec["status"], "success")
            self.assertEqual(rec["payload"]["text"], "hola")

    def test_each_record_is_durable_and_valid_jsonl(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._store(td)
            s.record("2026-10", "k1", "success", {})
            s.record("2026-10", "k2", "error", {"message": "x"})
            path = os.path.join(td, "checkpoint-2026-10.jsonl")
            with open(path, encoding="utf-8") as f:
                lines = [json.loads(l) for l in f if l.strip()]
            self.assertEqual(len(lines), 2)

    def test_success_is_never_overwritten_by_error(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._store(td)
            s.record("2026-10", "k1", "success", {"text": "bueno"})
            s.record("2026-10", "k1", "error", {"message": "reintento falló"})
            rec = s.get_state("2026-10", "k1")
            self.assertEqual(rec["status"], "success")
            self.assertEqual(rec["payload"]["text"], "bueno")

    def test_error_can_be_upgraded_to_success(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._store(td)
            s.record("2026-10", "k1", "error", {})
            s.record("2026-10", "k1", "success", {"text": "ya"})
            self.assertEqual(s.get_state("2026-10", "k1")["status"], "success")

    def test_terminal_and_success_sets(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._store(td)
            s.record("2026-10", "a", "success", {})
            s.record("2026-10", "b", "no_aio", {})
            s.record("2026-10", "c", "error", {})
            self.assertEqual(s.successes("2026-10"), {"a"})
            self.assertEqual(s.terminal("2026-10"), {"a", "b"})

    def test_publish_flag_gate(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._store(td)
            self.assertFalse(s.is_published("2026-10"))
            s.mark_published("2026-10", batch_id="20261015T150000Z",
                             verification={"metricas": 10})
            self.assertTrue(s.is_published("2026-10"))
            self.assertEqual(s.get_publication("2026-10")["batch_id"],
                             "20261015T150000Z")

    def test_reopen_preserves_state(self):
        with tempfile.TemporaryDirectory() as td:
            CheckpointStore(td).record("2026-10", "k1", "success", {"t": 1})
            s2 = CheckpointStore(td)
            self.assertEqual(s2.get_state("2026-10", "k1")["status"], "success")

    def test_counts_for_period(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._store(td)
            s.record("2026-10", "a", "success", {})
            s.record("2026-10", "b", "success", {})
            s.record("2026-10", "c", "error", {})
            self.assertEqual(s.counts("2026-10"), {"success": 2, "error": 1})


if __name__ == "__main__":
    unittest.main()
