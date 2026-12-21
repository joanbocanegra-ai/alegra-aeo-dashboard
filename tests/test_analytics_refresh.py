"""Refresco de analytics.mv_prompt_domain_consistency (offline, mocks)."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

# Permite `python tests/test_analytics_refresh.py` además de pytest / -m unittest.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gs_automation import publish as P


def _read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


class RpcDB:
    def __init__(self, result=None, exc=None, metricas=None, dry_run=False):
        self.result, self.exc, self.metricas, self.dry_run = result, exc, metricas, dry_run
        self.calls = []

    def rpc(self, name, args=None):
        self.calls.append(name)
        if self.exc:
            raise self.exc
        return self.result

    def metricas_batches(self):
        return self.metricas


class FakeCP:
    def __init__(self, d):
        self.dir = d


class TestRefreshAnalytics(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.pending = os.path.join(self.td, P.ANALYTICS_PENDING_FILE)
        self.resolved = os.path.join(self.td, P.ANALYTICS_RESOLVED_FILE)

    def test_success_no_marker(self):
        db = RpcDB({"mv_batches": 34, "metricas_batches": 34})
        r = P.refresh_analytics(db, self.td, "B1")
        self.assertEqual(r["status"], "ok")
        self.assertEqual(db.calls, [P.ANALYTICS_REFRESH_RPC])
        self.assertFalse(os.path.exists(self.pending))

    def test_success_uses_read_when_function_omits_metricas(self):
        db = RpcDB({"batches": 34}, metricas=34)          # firma de la propuesta
        self.assertEqual(P.refresh_analytics(db, self.td, "B1")["status"], "ok")
        db = RpcDB([{"mv_batches": ["a", "b"], "metricas_batches": ["b", "a"]}])
        self.assertEqual(P.refresh_analytics(db, self.td, "B1")["status"], "ok")

    def test_mismatch_writes_pending_and_never_raises(self):
        db = RpcDB({"mv_batches": 22, "metricas_batches": 34})
        r = P.refresh_analytics(db, self.td, "B1")
        self.assertEqual(r["status"], "pending")
        m = _read_json(self.pending)
        for k in ("timestamp", "batch_id", "error", "mv_batches", "metricas_batches"):
            self.assertIn(k, m)
        self.assertEqual((m["batch_id"], m["mv_batches"], m["metricas_batches"], m["attempts"]), ("B1", 22, 34, 1))
        P.refresh_analytics(db, self.td, "B2")
        m2 = _read_json(self.pending)
        self.assertEqual((m2["attempts"], m2["first_pending_at"]), (2, m["first_pending_at"]))

    def test_exception_writes_pending_sanitized(self):
        db = RpcDB(exc=RuntimeError("HTTP 500 boom"))
        r = P.refresh_analytics(db, self.td, "B1")
        self.assertEqual(r["status"], "pending")
        self.assertIn("boom", _read_json(self.pending)["error"])

    def test_unverifiable_response_is_pending(self):
        r = P.refresh_analytics(RpcDB({"refreshed_at": "x"}), self.td, "B1")
        self.assertEqual(r["status"], "pending")

    def test_dry_run_skips_without_calling(self):
        for db, kw in ((RpcDB({"mv_batches": 1, "metricas_batches": 1}, dry_run=True), {}),
                       (RpcDB({"mv_batches": 1, "metricas_batches": 1}), {"dry_run": True})):
            r = P.refresh_analytics(db, self.td, "B1", **kw)
            self.assertEqual(r, {"status": "skipped", "reason": "dry_run"})
            self.assertEqual(db.calls, [])
        self.assertFalse(os.path.exists(self.pending))

    def test_client_without_rpc_is_skipped(self):
        self.assertEqual(P.refresh_analytics(object(), self.td, "B1")["status"], "skipped")

    def test_pending_resolved_on_success(self):
        P.refresh_analytics(RpcDB(exc=RuntimeError("x")), self.td, "B1")
        r = P.refresh_analytics(RpcDB({"mv_batches": 34, "metricas_batches": 34}), self.td, "B2")
        self.assertTrue(r.get("resolved_pending"))
        self.assertFalse(os.path.exists(self.pending))
        res = _read_json(self.resolved)
        self.assertEqual((res["status"], res["resolved_by_batch"]), ("resolved", "B2"))

    def test_marker_write_failure_still_no_raise(self):
        with mock.patch.object(P, "_write_json_atomic", side_effect=OSError("disk")):
            r = P.refresh_analytics(RpcDB(exc=RuntimeError("x")), self.td, "B1")
        self.assertEqual((r["status"], r["marker"]), ("pending", None))

    def test_finish_publication_single_call_and_alert_warning(self):
        sent = []

        class N:
            def send(self, batch_id, summary):
                sent.append(summary)
        db = RpcDB({"mv_batches": 22, "metricas_batches": 34})
        alert, refresh = P._finish_publication(db, FakeCP(self.td), "B1", {"event": "publicado"}, N(), None)
        self.assertTrue(alert["sent"])
        self.assertEqual(db.calls, [P.ANALYTICS_REFRESH_RPC])
        self.assertEqual(sent[0]["analytics_refresh"]["status"], "pending")
        self.assertIn("analytics_warning", sent[0])

    def test_notifier_message_mentions_pending(self):
        from gs_automation.notify import GoogleChatNotifier as WebhookNotifier
        n = WebhookNotifier.__new__(WebhookNotifier)
        msg = n._publication_message("20261118T224547Z", {"event": "publicado", "country": "DO",
                                     "analytics_refresh": {"status": "pending"}})
        self.assertIn("vista de análisis", msg)
        ok = n._publication_message("20261118T224547Z", {"event": "publicado", "country": "DO",
                                    "analytics_refresh": {"status": "ok"}})
        self.assertNotIn("vista de análisis", ok)


class TestClientsRpc(unittest.TestCase):
    def test_rest_rpc_dry_run_does_not_call(self):
        from gs_automation.db_rest import RestDbClient
        t = mock.Mock()
        c = RestDbClient("https://x.supabase.co", "k", transport=t, dry_run=True)
        self.assertIsNone(c.rpc(P.ANALYTICS_REFRESH_RPC))
        t.request.assert_not_called()

    def test_rest_rpc_posts_once_without_retries(self):
        from gs_automation.db_rest import RestDbClient
        t = mock.Mock(); t.max_attempts, t.timeout = 5, (10, 60)
        seen = {}

        def req(method, path, **kw):
            seen.update(method=method, path=path, attempts=t.max_attempts, body=kw.get("body"))
            r = mock.Mock(); r.text = '{"mv_batches":34,"metricas_batches":34}'
            r.json.return_value = {"mv_batches": 34, "metricas_batches": 34}
            return r
        t.request.side_effect = req
        c = RestDbClient("https://x.supabase.co", "k", transport=t)
        self.assertEqual(c.rpc(P.ANALYTICS_REFRESH_RPC)["mv_batches"], 34)
        self.assertEqual((seen["method"], seen["path"], seen["attempts"], seen["body"]),
                         ("POST", "rpc/" + P.ANALYTICS_REFRESH_RPC, 1, {}))
        self.assertEqual((t.max_attempts, t.timeout), (5, (10, 60)))     # restaurado

    def test_rpc_rejects_bad_names(self):
        from gs_automation.db_rest import RestDbClient
        c = RestDbClient("https://x.supabase.co", "k", transport=mock.Mock())
        with self.assertRaises(ValueError):
            c.rpc("x; drop table metricas")



class TestPublishCountryIntegration(unittest.TestCase):
    """publish_country (vía orquestador secuencial) llama la RPC UNA vez por publicación."""

    def _db(self, **kw):
        from tests.fakes import FakeDB

        class DB(FakeDB):
            def __init__(self, result=None, exc=None):
                super().__init__()
                self.result, self.exc, self.rpc_calls = result, exc, []

            def rpc(self, name, args=None):
                self.rpc_calls.append(name)
                if self.exc:
                    raise self.exc
                return self.result
        return DB(**kw)

    def test_one_rpc_per_published_country_and_ok(self):
        from tests.test_sequential_orchestrator import make, country_rows, COT
        with tempfile.TemporaryDirectory() as td:
            db = self._db(result={"mv_batches": 4, "metricas_batches": 4})
            orq, cli, chk, ledger, alloc = make(td, country_rows(), db=db)
            res = orq.run()
            self.assertFalse(res["halted"])
            self.assertEqual(len(db.rpc_calls), len(COT))
            self.assertEqual(len(db.upsert_calls), len(COT))
            self.assertFalse(os.path.exists(os.path.join(td, P.ANALYTICS_PENDING_FILE)))

    def test_rpc_failure_keeps_publication_and_writes_marker(self):
        from tests.test_sequential_orchestrator import make, country_rows, COT
        from tests.fakes import FakeNotifier
        with tempfile.TemporaryDirectory() as td:
            db = self._db(exc=RuntimeError("HTTP 404 function not found"))
            n = FakeNotifier()
            orq, cli, chk, ledger, alloc = make(td, country_rows(), db=db, notifier=n)
            res = orq.run()
            self.assertFalse(res["halted"])
            self.assertEqual(chk.published_countries("2026-10"), sorted(COT))   # no se revierte
            m = _read_json(os.path.join(td, P.ANALYTICS_PENDING_FILE))
            self.assertEqual(m["attempts"], len(COT))
            pubs = [s for _b, s in n.sent if s.get("event") == "publicado"]
            self.assertEqual(len(pubs), len(COT))
            for s in pubs:
                self.assertEqual(s["analytics_refresh"]["status"], "pending")
                self.assertIn("analytics_warning", s)


# ── Revisión (20/11): PostgresDbClient.rpc, update_db, repair_* ─────────────

def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self.description = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, stmt, params=None):
        self.conn.executed.append((repr(stmt) if not isinstance(stmt, str) else stmt, params))
        if self.conn.fail_on and self.conn.fail_on in repr(stmt):
            raise RuntimeError("canceling statement due to statement timeout")
        self.description = self.conn.description

    def fetchall(self):
        return list(self.conn.rows)


class _Conn:
    def __init__(self, rows, description, fail_on=None):
        self.rows, self.description, self.fail_on = rows, description, fail_on
        self.executed, self.autocommit = [], None
        self.commits = self.rollbacks = self.closes = 0

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closes += 1


class TestPostgresRpc(unittest.TestCase):
    def _client(self, conn=None, connect_exc=None):
        from gs_automation.db import PostgresDbClient
        c = PostgresDbClient("postgresql://u@h/db")
        fake = mock.Mock()
        fake.connect.side_effect = connect_exc
        fake.connect.return_value = conn
        c._psycopg2 = lambda: fake
        return c, fake

    def test_success_sql_transaction_commit_and_close(self):
        conn = _Conn([({"mv_batches": 34, "metricas_batches": 34},)], [("gs_refresh_prompt_domain_consistency",)])
        c, fake = self._client(conn)
        self.assertEqual(c.rpc(P.ANALYTICS_REFRESH_RPC), {"mv_batches": 34, "metricas_batches": 34})
        kwargs = fake.connect.call_args.kwargs
        self.assertEqual(kwargs.get("sslmode"), "require")
        self.assertNotIn("options", kwargs)                       # sin -c de sesión (pooler)
        self.assertIs(conn.autocommit, False)                      # transacción explícita
        self.assertEqual(conn.executed[0], ("SET LOCAL statement_timeout = %s", ("120s",)))
        self.assertEqual(conn.executed[1], ("SET LOCAL lock_timeout = %s", ("30s",)))
        stmt = conn.executed[2][0]
        self.assertIn("SELECT * FROM ", stmt)
        self.assertIn("Identifier('public', 'gs_refresh_prompt_domain_consistency')", stmt)
        self.assertEqual((conn.commits, conn.rollbacks, conn.closes), (1, 0, 1))

    def test_error_rolls_back_closes_and_raises(self):
        conn = _Conn([], [("x",)], fail_on="gs_refresh")
        c, _ = self._client(conn)
        with self.assertRaises(RuntimeError):
            c.rpc(P.ANALYTICS_REFRESH_RPC)
        self.assertEqual((conn.commits, conn.rollbacks, conn.closes), (0, 1, 1))

    def test_connect_error_raises_without_leak(self):
        c, _ = self._client(connect_exc=OSError("no route"))
        with self.assertRaises(OSError):
            c.rpc(P.ANALYTICS_REFRESH_RPC)

    def test_record_return_and_named_args(self):
        conn = _Conn([(22, 34)], [("mv_batches",), ("metricas_batches",)])
        c, _ = self._client(conn)
        self.assertEqual(c.rpc("fn_x", {"p_batch": "B1"}), {"mv_batches": 22, "metricas_batches": 34})
        self.assertIn("Identifier('p_batch')", conn.executed[2][0])
        self.assertEqual(conn.executed[2][1], ["B1"])

    def test_invalid_names_rejected_before_connecting(self):
        c, fake = self._client(_Conn([], []))
        for bad in ("x; drop table metricas", "Public.fn", ""):
            with self.assertRaises(ValueError):
                c.rpc(bad)
        with self.assertRaises(ValueError):
            c.rpc("fn", {"a b": 1})
        fake.connect.assert_not_called()

    def test_end_to_end_with_refresh_analytics(self):
        conn = _Conn([({"mv_batches": 22, "metricas_batches": 34},)], [("f",)])
        c, _ = self._client(conn)
        with tempfile.TemporaryDirectory() as td:
            r = P.refresh_analytics(c, td, "B1")               # PostgresDbClient no tiene dry_run
            self.assertEqual(r["status"], "pending")
            self.assertTrue(os.path.exists(os.path.join(td, P.ANALYTICS_PENDING_FILE)))


class TestUpdateDbSingleRefresh(unittest.TestCase):
    """Una sola llamada de refresco por carga, en cada camino (REST y Postgres)."""

    def _run_main(self, env):
        import pandas as pd
        import update_db
        df = pd.DataFrame([{"batch_id": "B1", "prompt_id": "P1", "model_source": "google_aio"}])
        res = {"metrica": {"batch_id": "B1", "mention_rate": 0, "citation_rate": 0,
                           "consistency_score": 0, "top_brand": ""},
               "marcas": [], "dominios": [], "respuestas": []}
        rest_cls = mock.MagicMock()
        rest_cls.return_value._split.return_value = {t: [] for t in ("metricas", "marcas", "dominios", "respuestas")}
        rest_cls.return_value.upsert_rows.return_value = 0
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(update_db, "load_csv", return_value=df), \
             mock.patch.object(update_db, "process_group", return_value=res), \
             mock.patch.object(update_db, "_refresh_analytics_after_write") as refresh, \
             mock.patch.object(update_db, "insert_to_supabase") as ins_pg, \
             mock.patch.object(update_db, "psycopg2") as pg, \
             mock.patch("gs_automation.db_rest.RestDbClient", rest_cls), \
             mock.patch("gs_automation.db.PostgresDbClient") as pg_cls, \
             mock.patch("builtins.print"):
            update_db.main(["x.tsv"], dry_run=False)
        return refresh, ins_pg, pg, rest_cls, pg_cls

    def test_rest_path_one_call(self):
        refresh, ins_pg, pg, rest_cls, _ = self._run_main({"GS_DB_BACKEND": "rest", "SUPABASE_SERVICE_KEY": "dummy"})
        self.assertEqual(refresh.call_count, 1)
        self.assertIs(refresh.call_args.args[0], rest_cls.return_value)
        ins_pg.assert_not_called(); pg.connect.assert_not_called()

    def test_postgres_path_one_call(self):
        refresh, ins_pg, pg, rest_cls, pg_cls = self._run_main(
            {"GS_DB_BACKEND": "postgres", "DATABASE_URL": "postgresql://u@h/db"})
        self.assertEqual(refresh.call_count, 1)
        self.assertIs(refresh.call_args.args[0], pg_cls.return_value)
        ins_pg.assert_called_once(); rest_cls.assert_not_called()

    def test_helper_skips_in_dry_run(self):
        import update_db
        db = mock.Mock()
        with mock.patch("builtins.print"):
            r = update_db._refresh_analytics_after_write(db, [{"metrica": {"batch_id": "B1"}}], True)
        self.assertEqual(r["status"], "skipped")
        db.rpc.assert_not_called()


class TestRepairScriptsNames(unittest.TestCase):
    """Sin NameError: todo nombre libre de cada función existe en el módulo o en builtins."""

    def _free_unresolved(self, path):
        import builtins, symtable
        src = _read(path)
        top = symtable.symtable(src, path, "exec")
        module_names = {s.get_name() for s in top.get_symbols()} | {"__file__", "__name__", "__doc__", "__spec__", "__package__"}
        bad = []

        def walk(t):
            for s in t.get_symbols():
                if s.is_global() and not s.is_declared_global() and s.is_referenced():
                    n = s.get_name()
                    if n not in module_names and not hasattr(builtins, n):
                        bad.append((t.get_name(), n))
            for ch in t.get_children():
                walk(ch)
        walk(top)
        return bad

    def test_patched_modules_have_no_unresolved_names(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in ("gs_automation/repair_aio_sources.py", "gs_automation/repair_brand_metrics.py",
                    "gs_automation/repair_goto_sources.py", "gs_automation/publish.py",
                    "gs_automation/db.py", "gs_automation/db_rest.py"):
            self.assertEqual(self._free_unresolved(os.path.join(root, rel)), [], rel)

    def test_postgres_client_is_local_in_repair_aio_run(self):
        import symtable
        from gs_automation import repair_aio_sources as m
        t = symtable.symtable(_read(m.__file__), m.__file__, "exec")
        run = next(ch for ch in t.get_children() if ch.get_name() == "run")
        s = run.lookup("PostgresDbClient")
        self.assertTrue(s.is_imported() and s.is_local())

    def test_goto_cp_dir_bound_before_use_and_ctx_absolute(self):
        import ast
        from gs_automation import repair_goto_sources as m
        tree = ast.parse(_read(m.__file__))
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_run")
        assigns = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == "cp_dir" for t in n.targets)]
        uses = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == "cp_dir"
                and isinstance(n.ctx, ast.Load)]
        self.assertEqual(len(assigns), 1)
        self.assertTrue(uses and min(uses) > assigns[0])
        # El assign está al nivel del cuerpo de _run (no dentro de un if/with): existe en todo camino.
        self.assertIn(assigns[0], [n.lineno for n in fn.body])

    def test_goto_wrapper_refreshes_once_when_run_fails_after_write(self):
        from gs_automation import repair_goto_sources as m

        def boom(apply, report_path, only, ctx):
            ctx["db"] = "DB"; ctx["written"].append("B1")
            raise m.RepairError("post-write content differs")
        with mock.patch.object(m, "_run", side_effect=boom), \
             mock.patch("gs_automation.publish.refresh_analytics") as ra:
            with self.assertRaises(m.RepairError):
                m.run(apply=True)
        ra.assert_called_once()
        self.assertEqual(ra.call_args.args[0], "DB")
        self.assertTrue(os.path.isabs(ra.call_args.args[1]))

    def test_goto_wrapper_no_refresh_without_writes(self):
        from gs_automation import repair_goto_sources as m
        with mock.patch.object(m, "_run", side_effect=m.RepairError("x")), \
             mock.patch("gs_automation.publish.refresh_analytics") as ra:
            with self.assertRaises(m.RepairError):
                m.run(apply=False)
        ra.assert_not_called()


class TestRepairAioApplySmoke(unittest.TestCase):
    """Camino --apply completo de repair_aio_sources con mocks: sin NameError y una RPC."""

    def test_apply_path_reaches_refresh(self):
        import copy as _copy
        from pathlib import Path
        from gs_automation import repair_aio_sources as m
        B, PER = m.BATCH, m.PERIOD
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); cpd = root / "cp"; cpd.mkdir(); (root / "config").mkdir()
            (root / "config" / "golden_stack.mx_20261015.json").write_text(
                json.dumps({"checkpoint": {"dir": str(cpd)}}), encoding="utf-8")
            (cpd / "ledger.json").write_text("{}", encoding="utf-8")
            pub_path = cpd / "pub.json"
            pub_path.write_text(json.dumps({"batch_id": B, "published_at": "t", "verification": {}}), encoding="utf-8")
            state = {f"MX|p{i}|1|google_aio|r": {"country": "MX", "status": "success",
                                                  "payload": {"text": f"t{i}", "citations": []}}
                     for i in range(233)}

            class CP:
                dir = str(cpd)
                def __init__(self, *_): pass
                def _jsonl(self, _p): return str(cpd / "c.jsonl")
                def _index(self, _p): return str(cpd / "c.index.json")
                def _pub_country_path(self, *_): return str(pub_path)
                def load(self, _p):
                    ix = cpd / "c.index.json"
                    return json.loads(ix.read_text()) if ix.exists() else _copy.deepcopy(state)
                _rebuild = load
                def get_country_publication(self, *_): return json.loads(pub_path.read_text())

            def cits(payload, period=None):
                i = int(payload["markdown"][1:])
                return [] if i == 232 else [{"url": "u"}] * (4 if i == 231 else 8)   # 231*8+4 = 1852

            rows = [{"prompt_id": f"p{i}", "raw_citations_json": "[]"} for i in range(584)]
            expected = {"metricas": 201, "marcas": 917, "dominios": 2173, "respuestas": 584}
            mat = {k: [0] * v for k, v in expected.items()}
            db_cls = mock.MagicMock()
            inst = db_cls.return_value
            inst.dry_run = False
            inst.verify_batch_content.return_value = {"keys_match": True, "content_match": True}
            inst.count_batch.return_value = expected
            inst.rpc.return_value = {"mv_batches": 34, "metricas_batches": 34}
            conn = mock.MagicMock()
            conn.cursor.return_value.__enter__.return_value.fetchone.return_value = ("on",)
            conn.cursor.return_value.__enter__.return_value.description = []
            conn.cursor.return_value.__enter__.return_value.fetchall.return_value = []
            lock = mock.MagicMock()
            try:
                with mock.patch.object(m, "ROOT", root), \
                     mock.patch.object(m, "materialize", return_value=mat), \
                     mock.patch.object(m, "build_plan", return_value={"updates": {"metricas": [], "marcas": [], "respuestas": []},
                                                                       "insert_domains": [{"batch_id": B, "domain": "d"}]}), \
                     mock.patch.object(m, "outside_fingerprints", return_value={}), \
                     mock.patch("gs_automation.checkpoint.CheckpointStore", CP), \
                     mock.patch("gs_automation.lock.SingleInstanceLock", return_value=lock), \
                     mock.patch("gs_automation.batchid.BatchIdAllocator") as alloc, \
                     mock.patch("gs_automation.catalog.load_frozen", return_value=([], None)), \
                     mock.patch("gs_automation.catalog.build_manifest", return_value=None), \
                     mock.patch("gs_automation.aio_citations.extract_aio_citations", side_effect=cits), \
                     mock.patch("gs_automation.publish.rows_for_country", return_value=(rows, list(range(19)))), \
                     mock.patch("gs_automation.publish._validate_citation_quality"), \
                     mock.patch("gs_automation.db.PostgresDbClient", db_cls), \
                     mock.patch("gs_automation.creds.load_credentials", return_value={"DATABASE_URL": "postgresql://u@h/db"}), \
                     mock.patch("psycopg2.connect", return_value=conn), \
                     mock.patch("psycopg2.sql"), \
                     mock.patch("psycopg2.extras.execute_batch"), \
                     mock.patch("psycopg2.extras.execute_values"):
                    alloc.return_value.owner_of.return_value = (PER, "MX")
                    summary = m.run(apply=True)
            finally:
                os.chdir(cwd)
            self.assertEqual(summary["status"], "repaired_verified")
            self.assertEqual(summary["analytics_refresh"]["status"], "ok")
            inst.rpc.assert_called_once_with(P.ANALYTICS_REFRESH_RPC)
            self.assertFalse((cpd / P.ANALYTICS_PENDING_FILE).exists())

    def test_preview_does_not_refresh(self):
        from gs_automation import repair_aio_sources as m
        src = _read(m.__file__)
        self.assertLess(src.index("if not apply:"), src.index("refresh_analytics("))



class TestServiceKeyGuard(unittest.TestCase):
    """RestDbClient nunca debe operar con llave anon/publishable."""

    @staticmethod
    def _jwt(role):
        import base64
        enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
        return enc({"alg": "HS256"}) + "." + enc({"role": role, "iss": "supabase"}) + ".firma"

    def test_rejects_publishable_and_anon_jwt_without_leaking(self):
        from gs_automation.db_rest import RestTransport
        for key in ("sb_publishable_" + "x" * 20, self._jwt("anon"), self._jwt("authenticated")):
            with self.assertRaises(ValueError) as cm:
                RestTransport("https://x.supabase.co", key, session=mock.Mock())
            self.assertNotIn(key, str(cm.exception))

    def test_accepts_secret_and_service_role_jwt(self):
        from gs_automation.db_rest import RestTransport
        for key in ("sb_secret_" + "x" * 20, self._jwt("service_role")):
            RestTransport("https://x.supabase.co", key, session=mock.Mock())

    def test_factory_reads_only_service_key(self):
        from gs_automation.db_factory import make_db_client
        from gs_automation.creds import CredentialError
        env = {"GS_DB_BACKEND": "rest", "SUPABASE_ANON_KEY": "sb_publishable_zzz", "SUPABASE_KEY": "sb_publishable_zzz"}
        with self.assertRaises(CredentialError):          # sin SUPABASE_SERVICE_KEY no hay fallback a anon
            make_db_client({}, ".", environ=env)


if __name__ == "__main__":
    unittest.main()
