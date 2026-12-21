"""Fakes para pruebas OFFLINE — claramente etiquetados, no son producción.

Ninguno hace red ni toca la DB real. Simulan respuestas para ejercitar las
rutas críticas del runner de forma determinista.
"""
from __future__ import annotations

import json

from gs_automation.errors import ApiOutcome, DfsError, FatalApiError


class FakeTransport:
    """Transport( method, url, headers, body, timeout ) -> (status:int, text:str).

    `responses` es una lista de tuplas (status, text) o excepciones; se repite
    la última si se hacen más llamadas que respuestas.
    """

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers), "body": body})
        idx = min(len(self.calls) - 1, len(self.responses) - 1)
        r = self.responses[idx] if self.responses else (200, "{}")
        if isinstance(r, Exception):
            raise r
        return r


def body(top_code=20000, tasks=None, top_msg="Ok."):
    if tasks is None:
        tasks = [{"id": "t", "status_code": 20000, "status_message": "Ok.",
                  "result": [{"items": []}]}]
    return json.dumps({"version": "0.1.0", "status_code": top_code,
                       "status_message": top_msg, "tasks": tasks})


def task_error(code, msg):
    return body(tasks=[{"id": "t", "status_code": code, "status_message": msg}])


class FakeDfsClient:
    """Cliente DFS simulado. `handler(engine, unit) -> dict` decide la respuesta.

    Devuelve dicts:
      {"ok": True, "text": ..., "citations": [...]}
      {"status": "no_aio"}
      {"status": "error", "message": ..., "retryable": bool}
      {"status": "error", "message": ..., "fatal": True, "task_status_code": int}
    """

    def __init__(self, handler, balance=100.0, limits=None, statistics=None,
                 prices=None, total=None):
        self.handler = handler
        self.balance = balance
        self.limits = {} if limits is None else limits
        self.statistics = {} if statistics is None else statistics
        self.prices = {} if prices is None else prices
        self.total = balance if total is None else total
        self.calls = []
        self.user_data_calls = 0

    def get_user_data(self):
        self.user_data_calls += 1
        return {"balance": self.balance, "total": self.total,
                "limits": self.limits, "statistics": self.statistics,
                "prices": self.prices}

    def post_unit(self, engine, unit, path):
        self.calls.append(dict(unit))
        r = self.handler(engine, unit)
        if r.get("ok"):
            if engine == "chatgpt_search":
                md = r["text"] if r.get("text") is not None else "texto de prueba"
                res = [{"items": [{"markdown": md, "sources": []}]}]
                if r.get("model") is not None:
                    res[0]["model"] = r["model"]
            else:
                aio = r["text"] if r.get("text") is not None else "aio de prueba"
                res = [{"items": [{"type": "ai_overview", "markdown": aio,
                                   "references": []}]}]
            return ApiOutcome(True, task={"status_code": 20000}, result=res)
        if r.get("fatal"):
            raise FatalApiError(DfsError(
                kind=r.get("kind", "payment"), fatal=True,
                task_status_code=r.get("task_status_code"),
                message=r.get("message", "fatal")))
        if r.get("status") == "no_aio":
            # no_aio se modela como un outcome ok con marca especial
            return ApiOutcome(True, task={"status_code": 20000, "no_aio": True})
        return ApiOutcome(False, error=DfsError(
            kind="retryable" if r.get("retryable") else "client",
            retryable=bool(r.get("retryable")), message=r.get("message", "err")))


class FakeDB:
    """DB en memoria. `corrupt=True` simula una carga incompleta (para el gate).

    `content_corrupt=True` mantiene los CONTEOS iguales pero altera el
    contenido: sirve para probar que la verificación compara claves+contenido y
    no sólo conteos.
    """

    def __init__(self, corrupt=False, content_corrupt=False):
        self._stored = {}
        self._rows = {}
        self.upsert_calls = []
        self.corrupt = corrupt
        self.content_corrupt = content_corrupt

    @staticmethod
    def _groups(rows):
        return len({(r.get("prompt_id"), r.get("country_id"), r.get("model_source"))
                    for r in rows})

    def _transform(self, batch_id, rows):
        return {"metricas": self._groups(rows), "respuestas": len(rows)}

    def expected_counts(self, batch_id, rows):
        return self._transform(batch_id, rows)

    def upsert_batch(self, batch_id, rows):
        self.upsert_calls.append((batch_id, len(rows)))
        stored = self._transform(batch_id, rows)
        if self.corrupt:
            stored = dict(stored)
            stored["respuestas"] = max(0, stored["respuestas"] - 1)
        self._stored[batch_id] = stored
        keep = [dict(r) for r in rows]
        if self.content_corrupt and keep:
            keep[0]["raw_response_text"] = "CONTENIDO ALTERADO"
            keep[0]["status"] = "error"
        self._rows[batch_id] = keep
        return stored

    def count_batch(self, batch_id):
        return dict(self._stored.get(batch_id, {}))

    def batch_exists(self, batch_id):
        return batch_id in self._rows

    @staticmethod
    def _key(r):
        return (r.get("prompt_id"), r.get("country_id"), r.get("model_source"),
                int(r.get("replicate_id") or 0))

    def verify_batch_content(self, batch_id, rows):
        stored = self._rows.get(batch_id)
        if stored is None:
            return {"keys_match": False, "content_match": False, "reason": "batch ausente"}
        sk = {self._key(r) for r in stored}
        ek = {self._key(r) for r in rows}
        sc = {self._key(r): (r.get("raw_response_text"), r.get("status")) for r in stored}
        ec = {self._key(r): (r.get("raw_response_text"), r.get("status")) for r in rows}
        return {"keys_match": sk == ek, "content_match": sc == ec,
                "stored": len(stored), "expected": len(rows)}

    def readiness_precheck(self, rows):
        return {"read_only": True, "transaction_read_only": "on",
                "missing_columns": {}, "ready": True,
                "expected_counts": self._transform("", rows)}

    def close(self):
        pass


class FakeNotifier:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    def send(self, batch_id, summary):
        if self.fail:
            raise RuntimeError("webhook falló (simulado)")
        self.sent.append((batch_id, summary))
        return True
