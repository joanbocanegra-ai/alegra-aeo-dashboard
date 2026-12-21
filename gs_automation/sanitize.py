"""Saneado de texto para logs, errores y alertas.

Ninguna URL con secretos (``key``/``token``/``api_key``/...), credencial embebida
en la URL (``scheme://user:pass@host``) ni cabecera ``Authorization``/``Basic``/
``Bearer`` debe sobrevivir a este saneado. El host se conserva para dar contexto
operativo, pero los valores sensibles se sustituyen por ``<redacted>``.
"""

from __future__ import annotations

import re

_DEFAULT_MAX = 500

# Credenciales embebidas en la URL: scheme://user:pass@host -> scheme://<redacted>@host
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^\s/@]+@")
# Parámetros de query que suelen llevar secretos.
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:key|token|access_token|api_key|apikey|password|secret|sig|signature)=)[^&\s\"']+")
# Esquemas de auth con blob: "Basic <blob>" / "Bearer <blob>".
_AUTH_SCHEME = re.compile(r"(?i)\b(basic|bearer)\s+[A-Za-z0-9+/=_\-]{4,}")
# Cabecera de autorización completa: "Authorization: <lo-que-sea>".
_AUTH_HEADER = re.compile(r"(?i)\bauthorization\b\s*:\s*\S+")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_text(text, *, max_len: int = _DEFAULT_MAX) -> str:
    """Devuelve una versión segura para mostrar/registrar (nunca lanza)."""
    if text is None:
        return ""
    t = str(text)
    t = _AUTH_SCHEME.sub(r"\1 <redacted>", t)
    t = _AUTH_HEADER.sub("Authorization <redacted>", t)
    t = _URL_USERINFO.sub(r"\1<redacted>@", t)
    t = _QUERY_SECRET.sub(r"\1<redacted>", t)
    t = _CTRL.sub(" ", t)
    t = " ".join(t.replace("\r", " ").replace("\n", " ").replace("\t", " ").split())
    if max_len is not None and len(t) > max_len:
        t = t[: max(0, max_len - 1)] + "\u2026"
    return t
