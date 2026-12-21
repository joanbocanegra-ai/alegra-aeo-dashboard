"""Notificador de alertas por webhook, con validación EXACTA de destino.

Seguridad:
  * Sólo se envía a un destino validado: ``https`` + host exacto
    ``chat.googleapis.com`` + path ``/v1/spaces/<id>/messages`` + EXACTAMENTE
    los parámetros ``key`` y ``token``. Sin userinfo, sin puerto, sin fragmento.
  * Nunca se siguen redirecciones (evita filtrar el key/token a otro host).
  * Los mensajes se SANEAN: no incluyen la URL del webhook (que lleva el
    secreto) ni credenciales (ver ``sanitize.py``).
  * Las excepciones de transporte se sanean (sin URL ni credenciales).
"""

from __future__ import annotations

import json
import re
import time
from urllib.parse import parse_qs, urlsplit

from .api import _urllib_transport
from .sanitize import sanitize_text

ALLOWED_HOST = "chat.googleapis.com"
DASHBOARD_URL = 'https://alegra-aeo-dashboard.onrender.com/'
_PATH_RE = re.compile(r"^/v1/spaces/[A-Za-z0-9_-]+/messages$")
_REQUIRED_PARAMS = {"key", "token"}


class NotificationError(RuntimeError):
    """Alerta no enviable: destino inválido, respuesta de error o transporte."""


def validate_destination(url: str) -> str:
    """Valida el destino de forma ESTRICTA; devuelve la URL exacta o lanza."""
    if not isinstance(url, str) or not url.strip():
        raise NotificationError("destino de webhook vacío")
    url = url.strip()
    parts = urlsplit(url)
    try:
        hostname = parts.hostname
        port = parts.port
    except ValueError as e:                       # puerto malformado
        raise NotificationError(f"destino con puerto inválido: {e}") from None
    if parts.scheme != "https":
        raise NotificationError("el webhook debe ser https")
    if parts.username or parts.password:
        raise NotificationError("el webhook no debe llevar credenciales en la URL")
    if port is not None:
        raise NotificationError("el webhook no debe declarar puerto")
    if hostname != ALLOWED_HOST:
        raise NotificationError(f"host de webhook no permitido: {hostname!r}")
    if parts.fragment:
        raise NotificationError("el webhook no debe llevar fragmento")
    if not _PATH_RE.match(parts.path):
        raise NotificationError(f"path de webhook inesperado: {parts.path!r}")
    params = parse_qs(parts.query, keep_blank_values=True)
    if set(params) != _REQUIRED_PARAMS:
        raise NotificationError(
            f"parámetros de webhook inesperados: {sorted(params)} (se exige exactamente "
            f"{sorted(_REQUIRED_PARAMS)})")
    if not params["key"][0] or not params["token"][0]:
        raise NotificationError("webhook sin key/token")
    return url


class GoogleChatNotifier:
    def __init__(self, webhook_url: str, *, expected: str = None, timeout=15,
                 transport=None, max_attempts: int = 3, sleep=None):
        self.destination = validate_destination(webhook_url)
        if expected is not None:
            expected_norm = validate_destination(expected)
            if expected_norm != self.destination:
                raise NotificationError("el destino del webhook no coincide con el esperado")
        self.timeout = timeout
        self.transport = transport or _urllib_transport   # urllib escalar/split
        self.max_attempts = max(1, int(max_attempts))
        self._sleep = sleep or time.sleep

    def _publication_message(self, batch_id: str, summary: dict) -> str:
        """Human-facing notice; technical proof stays in publication records."""
        from datetime import datetime
        names = {'MX':'México','CO':'Colombia','DO':'República Dominicana','CR':'Costa Rica'}
        country = names.get(summary.get('country'), '')
        heading = 'Golden Stack | Resultados publicados' + (': '+country if country else '')
        lines = [heading]
        try:
            date = datetime.strptime(batch_id, '%Y%m%dT%H%M%SZ')
            months = ('enero','febrero','marzo','abril','mayo','junio','julio',
                      'agosto','septiembre','octubre','noviembre','diciembre')
            lines.append(f'Medición: {date.day} de {months[date.month-1]} de {date.year}.')
        except (ValueError, TypeError):
            pass
        period = sanitize_text(summary.get('period'), max_len=20)
        if period:
            lines.append('Período: '+period+'.')
        verification = summary.get('verification') or {}
        coverage = verification.get('coverage') or {}
        prompts = {g['prompt_id'] for g in coverage.get('groups', [])
                   if isinstance(g,dict) and isinstance(g.get('prompt_id'),str)}
        rows = summary.get('rows')
        counts = []
        if prompts:
            counts.append(f'{len(prompts)} prompts')
        if type(rows) is int:
            counts.append(f'{rows} resultados válidos')
        if counts:
            lines.append('Cobertura: '+' y '.join(counts)+'.')
        dashboard = verification.get('dashboard')
        if dashboard and not dashboard.get('verified'):
            lines.append('Los datos están publicados; la vista del dashboard sigue pendiente de verificación.')
        else:
            lines.append('Ya pueden consultar los resultados de esta medición en el dashboard Golden Stack.')
        if (summary.get('analytics_refresh') or {}).get('status') == 'pending':
            lines.append('Aviso técnico: la vista de análisis por dominio no se actualizó; '
                         'los datos publicados están correctos y el refresco queda pendiente.')
        lines.append('Consultar dashboard: '+DASHBOARD_URL)
        selection = []
        if country:
            selection.append(country)
        if period:
            selection.append('el período '+period)
        if selection:
            lines.append('Seleccionen '+' y '.join(selection)+'.')
        minimum = summary.get('minimum_valid_replicates')
        missing = summary.get('missing_replicas')
        if type(missing) is int and missing > 0:
            if type(minimum) is int:
                lines.append(f'Todos los prompts cumplen el mínimo de {minimum} réplicas válidas por motor.')
            lines.append(f'Nota de cobertura: {missing} réplicas faltantes registradas; no se incluyeron errores como respuestas.')
        lines.append('Si aún no aparece la nueva medición, recarguen la página; la caché puede demorar la actualización.')
        return '\n'.join(sanitize_text(line, max_len=220) for line in lines)

    def _build_message(self, batch_id: str, summary: dict) -> str:
        summary = summary or {}
        if summary.get('event') == 'inicio_programado':
            names = {'MX':'México','CO':'Colombia','DO':'República Dominicana','CR':'Costa Rica'}
            country = names.get(summary.get('country'), summary.get('country') or '')
            lines = ['Golden Stack | Inicio de medición: '+country]
            if summary.get('period'):
                lines.append('Período: '+str(summary['period'])+'.')
            if summary.get('detail'):
                lines.append(str(summary['detail']))
            lines.append('Los nuevos resultados todavía no están publicados. Avisaremos cuando la carga haya sido verificada en Golden Stack.')
            return '\n'.join(sanitize_text(line,max_len=300) for line in lines)
        if summary.get('event') == 'publicado':
            return self._publication_message(batch_id, summary)
        if summary.get('event') in ('secuencia_completa','alcance_autorizado_completo'):
            names = {'MX':'México','CO':'Colombia','DO':'República Dominicana','CR':'Costa Rica'}
            countries = [names[c] for c in summary.get('countries', []) if c in names]
            lines = ['Golden Stack | Proceso finalizado']
            if countries:
                lines.append('Países procesados: '+', '.join(countries)+'.')
            lines.append('El aviso de publicación de cada país confirma qué mediciones se cargaron para consultar en Golden Stack.')
            return '\n'.join(sanitize_text(line,max_len=220) for line in lines)
        parts = [f"Golden Stack Monitor — {summary.get('event', 'alerta')}"]
        if summary.get("period"):
            parts.append(f"periodo {summary['period']}")
        if batch_id:
            parts.append(f"batch {batch_id}")
        for key in ("country", "countries", "blocked_country", "balance_usd", "required_usd",
                    "engine", "valid", "total", "pause_id", "error_codes",
                    "confirmed_cost_usd", "unknown_cost_attempts", "diagnostic",
                    "minimum_valid_replicates", "missing_replicas",
                    "next_country", "next_required_usd", "spent", "cap", "reason",
                    "rows", "success", "no_aio", "error", "calls",
                    "verification", "detail", "message"):
            val = summary.get(key)
            if val not in (None, "", {}, []):
                parts.append(f"{key}={val}")
        return sanitize_text(" · ".join(parts), max_len=900)

    def send(self, batch_id: str, summary: dict):
        text = self._build_message(batch_id, summary)
        body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        for attempt in range(1, self.max_attempts + 1):
            try:
                status, resp = self.transport("POST", self.destination, headers,
                                              body, self.timeout)
            except Exception as e:                # transporte: reintenta si puede
                if attempt < self.max_attempts:
                    self._sleep(min(30.0, 2.0 ** attempt))
                    continue
                raise NotificationError(
                    sanitize_text(f"transporte de alerta falló: {type(e).__name__}: {e}")) from None
            if 200 <= int(status) < 300:
                return True
            raise NotificationError(
                f"webhook respondió HTTP {int(status)}: {sanitize_text(resp)[:200]}")
        raise NotificationError("alerta no enviada")


class AlertDispatcher:
    """Envía alertas; si el webhook falla, las ENCOLA (no reejecuta medición/DB)."""

    def __init__(self, notifier=None, outbox=None):
        self.notifier = notifier
        self.outbox = outbox

    def dispatch(self, event: str, batch_id: str = "", **summary) -> dict:
        payload = {"event": event, "batch_id": batch_id}
        payload.update(summary)
        if self.notifier is None:
            return {"sent": False, "queued": False, "skipped": "sin notificador"}
        try:
            self.notifier.send(batch_id, payload)
            return {"sent": True, "queued": False}
        except Exception as e:
            err = sanitize_text(str(e))
            if self.outbox is not None:
                self.outbox.enqueue(payload)
                return {"sent": False, "queued": True, "error": err}
            return {"sent": False, "queued": False, "error": err}
