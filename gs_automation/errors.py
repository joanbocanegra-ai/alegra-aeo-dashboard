"""Clasificación de respuestas/errores de DataForSEO.

Motivación (bug real de run_batch._dfs_post): la función devolvía
`(None, mensaje_de_error)` — el llamador solo veía un string, perdía los
códigos estructurados y no podía distinguir "saldo agotado" (abortar todo)
de "timeout" (reintentar). Esta capa hace esa distinción explícita.

Semántica confirmada en docs oficiales
(https://docs.dataforseo.com/v3/appendix/errors/):
  * HTTP 401 Unauthorized   → credenciales inválidas            → FATAL
  * HTTP 402 Payment Required → problema de facturación/saldo   → FATAL
  * 40200 payment required   → saldo debe recargarse            → FATAL
  * 40201 unusual activity   → acceso pausado                   → FATAL
  * 40202 rate-limit/minute   → hasta 2000 rpm                   → REINTENTABLE
  * 40203 cost limit exceeded → límite de costo del panel        → FATAL
  * 5xxxx internal server error                                  → REINTENTABLE
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

# ── Conjuntos de códigos ──────────────────────────────────────────────────────

# HTTP que exigen abortar TODO el batch (no se arreglan reintentando).
FATAL_HTTP = {401, 402}

# Mensajes de status HTTP que sí vale la pena reintentar.
RETRYABLE_HTTP = {429, 500, 502, 503, 504}

# Códigos de tarea (task.status_code) fatales → abortar todo el batch.
FATAL_TASK = {40200, 40201, 40203, 40100, 40300}

# Códigos de tarea fatales si aparecen en el nivel superior de la respuesta.
FATAL_TOP = {40200, 40201, 40203, 40100, 40300}

# Códigos de tarea reintentables explícitos (40202 = rate-limit por minuto).
# 40101 = Internal SE Server Error, confirmed by real pilot receipt and docs.
# It is not 40100 (authentication); retry even if the provider changes its text.
RETRYABLE_TASK = {40101, 40202}

# Fragmentos de mensaje que indican fallo transitorio del lado servidor.
RETRYABLE_MSG = (
    "internal se server error", "internal error", "timeout",
    "service unavailable", "try again", "too many requests",
    "rate-limit", "rate limit",
)


@dataclass
class DfsError:
    """Error estructurado. Conserva códigos top-level y de tarea."""
    kind: str                       # 'auth' | 'payment' | 'retryable' | 'client' | 'transport'
    message: str = ""
    http_code: Optional[int] = None
    top_status_code: Optional[int] = None
    top_status_message: Optional[str] = None
    task_status_code: Optional[int] = None
    task_status_message: Optional[str] = None
    retryable: bool = False
    fatal: bool = False

    def summary(self) -> str:
        parts = [f"kind={self.kind}"]
        if self.http_code is not None:
            parts.append(f"http={self.http_code}")
        if self.top_status_code is not None:
            parts.append(f"top={self.top_status_code}")
        if self.task_status_code is not None:
            parts.append(f"task={self.task_status_code}")
        parts.append(f"retryable={self.retryable}")
        parts.append(f"fatal={self.fatal}")
        return " ".join(parts)


@dataclass
class ApiOutcome:
    """Resultado de una llamada: o trae task OK, o trae error estructurado."""
    ok: bool
    task: Optional[dict] = None
    error: Optional[DfsError] = None
    result: list = field(default_factory=list)
    provider_task_id: Optional[str] = None
    reported_cost_usd: Optional[str] = None
    response_text: Optional[str] = None
    http_status: Optional[int] = None


def is_fatal(outcome: ApiOutcome) -> bool:
    return bool(outcome.error and outcome.error.fatal)


def _fatal_kind(code: Optional[int]) -> str:
    if code in (401, 40100, 40300):
        return "auth"
    return "payment"


def _msg_is_retryable(msg: str) -> bool:
    m = (msg or "").lower()
    return any(k in m for k in RETRYABLE_MSG)


def classify_response(http_status: int, body_text: str) -> ApiOutcome:
    """Convierte (status HTTP, cuerpo crudo) en un ApiOutcome clasificado.

    Nunca lanza por cuerpo no-JSON: degrada a error de cliente.
    """
    # ── Nivel transporte/HTTP ────────────────────────────────────────────
    if http_status in FATAL_HTTP:
        return ApiOutcome(False, error=DfsError(
            kind=_fatal_kind(http_status), http_code=http_status,
            message=f"HTTP {http_status}",
            top_status_message=str(http_status), fatal=True))

    if http_status in RETRYABLE_HTTP:
        return ApiOutcome(False, error=DfsError(
            kind="retryable", http_code=http_status,
            message=f"HTTP {http_status}", retryable=True))

    if http_status >= 400:
        return ApiOutcome(False, error=DfsError(
            kind="client", http_code=http_status, message=f"HTTP {http_status}"))

    # ── Nivel cuerpo/JSON ────────────────────────────────────────────────
    try:
        data = json.loads(body_text)
    except Exception:
        return ApiOutcome(False, error=DfsError(
            kind="client", http_code=http_status,
            message="respuesta no-JSON del servidor"))

    if not isinstance(data, dict):
        return ApiOutcome(False, error=DfsError(
            kind="client", http_code=http_status, message="JSON no-objeto"))

    top_code = data.get("status_code")
    top_msg = data.get("status_message")

    # Fatal en el nivel superior (algunas respuestas no traen tasks).
    if top_code in FATAL_TOP:
        return ApiOutcome(False, error=DfsError(
            kind=_fatal_kind(top_code), http_code=http_status,
            top_status_code=top_code, top_status_message=top_msg,
            message=str(top_msg or top_code), fatal=True))

    tasks = data.get("tasks") or []
    if not tasks:
        return ApiOutcome(False, error=DfsError(
            kind="retryable", http_code=http_status,
            top_status_code=top_code, top_status_message=top_msg,
            message="no tasks", retryable=True))

    task = tasks[0] or {}
    tcode = task.get("status_code")
    tmsg = task.get("status_message")

    if tcode == 20000:
        return ApiOutcome(True, task=task, result=task.get("result") or [])

    if tcode in FATAL_TASK:
        return ApiOutcome(False, error=DfsError(
            kind=_fatal_kind(tcode), http_code=http_status,
            top_status_code=top_code, top_status_message=top_msg,
            task_status_code=tcode, task_status_message=tmsg,
            message=str(tmsg or tcode), fatal=True))

    retryable = (
        tcode in RETRYABLE_TASK
        or (isinstance(tcode, int) and tcode >= 50000)
        or _msg_is_retryable(tmsg)
    )
    return ApiOutcome(False, error=DfsError(
        kind="retryable" if retryable else "client", http_code=http_status,
        top_status_code=top_code, top_status_message=top_msg,
        task_status_code=tcode, task_status_message=tmsg,
        message=str(tmsg or tcode), retryable=retryable))


class FatalApiError(RuntimeError):
    """Se lanza cuando una respuesta fatal obliga a abortar todo el batch."""

    def __init__(self, dfs_error: DfsError, *, outcome: Optional[ApiOutcome] = None):
        self.dfs_error = dfs_error
        self.outcome = outcome
        super().__init__(f"FATAL DataForSEO: {dfs_error.summary()} — {dfs_error.message}")
