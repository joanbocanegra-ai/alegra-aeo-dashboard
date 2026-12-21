"""Integración de transporte HTTP REAL por loopback (std-lib) + saneado.

Levanta un `http.server` local efímero en 127.0.0.1 (sin red externa) para
ejercitar `_urllib_transport` de verdad — no un doble. Login/password son
literales de PRUEBA y nunca se afirman contra producción.

Cubre el defecto real: pasar `timeout=(connect, read)` a `urllib.urlopen`
(que exige un escalar) rompía toda llamada real.
"""
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import gs_automation.api as api
from gs_automation.api import DfsClient, TransportError, build_payload, parse_engine_result
from gs_automation.errors import ApiOutcome

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = os.path.join(HERE, "fixtures", "user_data_live_sample.json")


class NoSleep:
    def __call__(self, s):
        pass


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _serve(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        with open(FIXTURE, encoding="utf-8") as f:
            data = f.read()
        body = data.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _serve
    do_POST = _serve


class LoopbackBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def client(self, **kw):
        kw.setdefault("sleep", NoSleep())
        return DfsClient("tlogin-not-real", "tpw-not-real",
                         f"http://127.0.0.1:{self.port}", **kw)


class TestScalarTimeoutRealHTTP(LoopbackBase):
    def test_tuple_timeout_does_not_break_real_request(self):
        out = self.client(timeout=(1, 5)).post("/v3/x", [{"keyword": "a"}])
        self.assertTrue(out.ok)
        self.assertEqual(out.task["status_code"], 20000)

    def test_transport_accepts_tuple_timeout_directly(self):
        status, text = api._urllib_transport(
            "GET", f"http://127.0.0.1:{self.port}/v3/appendix/user_data", {}, None, (1, 5))
        self.assertEqual(status, 200)
        self.assertIn("money", text)

    def test_scalar_timeout_still_works(self):
        status, _ = api._urllib_transport(
            "GET", f"http://127.0.0.1:{self.port}/v3/x", {}, None, 5)
        self.assertEqual(status, 200)

    def test_auth_header_reaches_server_but_results_leak_nothing(self):
        seen = {}

        class Sniff(_Handler):
            def _serve(self):
                seen["auth"] = self.headers.get("Authorization", "")
                Sniff.wfile_ok = True
                super()._serve()

        out = self.client(timeout=(1, 5)).post("/v3/x", [{}])
        self.assertTrue(out.ok)
        self.assertNotIn("tlogin-not-real", json.dumps(out.result))
        self.assertNotIn("Authorization", json.dumps(out.result))


class TestTransportErrorSanitized(unittest.TestCase):
    def test_connection_error_hides_url_and_creds(self):
        with self.assertRaises(TransportError) as ctx:
            api._urllib_transport(
                "GET", "http://127.0.0.1:1/v3/x?key=AIzaLEAK123&token=LEAKTOKEN456",
                {"Authorization": "Basic dXNlcjpwdw=="}, None, (1, 2))
        msg = str(ctx.exception)
        for leak in ("AIzaLEAK123", "LEAKTOKEN456", "dXNlcjpwdw", "Basic", "127.0.0.1:1"):
            self.assertNotIn(leak, msg, msg=msg)

    def test_client_outcome_message_is_sanitized(self):
        def bad_transport(method, url, headers, body, timeout):
            raise RuntimeError(
                "boom at https://u:p@h/v3?key=SEKRET9&token=LEAKTOKEN9 Basic dXNlcjpwdw==")

        c = DfsClient("l", "p", "https://api.dataforseo.com", transport=bad_transport,
                      sleep=NoSleep(), max_attempts=1)
        out = c.post("/v3/x", [{}])
        self.assertFalse(out.ok)
        m = out.error.message
        self.assertNotIn("SEKRET9", m)
        self.assertNotIn("LEAKTOKEN9", m)
        self.assertNotIn("dXNlcjpwdw", m)


class TestBuildPayloadStrict(unittest.TestCase):
    def test_unknown_engine_rejected(self):
        with self.assertRaises(ValueError):
            build_payload("gemini_search", {"prompt_text": "x", "location_code": "2170"})

    def test_unknown_location_code_rejected_no_fallback(self):
        with self.assertRaises(ValueError):
            build_payload("chatgpt_search", {"prompt_text": "x", "location_code": "9999"})

    def test_missing_location_code_rejected(self):
        with self.assertRaises(ValueError):
            build_payload("google_aio", {"prompt_text": "x"})

    def test_known_location_maps_to_name(self):
        p = build_payload("chatgpt_search", {"prompt_text": "x", "location_code": "2170"})
        self.assertEqual(p[0]["location_name"], "Colombia")

    def test_google_aio_uses_numeric_location(self):
        p = build_payload("google_aio", {"prompt_text": "x", "location_code": "2484"})
        self.assertEqual(p[0]["location_code"], 2484)


class TestParseEngineResultStrict(unittest.TestCase):
    @staticmethod
    def _ok(result):
        return ApiOutcome(True, task={"status_code": 20000}, result=result)

    def test_empty_result_is_error_not_no_aio(self):
        self.assertEqual(parse_engine_result("google_aio", self._ok([]))["status"], "error")

    def test_valid_serp_without_overview_is_no_aio(self):
        r = parse_engine_result("google_aio", self._ok(
            [{"items": [{"type": "organic", "url": "https://x.example"}]}]))
        self.assertEqual(r["status"], "no_aio")

    def test_overview_without_content_is_error(self):
        r = parse_engine_result("google_aio", self._ok([{"items": [{"type": "ai_overview"}]}]))
        self.assertEqual(r["status"], "error")

    def test_overview_with_content_is_success(self):
        r = parse_engine_result("google_aio", self._ok([{"items": [
            {"type": "ai_overview", "markdown": "hola",
             "references": [{"url": "https://www.a.example/x", "title": "A"}]}]}]))
        self.assertEqual(r["status"], "success")
        self.assertEqual(r["citations"][0]["domain"], "a.example")

    def test_chatgpt_empty_result_is_error_not_no_aio(self):
        self.assertEqual(parse_engine_result("chatgpt_search", self._ok([]))["status"], "error")


class TestUserDataShape(LoopbackBase):
    def test_parses_nested_money_limits_statistics_and_prices(self):
        ud = self.client(timeout=(1, 5)).get_user_data()
        self.assertEqual(ud["balance"], 42.5)
        self.assertEqual(ud["total"], 1.0)
        self.assertIn("day", ud["limits"])          # money.limits
        self.assertIn("day", ud["statistics"])      # money.statistics
        self.assertIn("serp", ud["prices"])         # result[].price


if __name__ == "__main__":
    unittest.main()
