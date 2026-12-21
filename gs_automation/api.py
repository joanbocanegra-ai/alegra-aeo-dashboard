"""Cliente DataForSEO en stdlib (urllib) — sin dependencias externas.

A diferencia de `run_batch._dfs_post`, este cliente:
  * conserva los códigos estructurados (top-level y task) vía `errors.py`;
  * ABORTA de inmediato ante un error fatal (401/402/40200/40201/40203),
    lanzando FatalApiError — un saldo agotado no se arregla reintentando;
  * reintenta sólo lo transitorio (429/5xx/40202/timeouts);
  * NUNCA expone URLs con secretos ni credenciales en mensajes de error
    (ver `sanitize.py`) — `urllib` incluye la URL en varios fallos.
"""

from __future__ import annotations

import base64
import http.client
import json
import time
from typing import Callable, Optional, Tuple
from urllib import request as _urlrequest

from .errors import ApiOutcome, DfsError, FatalApiError, classify_response
from .sanitize import sanitize_text

LOCATION_CODE_TO_NAME = {
    "2170": "Colombia",
    "2484": "Mexico",
    "2214": "Dominican Republic",
    "2188": "Costa Rica",
}
USER_DATA_PATH = "/v3/appendix/user_data"       # GET gratuito (docs oficiales)
KNOWN_ENGINES = ("chatgpt_search", "google_aio")


class TransportError(RuntimeError):
    """Fallo de transporte saneado: ni URL (con query) ni credenciales."""


# ── Transporte urllib con timeout SEPARADO de conexión / lectura ───────────────
# `urllib.urlopen` exige un timeout ESCALAR; pasarle una tupla `(connect, read)`
# revienta con TypeError. Aquí la tupla se traduce a conexiones con dos timeouts
# reales (conexión y lectura) en lugar de colapsarla a uno solo.

def _split_timeout(timeout) -> Tuple[Optional[float], Optional[float]]:
    if timeout is None:
        return None, None
    if isinstance(timeout, (tuple, list)):
        vals = [float(x) for x in timeout if x is not None]
        if not vals:
            return None, None
        if len(vals) == 1:
            return vals[0], vals[0]
        return vals[0], vals[1]
    t = float(timeout)
    return t, t


class _SplitTimeoutMixin:
    connect_timeout = None
    read_timeout = None

    def connect(self):                            # pragma: no cover - red real
        if self.connect_timeout is not None:
            self.timeout = self.connect_timeout
        super().connect()
        if self.read_timeout is not None:
            self.timeout = self.read_timeout
            sock = getattr(self, "sock", None)
            if sock is not None:
                try:
                    sock.settimeout(self.read_timeout)
                except OSError:
                    pass


class _SplitTimeoutHTTPConnection(_SplitTimeoutMixin, http.client.HTTPConnection):
    pass


class _SplitTimeoutHTTPSConnection(_SplitTimeoutMixin, http.client.HTTPSConnection):
    pass


def _build_opener(connect_timeout, read_timeout):
    class Conn(_SplitTimeoutHTTPConnection):
        pass

    class SConn(_SplitTimeoutHTTPSConnection):
        pass

    Conn.connect_timeout, Conn.read_timeout = connect_timeout, read_timeout
    SConn.connect_timeout, SConn.read_timeout = connect_timeout, read_timeout

    class HTTP(_urlrequest.HTTPHandler):
        def http_open(self, req):
            return self.do_open(Conn, req)

    class HTTPS(_urlrequest.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(SConn, req)

    class NoRedirect(_urlrequest.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None                           # nunca seguir redirecciones

    return _urlrequest.build_opener(HTTP, HTTPS, NoRedirect)


def _safe_failure_message(exc) -> str:
    """Mensaje de fallo saneado: sin URL, sin query con secretos, sin auth."""
    reason = getattr(exc, "reason", None)
    base = type(exc).__name__
    if reason is not None:
        base = f"{base}: {reason}"
    else:
        text = str(exc)
        if text:
            base = f"{base}: {text}"
    return sanitize_text(base)


def _urllib_transport(method: str, url: str, headers: dict, body: Optional[bytes],
                      timeout) -> Tuple[int, str]:
    connect_to, read_to = _split_timeout(timeout)
    req = _urlrequest.Request(url, data=body, method=method)
    for k, v in headers.items():
        req.add_header(k, v)
    opener = _build_opener(connect_to, read_to)
    try:
        with opener.open(req, timeout=read_to) as resp:
            return resp.getcode(), resp.read().decode("utf-8", "replace")
    except _urlrequest.HTTPError as e:      # 4xx/5xx: necesitamos el body y el código
        try:
            text = e.read().decode("utf-8", "replace")
        except Exception:
            text = ""
        return e.code, text
    except Exception as e:                  # timeouts, DNS, conexión, TLS
        raise TransportError(_safe_failure_message(e)) from None


def build_payload(engine: str, unit: dict) -> list:
    """Construye el payload (lista de 1 tarea) para el motor indicado.

    Fail-closed: un motor desconocido o un `location_code` fuera del alcance NO
    caen a un valor por defecto — lanzan ValueError.
    """
    if engine not in KNOWN_ENGINES:
        raise ValueError(f"motor desconocido: {engine!r} (esperado uno de {KNOWN_ENGINES})")

    from .input_contracts import validate_keyword
    validate_keyword(engine, unit)
    prompt_text = unit.get("prompt_text", "")
    lang = unit.get("language_code") or "es"
    raw_loc = unit.get("location_code")
    loc = str(raw_loc).strip() if raw_loc is not None else ""
    if not loc:
        raise ValueError(f"location_code ausente para {engine} (sin fallback)")

    if engine == "chatgpt_search":
        name = LOCATION_CODE_TO_NAME.get(loc)
        if not name:
            raise ValueError(
                f"location_code {loc!r} fuera del alcance para chatgpt_search "
                f"(conocidos: {sorted(LOCATION_CODE_TO_NAME)}) — sin fallback")
        return [{
            "keyword": prompt_text,
            "location_name": name,
            "language_code": lang,
            "force_web_search": True,
        }]

    # google_aio
    try:
        loc_num = int(loc)
    except ValueError:
        raise ValueError(f"location_code no numérico para google_aio: {loc!r}") from None
    if loc not in LOCATION_CODE_TO_NAME:
        raise ValueError(
            f"location_code {loc!r} fuera del alcance para google_aio "
            f"(conocidos: {sorted(LOCATION_CODE_TO_NAME)}) — sin fallback")
    return [{
        "keyword": prompt_text,
        "location_code": loc_num,
        "language_code": lang,
        "device": unit.get("device") or "desktop",
        "os": "windows",
        "load_async_ai_overview": True,
    }]


class DfsClient:
    def __init__(self, login: str, password: str, base_url: str, *,
                 transport: Optional[Callable] = None,
                 timeout=(10, 180), max_attempts: int = 3,
                 backoff_base: float = 5.0, sleep: Optional[Callable] = None,
                 on_attempt: Optional[Callable[[str, int], None]] = None):
        self.login = login
        self.password = password
        self.base_url = base_url.rstrip("/")
        self.transport = transport or _urllib_transport
        self.timeout = timeout
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_base = backoff_base
        self._sleep = sleep or time.sleep
        # Hook por INTENTO: se llama ANTES de cada envío HTTP. El orquestador lo
        # usa para pre-cargar el costo en el ledger durable (cada intento se
        # factura). Si el hook lanza, la llamada NO se envía (fail-closed).
        self.on_attempt = on_attempt

    def _auth(self) -> str:
        raw = f"{self.login}:{self.password}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    def _headers(self) -> dict:
        return {"Authorization": self._auth(), "Content-Type": "application/json"}

    def _send(self, method: str, path: str, body: Optional[bytes]) -> Tuple[int, str]:
        url = self.base_url + path
        return self.transport(method, url, self._headers(), body, self.timeout)

    def post(self, path: str, payload) -> ApiOutcome:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last: Optional[ApiOutcome] = None
        for attempt in range(1, self.max_attempts + 1):
            if self.on_attempt is not None:
                self.on_attempt(path, attempt)      # pre-carga / fail-closed
            try:
                status, text = self._send("POST", path, body)
            except Exception as e:                       # timeouts, DNS, conexión
                last = ApiOutcome(False, error=DfsError(
                    kind="retryable",
                    message=sanitize_text(f"{type(e).__name__}: {e}"),
                    retryable=True))
                if attempt < self.max_attempts:
                    self._sleep(self._backoff(attempt))
                    continue
                return last

            out = classify_response(status, text)
            out.response_text = text
            out.http_status = status
            # Receipt metadata is independent of success, including HTTP 5xx.
            # Never interpret an absent cost as zero or change retry classification.
            from decimal import Decimal, InvalidOperation
            try:
                receipt = json.loads(text)
                tasks = receipt.get('tasks') or []
                task = tasks[0] if len(tasks) == 1 else {}
                task = task if isinstance(task, dict) else {}
                out.provider_task_id = task.get('id')
                costs = []
                for cost in (task.get('cost'), receipt.get('cost')):
                    if cost is not None and not isinstance(cost, bool):
                        try:
                            amount = Decimal(str(cost))
                            if amount.is_finite() and amount >= 0:
                                costs.append(amount)
                        except (InvalidOperation, ValueError, TypeError):
                            pass
                if costs:
                    # Conservative receipt guard; never sum top-level + task costs.
                    out.reported_cost_usd = str(max(costs))
                if out.error:
                    out.error.top_status_code = out.error.top_status_code or receipt.get('status_code')
                    out.error.task_status_code = out.error.task_status_code or task.get('status_code')
                    out.error.task_status_message = out.error.task_status_message or task.get('status_message')
            except (ValueError, TypeError, AttributeError, InvalidOperation):
                pass
            if out.ok:
                return out
            if out.error and out.error.fatal:
                raise FatalApiError(out.error, outcome=out)  # preserve paid receipt/body while aborting
            if out.error and out.error.retryable and attempt < self.max_attempts:
                self._sleep(self._backoff(attempt))
                continue
            return out
        return last or ApiOutcome(False, error=DfsError(kind="client", message="sin respuesta"))

    def _backoff(self, attempt: int) -> float:
        return self.backoff_base * (2 ** (attempt - 1))

    def post_unit(self, engine: str, unit: dict, path: str) -> ApiOutcome:
        return self.post(path, build_payload(engine, unit))

    def get_api_errors(self, engine, start, end) -> dict:
        """Free, bounded account error history. No paid hooks or hidden retries."""
        from datetime import timezone, timedelta
        paths = {'google_aio':'serp', 'chatgpt_search':'ai_optimization'}
        if engine not in paths or start.tzinfo is None or end.tzinfo is None:
            raise ValueError('Invalid diagnostic scope')
        end = end.astimezone(timezone.utc).replace(microsecond=0)
        start = min(start.astimezone(timezone.utc).replace(microsecond=0),
                    end - timedelta(seconds=1))
        start = max(start, end - timedelta(days=7) + timedelta(seconds=1))
        payload = [{'limit':1000,'offset':0,
            'datetime_from':start.strftime('%Y-%m-%d %H:%M:%S +00:00'),
            'datetime_to':end.strftime('%Y-%m-%d %H:%M:%S +00:00')}]
        path = f'/v3/{paths[engine]}/errors'
        status, text = self.transport('POST', self.base_url + path, self._headers(),
            json.dumps(payload).encode('utf-8'), (5,15))
        data = json.loads(text)
        tasks = data.get('tasks') or []
        task = tasks[0] if tasks else {}
        if (status != 200 or data.get('status_code') != 20000
                or task.get('status_code') != 20000 or data.get('cost') != 0):
            raise RuntimeError('Free API Errors diagnostic unavailable or unexpected cost')
        records = task.get('result') or []
        if not isinstance(records, list):
            raise RuntimeError('Invalid API Errors result')
        return {'records':[{k:sanitize_text(str(r[k]), max_len=200) if k == 'error_message' else r[k]
                            for k in ('id','datetime','function','error_code','error_message','http_code')
                            if k in r} for r in records],
                'may_be_truncated':len(records) >= 1000,
                'datetime_from':payload[0]['datetime_from'],
                'datetime_to':payload[0]['datetime_to']}

    def get_user_data(self) -> dict:
        """GET /v3/appendix/user_data (gratuito).

        Forma REAL (docs oficiales, ``tasks[].result[]``):
          ``money`` = {total, balance, limits, statistics}
          ``price`` = {api → func_type → func_name → priority → {cost, cost_type}}
        `limits`/`statistics` cuelgan de ``money`` (no del nivel `result`).
        """
        status, text = self._send("GET", USER_DATA_PATH, None)
        out = classify_response(status, text)
        if not out.ok:
            if out.error and out.error.fatal:
                raise FatalApiError(out.error)
            raise RuntimeError(f"user_data no disponible: {out.error.summary() if out.error else 'desconocido'}")
        result = (out.result or [{}])[0] or {}
        money = result.get("money", {}) or {}
        return {
            "balance": money.get("balance"),
            "total": money.get("total"),
            "limits": money.get("limits", {}) or {},
            "statistics": money.get("statistics", {}) or {},
            "prices": result.get("price", {}) or {},
        }


# ── Extracción de texto/citas por motor (misma forma que run_batch) ────────────

def parse_engine_result(engine: str, outcome: ApiOutcome, period=None) -> dict:
    """Convierte un ApiOutcome OK en {status, text, citations, message}.

    `no_aio` es un resultado TERMINAL legítimo SÓLO cuando la respuesta SERP es
    válida y no trae `ai_overview`. Si `result` viene vacío o el `ai_overview`
    llega sin contenido, es un ERROR (no se degrada a `no_aio`).
    """
    if not outcome.ok:
        err = outcome.error
        return {"status": "error", "text": "", "citations": [],
                "message": err.summary() if err else "error"}
    if engine == "google_aio" and outcome.task and outcome.task.get("no_aio"):
        return {"status": "no_aio", "text": "", "citations": []}

    from urllib.parse import urlparse

    result = outcome.result or []
    items = (result[0].get("items", []) if result else []) or []

    def _dom(u):
        try:
            d = urlparse(u).netloc.lower()
            return d[4:] if d.startswith("www.") else d
        except Exception:
            return ""

    if engine == "chatgpt_search":
        parts = [it.get("markdown", "") for it in items if it.get("markdown")]
        text = "\n\n".join(parts)
        cites, seen = [], set()
        for it in items:
            for src in it.get("sources", []) or []:
                u = src.get("url", "")
                if u and u not in seen:
                    seen.add(u)
                    cites.append({"title": src.get("title", ""), "url": u,
                                  "domain": _dom(u),
                                  "publication_date": src.get("publication_date", "")})
        if not text:
            return {"status": "error", "text": "", "citations": [],
                    "message": "respuesta vacía de ChatGPT"}
        parsed = {"status": "success", "text": text, "citations": cites}
        # Modelo que informa el proveedor por réplica (tasks[0].result[0].model).
        # Lleno en todas las respuestas archivadas desde octubre de 2026.
        provider_model = (result[0].get("model") if result else None)
        if isinstance(provider_model, str) and provider_model.strip():
            parsed["provider_model"] = provider_model.strip()
        return parsed

    # google_aio — respuesta SERP inválida NO es un no_aio legítimo.
    if not result:
        return {"status": "error", "text": "", "citations": [],
                "message": "respuesta SERP sin 'result' (no es un no_aio legítimo)"}

    find_aio, text, cites = False, "", []
    for it in items:
        if it.get("type") == "ai_overview":
            find_aio = True
            text = (it.get("markdown", "") or it.get("text", "") or
                    it.get("description", "") or "")
            from .aio_citations import extract_aio_citations
            cites = extract_aio_citations(it, organic_items=items, period=period)
            break

    if not find_aio:
        return {"status": "no_aio", "text": "", "citations": []}
    if not text:
        return {"status": "error", "text": "", "citations": [],
                "message": "ai_overview presente pero sin contenido (respuesta inesperada)"}
    return {"status": "success", "text": text, "citations": cites}
