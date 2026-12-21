#!/usr/bin/env python3
"""CLI del orquestador SECUENCIAL (MX→CO→DO→CR) — seguro por defecto.

  * Sin flags: CHECK-ONLY (sin red, sin escrituras).
  * `--prepare`: GET gratuito de saldo/precios + reconciliación (sin escrituras).
  * `--run`    : EJECUTA la ruta PAGADA secuencial (requiere autorización).
  * `--flush-outbox`: reintenta alertas pendientes SIN medir ni publicar.

Este CLI NO se invoca en la fase de validación (no se autoriza gasto). La ruta
`--run` existe, es explícita y fail-closed, pero no se ejecuta aquí.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from .config import ConfigError, load_config_dict
from .monthly_catalog import resolve_document
from .catalog_snapshot import CatalogSnapshotError
from .creds import CredentialError, load_credentials
from .errors import FatalApiError
from .notify import GoogleChatNotifier, NotificationError
from .outbox import Outbox
from .preflight import PreflightError
from .sanitize import sanitize_text
from .sequential import SequentialError, SequentialOrchestrator, flush_outbox

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAID_WARNING = ("ATENCIÓN: --run EJECUTA CONSULTAS PAGADAS. Requiere autorización "
                "explícita; es secuencial y fail-closed.")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Golden Stack — orquestador secuencial (check-only por defecto)")
    p.add_argument("--config", default=os.path.join(
        PROJECT_DIR, "config", "golden_stack.monitor.json"))
    p.add_argument("--period", default=None,
                   help="YYYY-MM (mensual), YYYY-Www (semana ISO) o 'current-week' "
                        "(semana ISO actual, hora Colombia). Por defecto, el de la config o el mes actual")
    p.add_argument("--stop-after", choices=["MX", "CO", "DO", "CR"], default=None,
                   help="Detenerse tras este país; conserva el límite también al reanudar")
    p.add_argument('--resume-error-pause', default=None, metavar='PAUSE_ID',
                   help='Con --run: autorización única para reanudar una pausa; nuevo bloque acotado de intentos pendientes del motor, sin reiniciar gasto ni tope')
    p.add_argument("--creds-file", default=os.path.join(PROJECT_DIR, "set-credenciales.txt"))
    p.add_argument("--private-config", default=None,
                   help="JSON privado con credenciales (recomendado)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--check-only", action="store_true",
                   help="[DEFECTO] valida y reporta; sin red ni escrituras")
    g.add_argument("--prepare", action="store_true",
                   help="GET gratuito de saldo/precios (sin escrituras)")
    g.add_argument("--prepare-catalog", action="store_true",
                   help="Lee el Sheet y congela el catálogo mensual; sin APIs pagadas ni DB")
    g.add_argument("--run", action="store_true",
                   help="EJECUTA la ruta PAGADA secuencial (autorización requerida)")
    g.add_argument("--flush-outbox", action="store_true",
                   help="reintenta alertas pendientes (sin medir ni publicar)")
    p.set_defaults(check_only=False, prepare=False, run=False, flush_outbox=False)
    return p


def resolve_mode(args) -> str:
    """Modo EFECTIVO. Sin flags ⇒ 'check_only' (el más seguro)."""
    if getattr(args, "run", False):
        return "run"
    if getattr(args, "prepare_catalog", False):
        return "prepare_catalog"
    if getattr(args, "prepare", False):
        return "prepare"
    if getattr(args, "flush_outbox", False):
        return "flush"
    return "check_only"


def _build_notifier(cfg):
    if not cfg.notifications_enabled:
        return None
    url = cfg.resolve_webhook_url()
    if not url:
        raise NotificationError(
            "notifications.enabled=true pero no hay webhook_url utilizable")
    return GoogleChatNotifier(url, timeout=cfg.notify_timeout)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.resume_error_pause is not None and not args.run:
        print('ERROR: --resume-error-pause requiere --run y autorización de gasto', file=sys.stderr)
        return 2

    try:
        with open(args.config, encoding="utf-8-sig") as f:
            document = json.load(f)
        if args.period:
            document["period"] = args.period
        if not args.flush_outbox:
            document, catalog_info = resolve_document(document,
                allow_fetch=args.prepare_catalog or args.prepare or args.run)
            if args.prepare_catalog:
                if catalog_info is None:
                    raise ConfigError("Habilita catalog.source.enabled para preparar el catálogo mensual")
                print(json.dumps(catalog_info, ensure_ascii=False, indent=2))
                return 0
        cfg = load_config_dict(document)
    except (ConfigError, CatalogSnapshotError, OSError, ValueError) as e:
        print(f"ERROR de configuración: {e}", file=sys.stderr)
        return 2

    outbox = Outbox(os.path.join(cfg.checkpoint_dir, "outbox"))
    try:
        notifier = _build_notifier(cfg)
    except NotificationError as e:
        print(f"ERROR de notificación: {e}", file=sys.stderr)
        return 2

    if args.flush_outbox:
        print(json.dumps(flush_outbox(outbox, notifier), ensure_ascii=False, indent=2))
        return 0

    client = db = None
    if args.prepare or args.run:
        try:
            from .db_factory import required_credential_keys
            creds = load_credentials(env_file=args.creds_file,
                                     private_config=args.private_config,
                                     required=required_credential_keys())
        except CredentialError as e:
            print(f"ERROR de credenciales: {e}", file=sys.stderr)
            return 2
        from .api import DfsClient
        # La ORQUESTACIÓN controla los reintentos (ledger por intento): el cliente
        # interno va con max_attempts=1 para no facturar reintentos ocultos.
        client = DfsClient(creds["DATAFORSEO_LOGIN"], creds["DATAFORSEO_PASSWORD"],
                           cfg.base_url, timeout=(10, 180), max_attempts=1)
        from .db_factory import make_db_client
        from .dashboard_metrics import verify_live_dashboard
        try:
            # GS_DB_BACKEND=rest → Supabase PostgREST (HTTPS); defecto: psycopg2.
            db = make_db_client(creds, PROJECT_DIR, dashboard_verifier=verify_live_dashboard)
        except (CredentialError, ValueError) as e:
            print(f"ERROR de credenciales: {e}", file=sys.stderr)
            return 2

    orq = SequentialOrchestrator(cfg, client=client, db=db, notifier=notifier,
                                 outbox=outbox)

    try:
        if args.run:
            print(PAID_WARNING, file=sys.stderr)
            kwargs = {'stop_after_country':args.stop_after}
            if args.resume_error_pause is not None:
                kwargs['resume_error_pause'] = args.resume_error_pause
            result = orq.run(**kwargs)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 6 if result.get('halted') else 0
        if args.prepare:
            print(json.dumps(orq.prepare(), ensure_ascii=False, indent=2))
            return 0
        print(json.dumps(orq.check_only(), ensure_ascii=False, indent=2))
        return 0
    except FatalApiError as e:
        print(f"ABORTADO — error fatal DataForSEO: {e.dfs_error.summary()}", file=sys.stderr)
        return 3
    except PreflightError as e:
        print(f"ABORTADO — preflight: {sanitize_text(str(e))}", file=sys.stderr)
        return 5
    except (SequentialError, RuntimeError) as e:
        print(f"ABORTADO — {sanitize_text(str(e))}", file=sys.stderr)
        return 6


if __name__ == "__main__":
    raise SystemExit(main())
