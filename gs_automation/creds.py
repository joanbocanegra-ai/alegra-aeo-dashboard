"""Carga segura de credenciales — NUNCA ejecuta el contenido del archivo.

`set-credenciales.txt` es un .bat: ejecutarlo es innecesario y peligroso.
Aquí se parsean SOLO asignaciones exactas de las claves requeridas, con
precedencia: private_config (JSON) > env_file > entorno del proceso.

Los valores jamás se imprimen: usar `redact()` para logs.
"""

from __future__ import annotations

import json
import os
import re
from typing import Dict, Iterable, Optional

REQUIRED_KEYS = ("DATAFORSEO_LOGIN", "DATAFORSEO_PASSWORD", "DATABASE_URL")

# Coincide:  [set ]CLAVE = valor    (anclado a inicio de línea, sin echo/rem)
_ASSIGN_RE = re.compile(
    r'^\s*(?:set\s+)?(DATAFORSEO_LOGIN|DATAFORSEO_PASSWORD|DATABASE_URL)\s*=\s*(.*?)\s*$',
    re.IGNORECASE,
)
_NEGATIVE_PREFIX = re.compile(r'^\s*(rem|::|echo|#)', re.IGNORECASE)


class CredentialError(RuntimeError):
    pass


def redact(value: str) -> str:
    """Devuelve una versión segura para logs (nunca el valor completo)."""
    if not value:
        return "«vacío»"
    if len(value) <= 4:
        return "«redactado»"
    return value[:2] + "…" + value[-2:] + f" (len={len(value)})"


def _strip_quotes(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        v = v[1:-1]
    return v.strip()


def parse_env_file(path: str, required: Iterable[str] = REQUIRED_KEYS,
                   require_all: bool = False) -> Dict[str, str]:
    """Parsea asignaciones exactas de un archivo tipo .bat/.env. No lo ejecuta."""
    found: Dict[str, str] = {}
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if _NEGATIVE_PREFIX.match(line):
                continue
            m = _ASSIGN_RE.match(line)
            if not m:
                continue
            key = m.group(1).upper()
            val = _strip_quotes(m.group(2))
            if val:
                found[key] = val
    if require_all:
        missing = [k for k in required if k not in found]
        if missing:
            raise CredentialError(f"faltan credenciales requeridas: {', '.join(missing)}")
    return found


def load_credentials(env_file: Optional[str] = None,
                     private_config: Optional[str] = None,
                     required: Iterable[str] = REQUIRED_KEYS,
                     environ: Optional[dict] = None) -> Dict[str, str]:
    """Resuelve credenciales sin ejecutar nada y sin exponer valores.

    `private_config` es un JSON con las claves exactas (recomendado).
    """
    out: Dict[str, str] = {}
    env = os.environ if environ is None else environ

    # 1) entorno del proceso (menor precedencia)
    for k in required:
        if env.get(k):
            out[k] = env[k]

    # 2) archivo de asignaciones
    if env_file and os.path.isfile(env_file):
        out.update(parse_env_file(env_file, required=required))

    # 3) config privada JSON (mayor precedencia)
    if private_config and os.path.isfile(private_config):
        try:
            with open(private_config, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            raise CredentialError(f"no se pudo leer private_config: {e}")
        for k in required:
            if data.get(k):
                out[k] = str(data[k])

    missing = [k for k in required if not out.get(k)]
    if missing:
        raise CredentialError(
            "faltan credenciales: " + ", ".join(missing) +
            " (configura un private_config JSON o el archivo de asignaciones)")
    return out
