"""Pruebas OFFLINE del backend REST (sin red): sesión HTTP simulada."""
import json
import unittest

from gs_automation.db_rest import RestTransport, RestDbClient, RestError
from gs_automation.db_factory import backend_name, required_credential_keys, make_db_client
from gs_automation.creds import CredentialError

KEY = "sb_secret_TESTKEY_never_print"


class Resp:
    def __init__(self, status, payload=None, headers=None):
        self.status_code = status
        self._p = payload
        self.headers = headers or {}
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self._p


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, params=None, data=None, headers=None, timeout=None):
        self.calls.append(dict(method=method, url=url, params=params, data=data, headers=headers))
        r = self.responses.pop(0) if self.responses else Resp(200, [])
        if isinstance(r, Exception):
            raise r
        return r

    def close(self):
        pass


def transport(responses, **kw):
    s = FakeSession(responses)
    return RestTransport("https://abc.supabase.co", KEY, session=s, sleep=lambda *_: None, **kw), s


class TestTransport(unittest.TestCase):
    def test_rejects_http_and_private(self):
        for url in ("http://abc.supabase.co", "https://localhost", "https://127.0.0.1",
                    "https://10.0.0.5", "https://192.168.1.2"):
            with self.assertRaises(ValueError):
                RestTransport(url, KEY, session=FakeSession([]))

    def test_headers_and_base(self):
        t, s = transport([Resp(200, {})])
        t.request("GET", "metricas")
        c = s.calls[0]
        self.assertEqual(c["url"], "https://abc.supabase.co/rest/v1/metricas")
        self.assertEqual(c["headers"]["apikey"], KEY)
        self.assertEqual(c["headers"]["Authorization"], "Bearer " + KEY)
        self.assertNotIn(KEY, repr(t))

    def test_retries_then_succeeds(self):
        t, s = transport([Resp(503), ConnectionError("x"), Resp(200, [])], max_attempts=5)
        t.request("GET", "x")
        self.assertEqual(len(s.calls), 3)

    def test_no_retry_on_4xx_and_key_redacted(self):
        bad = Resp(400, {"message": "bad " + KEY})
        t, s = transport([bad])
        with self.assertRaises(RestError) as cm:
            t.request("POST", "metricas", body=[{}])
        self.assertNotIn(KEY, str(cm.exception))
        self.assertEqual(len(s.calls), 1)

    def test_gives_up(self):
        t, s = transport([Resp(500)] * 3, max_attempts=3)
        with self.assertRaises(RestError):
            t.request("GET", "x")


class TestUpsert(unittest.TestCase):
    def test_upsert_chunks_on_conflict_and_prefer(self):
        t, s = transport([Resp(201), Resp(201), Resp(201)])
        c = RestDbClient(None, None, transport=t, chunk_size=2)
        rows = [{"batch_id": "B", "prompt_id": f"P{i}", "model_source": "m", "v": i} for i in range(5)]
        n = c.upsert_rows("metricas", rows, ["batch_id", "prompt_id", "model_source"])
        self.assertEqual(n, 5)
        self.assertEqual(len(s.calls), 3)
        call = s.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["params"]["on_conflict"], "batch_id,prompt_id,model_source")
        self.assertIn("resolution=merge-duplicates", call["headers"]["Prefer"])
        self.assertEqual(len(json.loads(call["data"])), 2)

    def test_dry_run_never_writes(self):
        t, s = transport([])
        c = RestDbClient(None, None, transport=t, dry_run=True)
        c.upsert_rows("metricas", [{"batch_id": "B"}], ["batch_id"])
        c._delete_ids("metricas", [1, 2])
        self.assertEqual(s.calls, [])

    def test_count_batch_parses_content_range(self):
        t, s = transport([Resp(206, [], {"content-range": "0-0/83"})] * 4)
        c = RestDbClient(None, None, transport=t)
        self.assertEqual(c.count_batch("B")["metricas"], 83)

    def test_precheck_reports_unexposed_table(self):
        spec = {"definitions": {"metricas": {"properties": {k: {} for k in
                ["batch_id", "prompt_id", "model_source", "top_brand"]}}}}
        t, s = transport([Resp(200, spec)])
        rd = RestDbClient(None, None, transport=t).readiness_precheck([])
        self.assertFalse(rd["ready"])
        self.assertIn("marcas", rd["missing_columns"])
        self.assertTrue(all(c["method"] == "GET" for c in s.calls))


class TestFactory(unittest.TestCase):
    def test_default_postgres(self):
        self.assertEqual(backend_name({}), "postgres")
        self.assertIn("DATABASE_URL", required_credential_keys({}))

    def test_rest_requires_key(self):
        env = {"GS_DB_BACKEND": "rest"}
        self.assertNotIn("DATABASE_URL", required_credential_keys(env))
        with self.assertRaises(CredentialError):
            make_db_client({}, ".", environ=env)

    def test_invalid_backend(self):
        with self.assertRaises(CredentialError):
            backend_name({"GS_DB_BACKEND": "mysql"})


if __name__ == "__main__":
    unittest.main()


class TestBatchesInRange(unittest.TestCase):
    def test_get_only_with_date_filters(self):
        from datetime import date
        t, s = transport([Resp(200, [{"batch_id": "B2"}, {"batch_id": "B1"}, {"batch_id": "B2"}])])
        c = RestDbClient(None, None, transport=t)
        out = c.batches_in_range("CO", date(2026, 11, 16), date(2026, 11, 22))
        self.assertEqual(out, ["B1", "B2"])
        call = s.calls[0]
        self.assertEqual(call["method"], "GET")
        params = dict((k, v) for k, v in call["params"] if k != "batch_date")
        self.assertEqual(params["country_id"], "eq.CO")
        self.assertIn(("batch_date", "gte.2026-11-16"), call["params"])
        self.assertIn(("batch_date", "lte.2026-11-22"), call["params"])
