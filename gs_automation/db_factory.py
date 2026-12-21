"""Selección de backend de DB: ``GS_DB_BACKEND=postgres`` (defecto) | ``rest``.

* postgres → PostgresDbClient(DATABASE_URL) — comportamiento original intacto.
* rest     → RestDbClient(SUPABASE_URL, SUPABASE_SERVICE_KEY) por HTTPS.
"""
from __future__ import annotations

import os

from .creds import CredentialError

DEFAULT_SUPABASE_URL = "https://wuzsggiclxumrwuxmflw.supabase.co"


def backend_name(environ=None) -> str:
    env = os.environ if environ is None else environ
    b = (env.get("GS_DB_BACKEND") or "postgres").strip().lower()
    if b not in ("postgres", "rest"):
        raise CredentialError(f"GS_DB_BACKEND inválido: {b!r} (usa 'postgres' o 'rest')")
    return b


def required_credential_keys(environ=None):
    if backend_name(environ) == "rest":
        return ("DATAFORSEO_LOGIN", "DATAFORSEO_PASSWORD")
    return ("DATAFORSEO_LOGIN", "DATAFORSEO_PASSWORD", "DATABASE_URL")


def make_db_client(creds: dict, project_dir: str, dashboard_verifier=None, environ=None):
    env = os.environ if environ is None else environ
    if backend_name(env) == "rest":
        key = env.get("SUPABASE_SERVICE_KEY")
        if not key:
            raise CredentialError("GS_DB_BACKEND=rest requiere SUPABASE_SERVICE_KEY en el entorno")
        url = env.get("SUPABASE_URL") or DEFAULT_SUPABASE_URL
        from .db_rest import RestDbClient
        return RestDbClient(url, key, project_dir=project_dir,
                            dashboard_verifier=dashboard_verifier,
                            dry_run=(env.get("GS_DB_DRY_RUN", "") == "1"))
    from .db import PostgresDbClient
    return PostgresDbClient(creds["DATABASE_URL"], project_dir=project_dir,
                            dashboard_verifier=dashboard_verifier)
