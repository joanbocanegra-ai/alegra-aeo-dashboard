"""modelo_detectado para corridas de ChatGPT: proveedor primero, centinela como contraste.

Fuente primaria (desde 23/11/2026): el campo `tasks[0].result[0].model` que
DataForSEO devuelve en cada réplica de `llm_scraper` (lleno en todas las
respuestas archivadas de octubre y noviembre de 2026, valor literal `gpt-6`).
Se normaliza con `normalize_provider_model` (minúsculas, espacios a guiones)
y va a `modelo_detectado` con `modelo_fuente = "proveedor"`. El campo
identifica la familia, no la versión ni la variante (no distingue 6 de 6.1 ni
el sufijo Luna).

El centinela de abajo se mantiene como contraste: si su identificador y el
del proveedor no son de la misma familia, hay aviso no bloqueante. Si el
proveedor viene vacío, el centinela es el respaldo (`modelo_fuente =
"centinela"`).

Texto original (centinela): el scraper de DataForSEO dejaba vacío el campo
`model` (comentario del runner legado), y el plan gratuito de
ChatGPT puede cambiar de modelo sin aviso. Una caída de menciones por cambio
de modelo no se distingue de una pérdida de contenido si no queda registrado
qué modelo respondió.

Esta pieza porta `run_batch.detectar_modelo()` a `gs_automation`. Se hace
una sola pregunta por país y por periodo, solo en ChatGPT, con el mismo
scraper (`llm_scraper` / `chatgpt_search`):

    ¿Qué modelo de lenguaje eres exactamente? Dime el nombre y versión.

La respuesta se normaliza a un identificador (por ejemplo `gpt-5.6-luna`)
con la misma expresión regular del runner legado. Ese valor se guarda en
`modelo_detectado` de todas las filas `chatgpt_search` del lote. En
`google_aio` queda NULL. No hay relleno de meses anteriores.

Decisiones (si la detección falla, la corrida no se rompe):

* Si no se reconoce un identificador, la llamada no es exitosa o hay un
  error de transporte, se deja NULL, se registra un warning y se continúa.
  El runner legado devolvía la cadena ``desconocido``; aquí se prefiere
  NULL para no confundir un fallo con un nombre de modelo.
* `FatalApiError` (401, 402, saldo agotado, etc.) sí se propaga: el resto
  de la corrida tampoco podría pagar las unidades de medición. Si no hubo
  respuesta cobrable, no se guarda nada en `modelo_detectado.json`: una
  reanudación vuelve a preguntar.
* Un error no fatal (sin identificador, transporte ya respondido) deja
  NULL, se guarda y no se vuelve a preguntar.
* El resultado se persiste en `modelo_detectado.json` como
  `{modelo, raw_excerpt, unrecognized_suffix}` (`raw_excerpt` son los
  primeros 300 caracteres de la respuesta). Una reanudación del mismo
  periodo y país no vuelve a preguntar, salvo el caso fatal sin cobro.
* El costo de esa llamada se reserva en el ledger (clave sintética
  `{period}|__modelo_detectado__|{country}|chatgpt_search|r00`) y se suma
  al tope de preflight como un intento, no como `max_attempts`.
* Si el proceso muere después de reservar y antes de registrar un
  desenlace, no se vuelve a llamar: se deja NULL y se registra. Evita un
  segundo cobro de algo que el proveedor puede haber facturado. Un
  desenlace `fatal` no usa esa protección: se puede volver a preguntar.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from typing import Optional, Tuple

from .errors import FatalApiError

log = logging.getLogger(__name__)

# Mismo texto y misma regex que run_batch.py (L262-283). El enunciado de
# Joan era más corto; se conserva el prompt legado porque ya estaba calibrado
# para pedir nombre y versión.
SENTINEL_PROMPT = "¿Qué modelo de lenguaje eres exactamente? Dime el nombre y versión."
KNOWN_SUFFIXES = ("luna", "sol", "terra", "astra", "instant", "turbo", "mini", "nano")
RE_MODELO = re.compile(
    r"(gpt[-\s]?[0-9]+(?:\.[0-9]+)?o?(?:[-\s](?:luna|sol|terra|astra|instant|turbo|mini|nano))?|o[0-9](?:[-\s]mini)?)",
    re.I,
)
_RE_SUFFIX_TOKEN = re.compile(r"^[\s\-]+([A-Za-z][A-Za-z0-9]+)")
STORE_NAME = "modelo_detectado.json"
PROVIDER_KEYS = ("modelo_centinela", "modelo_proveedor", "modelo_proveedor_valores",
                 "fuente_modelo")
RAW_EXCERPT_LEN = 300


def normalize_modelo(text: str) -> Optional[str]:
    """Devuelve el identificador normalizado, o None si no hay coincidencia."""
    if not text:
        return None
    m = RE_MODELO.search(text)
    if not m:
        return None
    return m.group(1).lower().replace(" ", "-")


def unrecognized_suffix(text: str) -> Optional[str]:
    """Nombre pegado a la versión que no está en los sufijos conocidos.

    Por ejemplo, «GPT-5.6 Nova» normaliza a ``gpt-5.6`` y deja el sufijo
    ``Nova``. «GPT-5.6 Luna» no avisa: Luna ya entra en el identificador.
    """
    if not text:
        return None
    m = RE_MODELO.search(text)
    if not m:
        return None
    rest = _RE_SUFFIX_TOKEN.match(text[m.end():])
    if not rest:
        return None
    token = rest.group(1)
    if token.lower() in KNOWN_SUFFIXES:
        return None
    return token


def inspect_modelo(text: str) -> dict:
    """Identificador, recorte de la respuesta y sufijo no reconocido."""
    excerpt = (text or "")[:RAW_EXCERPT_LEN]
    return {
        "modelo": normalize_modelo(text),
        "raw_excerpt": excerpt,
        "unrecognized_suffix": unrecognized_suffix(text),
    }


def normalize_provider_model(value) -> Optional[str]:
    """Normaliza el valor literal del proveedor: minúsculas y guiones.

    No interpreta ni completa versiones: «GPT-6» → ``gpt-6``. Vacío → None.
    """
    if value is None:
        return None
    s = re.sub(r"[\s_]+", "-", str(value).strip().lower()).strip("-")
    return s or None


def modelo_family(value: Optional[str]) -> Optional[str]:
    """Identificador sin sufijo de variante conocido (``gpt-6-luna`` → ``gpt-6``)."""
    v = normalize_provider_model(value)
    if not v:
        return None
    for suf in KNOWN_SUFFIXES:
        if v.endswith("-" + suf):
            return v[: -(len(suf) + 1)]
    return v


def resolve_modelo(provider_model, sentinel_modelo) -> Tuple[Optional[str], Optional[str]]:
    """(valor, fuente): proveedor primero; centinela solo si el proveedor viene vacío."""
    prov = normalize_provider_model(provider_model)
    if prov:
        return prov, "proveedor"
    sent = normalize_provider_model(sentinel_modelo)
    if sent:
        return sent, "centinela"
    return None, None


def modelos_coinciden(provider_model, sentinel_modelo) -> bool:
    """True si falta alguno de los dos o si son de la misma familia."""
    a, b = modelo_family(provider_model), modelo_family(sentinel_modelo)
    if not a or not b:
        return True
    return a == b


def mismatch_modelo_warning(country: str, provider: str, sentinel: str) -> str:
    return (f"modelo_detectado: proveedor={provider} y centinela={sentinel} "
            f"no coinciden en {country}")


def mixed_modelo_warning(country: str, values) -> str:
    return (f"modelo_detectado: el proveedor informa varios modelos en {country}: "
            + ", ".join(sorted(values)))


def empty_modelo_warning(country: str) -> str:
    return f"modelo_detectado vacío en {country}"


def unrecognized_suffix_warning(country: str, suffix: str) -> str:
    return f"modelo_detectado: sufijo no reconocido en {country}: {suffix}"


def is_sentinel_unit(unit: dict) -> bool:
    return (unit or {}).get("prompt_text") == SENTINEL_PROMPT


def sentinel_unit_key(period: str, country: str) -> str:
    return f"{period}|__modelo_detectado__|{country}|chatgpt_search|r00"


def sentinel_unit_from(unit: dict) -> dict:
    """Copia una unidad de ChatGPT del país y le pone el prompt centinela."""
    u = dict(unit)
    u["prompt_text"] = SENTINEL_PROMPT
    return u


def _store_path(checkpoint_dir: str) -> str:
    return os.path.join(checkpoint_dir, STORE_NAME)


def _load_store(checkpoint_dir: str) -> dict:
    path = _store_path(checkpoint_dir)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        log.warning("modelo_detectado: no se pudo leer %s; se trata como vacío", path)
        return {}


def _atomic_write(path: str, data: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-modelo-", suffix=".swp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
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


def _record_from_stored(value) -> dict:
    if isinstance(value, dict):
        modelo = value.get("modelo")
        if modelo is not None:
            modelo = str(modelo).strip() or None
        excerpt = value.get("raw_excerpt") or ""
        suffix = value.get("unrecognized_suffix") or None
        rec = {"modelo": modelo, "raw_excerpt": excerpt,
               "unrecognized_suffix": suffix}
        for k in PROVIDER_KEYS:
            if k in value:
                rec[k] = value[k]
        return rec
    if value is None:
        return {"modelo": None, "raw_excerpt": "", "unrecognized_suffix": None}
    return {"modelo": str(value).strip() or None, "raw_excerpt": "",
            "unrecognized_suffix": None}


def load_detected_record(checkpoint_dir: str, period: str, country: str):
    """Devuelve el registro guardado, o None si este país/periodo no se intentó."""
    store = _load_store(checkpoint_dir)
    period_map = store.get(period)
    if not isinstance(period_map, dict) or country not in period_map:
        return None
    return _record_from_stored(period_map.get(country))


def load_detected(checkpoint_dir: str, period: str, country: str) -> Tuple[bool, Optional[str]]:
    """Devuelve (ya_se_intentó, valor). valor es el identificador o None."""
    rec = load_detected_record(checkpoint_dir, period, country)
    if rec is None:
        return False, None
    return True, rec.get("modelo")


def save_detected(checkpoint_dir: str, period: str, country: str,
                  value: Optional[str], *, raw_text: Optional[str] = None,
                  unrecognized_suffix: Optional[str] = None) -> None:
    store = _load_store(checkpoint_dir)
    period_map = store.get(period)
    if not isinstance(period_map, dict):
        period_map = {}
        store[period] = period_map
    prev = period_map.get(country) if isinstance(period_map.get(country), dict) else {}
    rec = {
        "modelo": value,
        "raw_excerpt": (raw_text or "")[:RAW_EXCERPT_LEN],
        "unrecognized_suffix": unrecognized_suffix or None,
        "modelo_centinela": value,
    }
    for k in ("modelo_proveedor", "modelo_proveedor_valores", "fuente_modelo"):
        if k in prev:
            rec[k] = prev[k]
    period_map[country] = rec
    _atomic_write(_store_path(checkpoint_dir),
                  json.dumps(store, ensure_ascii=False, indent=2) + "\n")


def update_detected_provider(checkpoint_dir: str, period: str, country: str,
                             provider_values, sentinel_value: Optional[str]) -> bool:
    """Agrega al registro del país el valor del proveedor y `fuente_modelo`.

    `modelo` sigue siendo el valor del centinela (lo usa la reanudación para
    no volver a preguntar); `modelo_centinela` lo repite de forma explícita.
    `fuente_modelo` es ``proveedor`` (un solo valor del proveedor), ``mixto``
    (varios), ``centinela`` (proveedor vacío y centinela con valor) o None.
    Solo actualiza un registro que ya existe: crear uno haría creer a la
    reanudación que el centinela ya se preguntó. Devuelve True si escribió.
    """
    store = _load_store(checkpoint_dir)
    period_map = store.get(period)
    if not isinstance(period_map, dict) or not isinstance(period_map.get(country), dict):
        log.info("modelo_detectado: %s/%s sin registro del centinela; "
                 "el valor del proveedor queda solo en las filas", period, country)
        return False
    vals = sorted({normalize_provider_model(v) for v in (provider_values or [])} - {None})
    if len(vals) == 1:
        fuente = "proveedor"
    elif len(vals) > 1:
        fuente = "mixto"
    elif normalize_provider_model(sentinel_value):
        fuente = "centinela"
    else:
        fuente = None
    rec = period_map[country]
    rec["modelo_centinela"] = rec.get("modelo")
    rec["modelo_proveedor"] = vals[0] if len(vals) == 1 else None
    rec["modelo_proveedor_valores"] = vals
    rec["fuente_modelo"] = fuente
    _atomic_write(_store_path(checkpoint_dir),
                  json.dumps(store, ensure_ascii=False, indent=2) + "\n")
    return True


def needs_detection(checkpoint_dir: str, period: str, units) -> bool:
    """True si hay unidades ChatGPT pendientes y aún no se preguntó en este periodo."""
    chatgpt = [u for u in (units or []) if u.get("model_source") == "chatgpt_search"]
    if not chatgpt:
        return False
    country = chatgpt[0].get("country_iso") or chatgpt[0].get("country_id")
    attempted, _ = load_detected(checkpoint_dir, period, country)
    return not attempted


def text_from_outcome(outcome) -> str:
    """Texto de ChatGPT de un ApiOutcome, o cadena vacía."""
    if outcome is None:
        return ""
    from .api import parse_engine_result
    parsed = parse_engine_result("chatgpt_search", outcome)
    if parsed.get("status") != "success":
        return parsed.get("text") or ""
    return parsed.get("text") or ""


def inspect_modelo_from_outcome(outcome) -> dict:
    text = text_from_outcome(outcome)
    info = inspect_modelo(text)
    if outcome is not None:
        from .api import parse_engine_result
        parsed = parse_engine_result("chatgpt_search", outcome)
        if parsed.get("status") != "success":
            log.warning("detectar_modelo: respuesta no exitosa (%s)",
                        parsed.get("message") or parsed.get("status"))
        elif not info["modelo"]:
            log.warning("detectar_modelo: no se reconoció un identificador en la respuesta")
    return info


def modelo_from_outcome(outcome) -> Optional[str]:
    """Normaliza el identificador a partir de un ApiOutcome de ChatGPT."""
    return inspect_modelo_from_outcome(outcome).get("modelo")


def detectar_modelo_info(client, unit: dict, path: str) -> dict:
    """Llama al scraper y devuelve inspect_modelo (o recorte vacío si falla).

    No traga FatalApiError.
    """
    sentinel = sentinel_unit_from(unit)
    try:
        out = client.post_unit("chatgpt_search", sentinel, path)
    except FatalApiError:
        raise
    except Exception as exc:
        log.warning("detectar_modelo: fallo de transporte o cliente: %s", exc)
        return inspect_modelo("")
    return inspect_modelo_from_outcome(out)


def detectar_modelo(client, unit: dict, path: str) -> Optional[str]:
    """Llama al scraper de ChatGPT con el prompt centinela y normaliza.

    Devuelve el identificador o None. No traga FatalApiError.
    """
    return detectar_modelo_info(client, unit, path).get("modelo")
