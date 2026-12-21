"""Pruebas del cliente DataForSEO en stdlib (offline, transport inyectado)."""
import unittest

from gs_automation.api import DfsClient
from gs_automation.errors import FatalApiError
from tests.fakes import FakeTransport, body, task_error


class NoSleep:
    def __call__(self, s):
        pass


def client(transport, **kw):
    return DfsClient("login", "pw", "https://api.dataforseo.com",
                     transport=transport, sleep=NoSleep(), **kw)


class TestPostSuccess(unittest.TestCase):
    def test_ok_returns_task(self):
        t = FakeTransport([(200, body())])
        out = client(t).post("/v3/x", [{"keyword": "a"}])
        self.assertTrue(out.ok)
        self.assertEqual(out.task["status_code"], 20000)

    def test_sends_basic_auth_header(self):
        t = FakeTransport([(200, body())])
        client(t).post("/v3/x", [{}])
        self.assertTrue(t.calls[0]["headers"]["Authorization"].startswith("Basic "))


class TestFatalNeverRetried(unittest.TestCase):
    def test_http_401_raises_immediately(self):
        t = FakeTransport([(401, "{}"), (200, body())])
        with self.assertRaises(FatalApiError):
            client(t).post("/v3/x", [{}])
        self.assertEqual(len(t.calls), 1)   # no reintenta credenciales inválidas

    def test_task_40200_balance_raises_immediately(self):
        t = FakeTransport([(200, task_error(40200, "payment required")), (200, body())])
        with self.assertRaises(FatalApiError):
            client(t).post("/v3/x", [{}])
        self.assertEqual(len(t.calls), 1)

    def test_task_40203_cost_limit_raises(self):
        t = FakeTransport([(200, task_error(40203, "the cost limit has been exceeded"))])
        with self.assertRaises(FatalApiError):
            client(t).post("/v3/x", [{}])


class TestRetryable(unittest.TestCase):
    def test_http_500_then_ok(self):
        t = FakeTransport([(500, "err"), (200, body())])
        out = client(t, max_attempts=3).post("/v3/x", [{}])
        self.assertTrue(out.ok)
        self.assertEqual(len(t.calls), 2)

    def test_task_40202_rate_limit_then_ok(self):
        t = FakeTransport([(200, task_error(40202, "rate-limit per minute exceeded")),
                           (200, body())])
        out = client(t, max_attempts=3).post("/v3/x", [{}])
        self.assertTrue(out.ok)
        self.assertEqual(len(t.calls), 2)

    def test_transport_exception_then_ok(self):
        t = FakeTransport([TimeoutError("connect timeout"), (200, body())])
        out = client(t, max_attempts=3).post("/v3/x", [{}])
        self.assertTrue(out.ok)

    def test_exhausted_retryable_returns_error_outcome(self):
        t = FakeTransport([(429, "x")])
        out = client(t, max_attempts=2).post("/v3/x", [{}])
        self.assertFalse(out.ok)
        self.assertTrue(out.error.retryable)
        self.assertEqual(len(t.calls), 2)


class TestClientError(unittest.TestCase):
    def test_task_40501_not_retried_not_fatal(self):
        t = FakeTransport([(200, task_error(40501, "invalid field: keyword"))])
        out = client(t, max_attempts=3).post("/v3/x", [{}])
        self.assertFalse(out.ok)
        self.assertFalse(out.error.retryable)
        self.assertFalse(out.error.fatal)
        self.assertEqual(len(t.calls), 1)


class TestUserData(unittest.TestCase):
    def _ud(self, balance=42.5):
        import json
        return json.dumps({"status_code": 20000, "status_message": "Ok.",
                           "tasks": [{"status_code": 20000, "result": [
                               {"money": {"total": 100.0, "balance": balance},
                                "limits": {"day": 50}}]}]})

    def test_parses_balance(self):
        t = FakeTransport([(200, self._ud(42.5))])
        ud = client(t).get_user_data()
        self.assertEqual(ud["balance"], 42.5)

    def test_uses_free_endpoint(self):
        t = FakeTransport([(200, self._ud())])
        client(t).get_user_data()
        self.assertIn("/v3/appendix/user_data", t.calls[0]["url"])


if __name__ == "__main__":
    unittest.main()
