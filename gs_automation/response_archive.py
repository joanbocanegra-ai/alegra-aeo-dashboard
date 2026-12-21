"""Archivo durable y local de respuestas crudas del proveedor.

Objetivo: conservar el CUERPO CRUDO de cada respuesta del proveedor (incluido
JSON malformado) para auditoría y reproceso, sin filtrar credenciales y sin
depender de la red ni del estado de producción. Este módulo NO habla con la red
ni lee estado de producción: sólo escribe/lee dentro del directorio que se le
inyecta.

Garantías:
  * Escrituras ATÓMICAS y durables (temp + ``os.replace`` + ``fsync``).
  * Claves de unidad HASHEADAS (SHA-256) → imposible salir del directorio por
    ``unit_key`` (sin path traversal).
  * Validación fail-closed de periodo ``YYYY-MM``, intento > 0, país y motor.
  * Reescritura EXACTA idempotente; mismo intento con contenido distinto →
    conflicto (nunca se pisa un archivo existente).
  * Sólo metadatos BLANQUEADOS (whitelist) — jamás cabeceras de request ni
    metadatos arbitrarios.
  * Fail-closed ante fallo de I/O, digest de archivo no coincidente o
    documento corrupto.

Redacción: se sustituyen fragmentos ``Basic``/``Bearer``, cabeceras
``Authorization`` y VALORES de campos JSON sensibles. NO se tocan URLs de
cita ni campos numéricos de precio.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone

_SCHEMA = "gs.response_archive/v1"

# ── Redacción de credenciales ─────────────────────────────────────────────────
# 1) Esquemas de auth con blob: "Basic <blob>" / "Bearer <blob>".
_AUTH_SCHEME_RE = re.compile(r"(?i)\b(basic|bearer)\s+[A-Za-z0-9+/=_\-\.]{4,}")
# 2) Cabecera completa: "Authorization: <algo>".
_AUTH_HEADER_RE = re.compile(r"(?i)\bauthorization\b\s*:\s*\S+")
# 3) Valores de campos JSON sensibles (se sustituye el VALOR, no la clave).
#    NO incluye url/link/source/price/cost → las citas y los precios intactos.
_SENSITIVE_KEYS = (
    "password", "passwd", "pwd", "secret", "client_secret", "token",
    "access_token", "refresh_token", "id_token", "api_key", "apikey",
    "api-key", "x-api-key", "authorization", "auth", "credential",
    "credentials", "private_key", "session", "session_id", "cookie",
    "set-cookie",
)
_SENSITIVE_JSON_RE = re.compile(
    r'"(?P<key>' + "|".join(sorted(_SENSITIVE_KEYS, key=len, reverse=True)) + r')"'
    r"(?P<sep>\s*:\s*)", re.IGNORECASE
)
_REDACTED = "<redacted>"

# Metadatos de recibo permitidos (whitelist). Sólo escalares.
_RECEIPT_WHITELIST = frozenset({
    "provider_task_id", "task_id", "id", "endpoint", "path", "http_code",
    "status_code", "top_status_code", "top_status_message",
    "task_status_code", "task_status_message", "status_message", "cost",
    "reported_cost_usd", "attempt",
})
_RECEIPT_STR_MAX = 300

# Campos que definen la IDENTIDAD DE CONTENIDO de un documento archivado
# (excluye ``received_at`` para que una reescritura exacta sea idempotente).
_CONTENT_FIELDS = (
    "schema", "period", "unit_key", "attempt", "country", "engine",
    "extractor_version", "receipt", "redacted", "body", "body_sha256",
)

# ── Validación de identidad ───────────────────────────────────────────────────
_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_COUNTRY_RE = re.compile(r"^[A-Za-z]{2,3}$")
_ENGINE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class ResponseArchiveError(Exception):
    """Base de errores del archivo de respuestas."""


class ArchiveValidationError(ResponseArchiveError, ValueError):
    """Entrada inválida (periodo/intento/país/motor/texto)."""


class ArchiveIOError(ResponseArchiveError):
    """Fallo de E/S al escribir o leer el archivo."""


class ArchiveConflictError(ResponseArchiveError):
    """Intento de pisar un intento ya archivado con contenido distinto."""


class ArchiveCorruptError(ResponseArchiveError):
    """Documento archivado ilegible o con digest no coincidente."""


# ── Utilidades ────────────────────────────────────────────────────────────────

def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _redact_auth(text: str) -> str:
    """Sustituye fragmentos de auth (Basic/Bearer y cabecera Authorization)."""
    text = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} {_REDACTED}", text)
    text = _AUTH_HEADER_RE.sub(f"Authorization {_REDACTED}", text)
    return text


def redact_body(text: str) -> tuple:
    """Devuelve ``(texto_redactado, hubo_redaccion)``.

    Conserva la estructura y el resto del texto byte a byte; sólo sustituye
    VALORES de campos JSON sensibles y fragmentos de auth. Las URLs de cita y
    los campos numéricos de precio NUNCA se tocan.
    """
    out = _redact_auth(text)
    chunks = []
    cursor = 0
    decoder = json.JSONDecoder()
    for match in _SENSITIVE_JSON_RE.finditer(out):
        if match.start() < cursor:
            continue  # Already inside a redacted parent object/array.
        value_start = match.end()
        try:
            _, value_end = decoder.raw_decode(out, value_start)
        except (ValueError, RecursionError):
            # A malformed sensitive value has no trustworthy end boundary.
            # Redact the remainder rather than leak siblings or string tails.
            value_end = len(out)
        chunks.extend((out[cursor:value_start], json.dumps(_REDACTED)))
        cursor = value_end
    chunks.append(out[cursor:])
    out = ''.join(chunks)
    return out, out != text


def _safe_receipt_value(value):
    """Escalar permitido o None si no es un metadato seguro."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        redacted, _ = redact_body(value)
        return redacted[:_RECEIPT_STR_MAX]
    return None


def _filter_receipt(receipt):
    """Sólo metadatos BLANQUEADOS y escalares; descarta lo demás."""
    if receipt is None:
        return None
    if not isinstance(receipt, dict):
        raise ArchiveValidationError("receipt debe ser un objeto (dict)")
    out = {}
    for key in sorted(_RECEIPT_WHITELIST):
        if key in receipt:
            out[key] = _safe_receipt_value(receipt[key])
    return out


def _content_sha256(doc: dict) -> str:
    """Huella determinista del CONTENIDO (excluye ``received_at``).

    Permite distinguir reescritura EXACTA (idempotente) de un CONFLICTO real
    en el mismo intento.
    """
    canon = {k: doc.get(k) for k in _CONTENT_FIELDS}
    payload = json.dumps(canon, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return _sha256_hex(payload)


def _fsync_dir(directory: str) -> None:
    """fsync del directorio para durabilidad del rename (POSIX)."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except (OSError, AttributeError):
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_bytes(path: str, data: bytes) -> None:
    """Escribe ``data`` en ``path`` de forma atómica y durable (o falla)."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".swp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    _fsync_dir(directory)


def _require_str(value, field: str, *, max_len: int = 4000) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ArchiveValidationError(f"{field} debe ser un string no vacío")
    if len(value) > max_len:
        raise ArchiveValidationError(f"{field} excede {max_len} caracteres")
    return value


def _validate_period(period: str) -> str:
    from .periods import is_valid_period
    if not isinstance(period, str) or not is_valid_period(period):
        raise ArchiveValidationError(
            f"period inválido: {period!r} (se espera YYYY-MM o YYYY-Www)")
    return period


def _validate_attempt(attempt) -> int:
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise ArchiveValidationError(
            f"attempt debe ser un entero positivo: {attempt!r}")
    return attempt


def _validate_country(country: str) -> str:
    if not isinstance(country, str) or not _COUNTRY_RE.match(country):
        raise ArchiveValidationError(f"country inválido: {country!r}")
    return country.upper()


def _validate_engine(engine: str) -> str:
    if not isinstance(engine, str) or not _ENGINE_RE.match(engine):
        raise ArchiveValidationError(f"engine inválido: {engine!r}")
    return engine


# ── Clase principal ───────────────────────────────────────────────────────────

class ResponseArchive:
    """Archivo durable de respuestas; sólo escribe dentro de ``directory``."""

    def __init__(self, directory):
        if not isinstance(directory, str) or not directory.strip():
            raise ArchiveValidationError("directory debe ser un string no vacío")
        self.directory = os.path.abspath(directory)
        os.makedirs(self.directory, exist_ok=True)

    # ── rutas (seguras) ───────────────────────────────────────────────────
    def _unit_hash(self, unit_key: str) -> str:
        return _sha256_hex(unit_key.encode("utf-8"))

    def _relative_path(self, period: str, unit_key: str, attempt: int) -> str:
        uh = self._unit_hash(unit_key)
        return f"{period}/{uh}/{attempt:04d}.json"

    def _resolve(self, relative_path: str) -> str:
        """Resuelve una ruta relativa garantizando que quede dentro del base."""
        if not isinstance(relative_path, str) or not relative_path:
            raise ArchiveValidationError("path de referencia inválido")
        candidate = os.path.abspath(os.path.join(self.directory, relative_path))
        base = os.path.abspath(self.directory)
        if candidate != base and not candidate.startswith(base + os.sep):
            raise ArchiveValidationError(
                f"path fuera del directorio del archivo: {relative_path!r}")
        return candidate

    # ── escritura ─────────────────────────────────────────────────────────
    def write(self, period, unit_key, attempt, *, country, engine,
              response_text, receipt=None, extractor_version=None) -> dict:
        period = _validate_period(period)
        unit_key = _require_str(unit_key, "unit_key")
        attempt = _validate_attempt(attempt)
        country = _validate_country(country)
        engine = _validate_engine(engine)
        if not isinstance(response_text, str):
            raise ArchiveValidationError("response_text debe ser un string")
        if extractor_version is not None:
            extractor_version = _require_str(
                extractor_version, "extractor_version", max_len=64)
        receipt = _filter_receipt(receipt)

        body, redacted = redact_body(response_text)

        doc = {
            "schema": _SCHEMA,
            "period": period,
            "unit_key": unit_key,
            "unit_key_hash": self._unit_hash(unit_key),
            "attempt": attempt,
            "country": country,
            "engine": engine,
            "extractor_version": extractor_version,
            "receipt": receipt,
            "received_at": datetime.now(timezone.utc).isoformat(),
            "redacted": redacted,
            "body": body,
            "body_sha256": _sha256_hex(body.encode("utf-8")),
            "body_length": len(body),
        }
        doc["content_sha256"] = _content_sha256(doc)

        relative = self._relative_path(period, unit_key, attempt)
        absolute = self._resolve(relative)

        # Idempotencia / conflicto: nunca se pisa un intento ya archivado.
        existing = self._read_existing(absolute)
        if existing is not None:
            existing_raw, existing_doc = existing
            if existing_doc.get("content_sha256") != doc["content_sha256"]:
                raise ArchiveConflictError(
                    f"el intento {attempt} de {relative!r} ya está archivado con "
                    f"contenido distinto — reescritura rechazada")
            return self._reference(relative, existing_raw, existing_doc)

        raw = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            _atomic_write_bytes(absolute, raw)
        except OSError as e:
            raise ArchiveIOError(
                f"no se pudo escribir el archivo de respuesta: {type(e).__name__}") from e
        return self._reference(relative, raw, doc)

    @staticmethod
    def _reference(relative: str, raw: bytes, doc: dict) -> dict:
        return {
            "path": relative,
            "sha256": _sha256_hex(raw),
            "redacted": bool(doc.get("redacted")),
            "period": doc.get("period"),
            "unit_key": doc.get("unit_key"),
            "attempt": doc.get("attempt"),
        }

    @staticmethod
    def _read_existing(absolute: str):
        """Lee un documento ya archivado (``None`` si no existe). Fail-closed."""
        if not os.path.isfile(absolute):
            return None
        try:
            with open(absolute, "rb") as f:
                raw = f.read()
        except OSError as e:
            raise ArchiveIOError(
                f"no se pudo leer el archivo existente: {type(e).__name__}") from e
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise ArchiveCorruptError(
                f"documento existente corrupto: {absolute!r}") from e
        if not isinstance(doc, dict):
            raise ArchiveCorruptError(f"documento existente corrupto: {absolute!r}")
        body = doc.get("body")
        if not isinstance(body, str) or _sha256_hex(body.encode("utf-8")) != doc.get("body_sha256"):
            raise ArchiveCorruptError(f"cuerpo corrupto en archivo existente: {absolute!r}")
        if doc.get("content_sha256") != _content_sha256(doc):
            raise ArchiveCorruptError(f"huella de contenido inválida: {absolute!r}")
        return raw, doc

    # ── lectura ───────────────────────────────────────────────────────────
    def load(self, reference) -> dict:
        if not isinstance(reference, dict):
            raise ArchiveValidationError("reference debe ser un dict")
        absolute = self._resolve(reference.get("path"))
        try:
            with open(absolute, "rb") as f:
                raw = f.read()
        except FileNotFoundError as e:
            raise ArchiveIOError(f"archivo de respuesta ausente: {reference.get('path')!r}") from e
        except OSError as e:
            raise ArchiveIOError(
                f"no se pudo leer el archivo de respuesta: {type(e).__name__}") from e

        expected = reference.get("sha256")
        if not isinstance(expected, str) or _sha256_hex(raw) != expected:
            raise ArchiveCorruptError(
                f"digest no coincide para {reference.get('path')!r}")

        try:
            doc = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise ArchiveCorruptError(
                f"documento corrupto en {reference.get('path')!r}") from e
        if not isinstance(doc, dict):
            raise ArchiveCorruptError(
                f"documento corrupto en {reference.get('path')!r}")

        body = doc.get("body")
        if not isinstance(body, str) or _sha256_hex(body.encode("utf-8")) != doc.get("body_sha256"):
            raise ArchiveCorruptError(
                f"cuerpo corrupto en {reference.get('path')!r}")
        if doc.get("content_sha256") != _content_sha256(doc):
            raise ArchiveCorruptError(
                f"huella de contenido inválida en {reference.get('path')!r}")
        return doc
