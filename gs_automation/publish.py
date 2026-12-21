"""Gate de publicación separado del batch.

Publicar es un paso distinto (nunca dentro del bucle de ejecución):
  1. Exigir cobertura terminal válida: estricta por defecto, o mínimo explícito
     por prompt/motor en publish_country (success o no_aio legítimo).
  2. Construir el conjunto COMPLETO de filas desde el checkpoint (no fragmentos).
  3. Cargar en una sola operación y verificar el batch EXACTO en la DB.
  4. Marcar el periodo como PUBLICADO (estado de DATOS).
  5. Enviar la alerta como efecto SECUNDARIO: si falla, se ENCOLA en el outbox
     y NO se recarga la DB — el estado de notificación es independiente.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from .batchid import is_valid_batch_id, make_batch_id
from .checkpoint import TERMINAL_OK, CheckpointStore
from .planner import unit_key
from .publication_quality import ensure_publication_quality
from .sanitize import sanitize_text

RAW_COLS = [
    "batch_id", "run_ts", "run_id", "replicate_id", "prompt_id", "country_id",
    "location_code", "product_category", "funnel_stage", "source_producto_raw",
    "prompt_text", "model_source", "status", "raw_response_text",
    "raw_citations_json", "outputFileId", "modelo_detectado",
]


class PublishGateError(RuntimeError):
    """Publicación bloqueada (incompleta, verificación fallida o alerta fallida)."""


class CountryPublishError(RuntimeError):
    """Publicación por país bloqueada (colisión, contenido ajeno o incompleta)."""


def _validate_operational_state(checkpoint, period, error_class):
    from .ledger import SpendLedger
    ledger = SpendLedger(checkpoint.dir)
    if ledger.cost_deviations(period):
        raise error_class('Desviación de costo sin revisar; no se publica (tampoco con force)')
    if ledger.evidence_failures(period):
        raise error_class('Archivo de respuesta fallido; recuperación requerida antes de publicar')


def _validate_archives(rows, checkpoint, period, error_class):
    from .response_archive import ResponseArchive, ResponseArchiveError
    archive = None
    for row in rows:
        reference = row.get('archive_reference')
        if not reference:
            continue  # Historical evidence is not fabricated retroactively.
        try:
            if archive is None:
                archive = ResponseArchive(os.path.join(checkpoint.dir, 'responses'))
            document = archive.load(reference)
            if (document.get('period') != period
                    or document.get('unit_key') != row.get('evidence_unit_key')
                    or document.get('country') != row['country_id']
                    or document.get('engine') != row['model_source']):
                raise error_class('Archivo de respuesta no corresponde a esta réplica/país/motor')
            from .api import parse_engine_result
            from .errors import classify_response
            receipt = document.get('receipt') or {}
            # Verificación de archivo, no de métricas: solo se comparan
            # status, texto y el conjunto de URLs con raw_citations_json.
            # parse_engine_result se llama SIN period a propósito. La exclusión
            # de envolturas cambia domain, no la URL, así que las citas
            # excluidas siguen en la lista y esta verificación no cambia.
            # Aquí no se escriben dominios ni se influye en lo publicado.
            original = parse_engine_result(row['model_source'],
                classify_response(receipt.get('http_code') or 200, document['body']))
            retained = json.loads(row.get('raw_citations_json') or '[]')
            original_citations = original.get('citations') or []
            original_urls = {c.get('url') for c in original_citations if isinstance(c, dict)}
            retained_urls = {c.get('url') for c in retained if isinstance(c, dict)}
            if (original.get('status') != row['status']
                    or original_urls != retained_urls
                    or len(original_citations) != len(retained)
                    or (not document.get('redacted')
                        and (original.get('text') or '') != row.get('raw_response_text', ''))):
                raise error_class('Contenido o fuentes difieren de la respuesta original archivada; no se publica')
        except (ResponseArchiveError, OSError, ValueError, TypeError) as exc:
            raise error_class('Archivo original ausente o corrupto; no se publica') from exc


def _validate_citation_quality(rows, error_class, period=None):
    """Reject source-shaped placeholders before any DB write, even with force."""
    from .aio_citations import extract_aio_citations
    for row in rows:
        try:
            citations = json.loads(row.get('raw_citations_json') or '[]')
        except (ValueError,TypeError) as exc:
            raise error_class('JSON de citas inválido; no se publica') from exc
        if not isinstance(citations,list):
            raise error_class('Las citas no son una lista; no se publica')
        usable = {c['url'] for c in extract_aio_citations({'references':citations}, period=period)}
        if any(not isinstance(c,dict) or c.get('url') not in usable for c in citations):
            raise error_class(f"{row.get('prompt_id')}/{row.get('model_source')}: "
                             'hay citas sin URL utilizable; no se publica')
        if row.get('model_source') == 'google_aio':
            explicit = extract_aio_citations({'markdown':row.get('raw_response_text','')}, period=period)
            if any(c['url'] not in usable for c in explicit):
                raise error_class(f"{row.get('prompt_id')}/google_aio: "
                                 'hay citas numeradas omitidas por el extractor; no se publica')


def default_batch_id(run_ts: Optional[datetime] = None) -> str:
    """Id de batch válido derivado de un INSTANTE real (UTC).

    NO se deriva del periodo ``YYYY-MM``: un id como ``202611T120000Z`` carece
    de día y `update_db.parse_batch_date` lo fecharía silenciosamente como hoy.
    """
    ts = run_ts or datetime.now(timezone.utc)
    bid = make_batch_id(ts)
    assert is_valid_batch_id(bid)                 # invariante defensivo
    return bid


def rows_from_checkpoint(manifest, checkpoint: CheckpointStore, period: str,
                         batch_id: str = "", country: str = None) -> Tuple[List[dict], List[str]]:
    """Devuelve (filas completas, claves faltantes). No publica nada.

    Si `country` está dado, sólo considera las unidades de ese país.
    """
    state = checkpoint.load(period)
    rows: List[dict] = []
    missing: List[str] = []

    for u in manifest.units:
        if country is not None and u["country_iso"] != country:
            continue
        k = unit_key(u)
        rec = state.get(k)
        if not rec or rec.get("status") not in TERMINAL_OK:
            missing.append(k)
            continue
        payload = rec.get("payload", {}) or {}
        if payload.get('prompt_revision') != u.get('prompt_revision'):
            raise ValueError('Prompt revision differs from effective manifest; no publication')
        if (u.get('prompt_revision') and
                payload.get('effective_prompt_text') != u.get('prompt_text')):
            raise ValueError('Revised response belongs to a different prompt text')
        is_ok = rec["status"] == "success"
        text = (payload.get("text") or "") if is_ok else ""
        cites = (payload.get("citations") or []) if is_ok else []
        rows.append({
            "batch_id": batch_id or payload.get("batch_id", ""),
            "run_ts": payload.get("run_ts", "") or (rec.get("run_ts") or ""),
            "run_id": f"{u['prompt_id']}-{u['model_source']}-{batch_id}-r{int(u['replicate_id']):02d}",
            "replicate_id": int(u["replicate_id"]),
            "prompt_id": u["prompt_id"],
            "country_id": u["country_iso"],
            "location_code": u.get("location_code", ""),
            "product_category": u.get("product_category", ""),
            "funnel_stage": u.get("funnel_stage", ""),
            "source_producto_raw": u.get("source_producto_raw", ""),
            "prompt_text": u.get("prompt_text", ""),
            "model_source": u["model_source"],
            "status": rec["status"],
            "raw_response_text": text,
            "raw_citations_json": json.dumps(cites, ensure_ascii=False),
            "outputFileId": "",
            "modelo_detectado": payload.get("modelo_detectado", ""),
            "modelo_unrecognized_suffix": payload.get("modelo_unrecognized_suffix", ""),
            "modelo_centinela": payload.get("modelo_centinela", ""),
            "modelo_fuente": payload.get("modelo_fuente", ""),
            "archive_reference": payload.get('archive_reference'),
            "provider_receipt": payload.get('receipt'),
            "extractor_version": payload.get('extractor_version'),
            "evidence_unit_key": k,
        })

    return rows, missing


def rows_for_country(manifest, checkpoint: CheckpointStore, period: str,
                     country: str, batch_id: str = "") -> Tuple[List[dict], List[str]]:
    """Filas del conjunto COMPLETO de un país (no fragmentos)."""
    return rows_from_checkpoint(manifest, checkpoint, period, batch_id,
                                country=(country or "").upper())



def _dispatch_alert(notifier, outbox, batch_id: str, summary: dict) -> dict:
    """Intenta la alerta; si falla, la ENCOLA y NO reejecuta nada (ni la DB).

    La alerta es un efecto SECUNDARIO: su fallo no revierte la publicación de
    datos ni obliga a recargar la DB. El reintento vive en el outbox.
    """
    if notifier is None:
        return {"sent": False, "queued": False, "skipped": "sin notificador"}
    try:
        notifier.send(batch_id, summary)
        return {"sent": True, "queued": False}
    except Exception as e:
        err = sanitize_text(str(e))
        if outbox is not None:
            outbox.enqueue(dict(summary, batch_id=batch_id))
            return {"sent": False, "queued": True, "error": err}
        return {"sent": False, "queued": False, "error": err}


# ── Refresco de analytics.mv_prompt_domain_consistency (efecto SECUNDARIO) ───
ANALYTICS_REFRESH_RPC = "gs_refresh_prompt_domain_consistency"
ANALYTICS_PENDING_FILE = "analytics_refresh_pending.json"
ANALYTICS_RESOLVED_FILE = "analytics_refresh_resolved.json"
DEFAULT_STATE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "state", "production")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _batch_measure(value):
    """Normaliza mv_batches/metricas_batches: entero (conteo) o lista de batch_id."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    if isinstance(value, (list, tuple, set)):
        return sorted({str(v) for v in value})
    return None


def _same_batches(mv, met) -> bool:
    if isinstance(mv, list) and isinstance(met, list):
        return mv == met
    a = len(mv) if isinstance(mv, list) else mv
    b = len(met) if isinstance(met, list) else met
    return a is not None and b is not None and a == b


def _write_json_atomic(path: str, payload: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def refresh_analytics(db, state_dir: Optional[str] = None, batch_id: Optional[str] = None,
                      *, dry_run: bool = False) -> dict:
    """Llama la RPC de refresco y verifica mv_batches == metricas_batches.

    NUNCA lanza: si la llamada falla o los batches no coinciden, NO se revierte
    la publicación; se escribe ``<state_dir>/analytics_refresh_pending.json``
    y el resultado viaja en la alerta. En dry-run se omite. Si había una marca
    pendiente y el refresco sale bien, se mueve a analytics_refresh_resolved.json.
    """
    state_dir = state_dir or DEFAULT_STATE_DIR
    pending_path = os.path.join(state_dir, ANALYTICS_PENDING_FILE)
    if dry_run or getattr(db, "dry_run", False):
        return {"status": "skipped", "reason": "dry_run"}
    rpc = getattr(db, "rpc", None)
    if rpc is None:                                  # fakes/clientes viejos: nada que refrescar
        return {"status": "skipped", "reason": "cliente sin rpc()"}
    mv = met = None
    try:
        res = rpc(ANALYTICS_REFRESH_RPC)
        if isinstance(res, list) and len(res) == 1:
            res = res[0]
        if isinstance(res, dict) and len(res) == 1 and isinstance(next(iter(res.values())), dict):
            res = next(iter(res.values()))          # {"gs_refresh_...": {...}}
        res = res if isinstance(res, dict) else {}
        mv = _batch_measure(res.get("mv_batches", res.get("batches")))
        met = _batch_measure(res.get("metricas_batches"))
        if met is None and getattr(db, "metricas_batches", None) is not None:
            met = _batch_measure(db.metricas_batches())
        if mv is None or met is None:
            raise RuntimeError("respuesta sin mv_batches/metricas_batches verificables")
        if not _same_batches(mv, met):
            raise RuntimeError("mv_batches distinto de metricas_batches")
    except Exception as exc:
        err = sanitize_text(f"{type(exc).__name__}: {exc}")
        marker = {"status": "pending", "timestamp": _now_iso(), "batch_id": batch_id,
                  "rpc": ANALYTICS_REFRESH_RPC, "error": err,
                  "mv_batches": mv, "metricas_batches": met}
        try:
            os.makedirs(state_dir, exist_ok=True)
            if os.path.exists(pending_path):
                with open(pending_path, encoding="utf-8") as fh:
                    old = json.load(fh)
                marker["first_pending_at"] = old.get("first_pending_at") or old.get("timestamp")
                marker["attempts"] = int(old.get("attempts") or 1) + 1
            else:
                marker["first_pending_at"] = marker["timestamp"]
                marker["attempts"] = 1
            _write_json_atomic(pending_path, marker)
            marker_written = True
        except Exception as wexc:                    # ni siquiera esto debe tumbar la publicación
            marker_written = False
            err += " | marca no escrita: " + sanitize_text(type(wexc).__name__)
        return {"status": "pending", "error": err, "mv_batches": mv, "metricas_batches": met,
                "marker": pending_path if marker_written else None}
    out = {"status": "ok", "mv_batches": mv, "metricas_batches": met}
    try:
        if os.path.exists(pending_path):
            with open(pending_path, encoding="utf-8") as fh:
                old = json.load(fh)
            old.update(status="resolved", resolved_at=_now_iso(), resolved_by_batch=batch_id,
                       resolved_mv_batches=mv, resolved_metricas_batches=met)
            _write_json_atomic(os.path.join(state_dir, ANALYTICS_RESOLVED_FILE), old)
            os.remove(pending_path)
            out["resolved_pending"] = True
    except Exception as exc:
        out["resolve_error"] = sanitize_text(type(exc).__name__)
    return out


def _finish_publication(db, checkpoint, batch_id: str, summary: dict, notifier, outbox):
    """Punto de salida COMÚN tras mark_published / mark_country_published.

    1) refresco de la vista analytics (nunca lanza); 2) alerta con su resultado.
    """
    refresh = refresh_analytics(db, getattr(checkpoint, "dir", None), batch_id)
    summary = dict(summary, analytics_refresh=refresh)
    if refresh.get("status") == "pending":
        summary["analytics_warning"] = ("datos publicados y verificados; "
                                        "analytics.mv_prompt_domain_consistency sin refrescar "
                                        f"({ANALYTICS_PENDING_FILE})")
    return _dispatch_alert(notifier, outbox, batch_id, summary), refresh


# ── Metodología v2.7: resolución de goto de AIO antes de transformar/cargar ──
GOTO_CACHE_FILENAME = "goto_cache.jsonl"


def goto_cache_path(checkpoint) -> str:
    """Caché persistente de resoluciones goto: <dir de estado>/goto_cache.jsonl.

    ``GS_GOTO_CACHE`` permite apuntar a otra ruta (p. ej. la caché archivada).
    """
    override = os.environ.get("GS_GOTO_CACHE")
    if override:
        return override
    state_dir = getattr(checkpoint, "dir", None) or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "production")
    return os.path.join(state_dir, GOTO_CACHE_FILENAME)


def resolve_goto_v27(rows: List[dict], checkpoint, error_class) -> dict:
    """Corre ``python -m gs_automation.goto_resolution`` sobre las filas a publicar.

    Las filas se vuelcan a un TSV temporal con el mismo formato que lee
    ``update_db.py`` y se ejecuta el comando de v2.7 con la caché persistente.
    Solo se copia de vuelta ``raw_citations_json`` de las filas ``google_aio``.
    Si el comando devuelve != 0 (1 = algún lote < 95 % resuelto por HTTP,
    2 = Google bloqueó) o falla, se lanza ``error_class`` ANTES de cualquier
    lectura de contenido o escritura en la DB: no se publica nada.
    El checkpoint no se modifica.
    """
    import csv
    import subprocess
    import sys
    import tempfile

    if not any(r.get("model_source") == "google_aio" for r in rows):
        return {"skipped": "sin filas google_aio", "exit_code": 0}

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cache = goto_cache_path(checkpoint)
    os.makedirs(os.path.dirname(os.path.abspath(cache)), exist_ok=True)
    cols = list(RAW_COLS) + [k for r in rows for k in r if k not in RAW_COLS]
    cols = list(dict.fromkeys(cols))
    with tempfile.TemporaryDirectory(prefix="gs-goto-v27-") as td:
        tsv = os.path.join(td, "publish_rows.tsv")
        with open(tsv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, delimiter="	")
            w.writeheader()
            w.writerows(rows)
        cmd = [sys.executable, "-m", "gs_automation.goto_resolution", tsv, "--cache", cache]
        proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
        report = {"exit_code": proc.returncode, "cache": cache,
                  "stdout": (proc.stdout or "").strip()[-4000:],
                  "stderr": (proc.stderr or "").strip()[-2000:]}
        if proc.returncode != 0:
            raise error_class(
                f"goto_resolution v2.7 devolvió {proc.returncode} "
                f"(1 = lote bajo 95 % resuelto por HTTP; 2 = Google bloqueó): "
                f"no se publica. {report['stdout']} {report['stderr']}".strip())
        with open(tsv, newline="", encoding="utf-8") as f:
            out = list(csv.DictReader(f, delimiter="	"))
    if len(out) != len(rows):
        raise error_class(
            f"goto_resolution v2.7: el TSV temporal cambió de {len(rows)} a "
            f"{len(out)} filas; no se publica")
    changed = 0
    for src, dst in zip(rows, out):
        if src.get("model_source") != "google_aio":
            continue
        new = dst.get("raw_citations_json", "")
        if new != (src.get("raw_citations_json") or ""):
            src["raw_citations_json"] = new
            changed += 1
    report["rows_rewritten"] = changed
    return report


def publish(period: str, manifest, checkpoint: CheckpointStore, db,
            batch_id: Optional[str] = None, notifier=None, outbox=None,
            force: bool = False) -> dict:
    # Datos ya publicados y verificados: NO se recarga la DB (aunque la alerta
    # del intento anterior haya fallado). El reintento de alerta es aparte.
    if checkpoint.is_published(period) and not force:
        result = {"period": period, "already_published": True,
                  "notified": checkpoint.is_notified(period)}
        if notifier is not None and not checkpoint.is_notified(period):
            batch = (checkpoint.get_publication(period) or {}).get("batch_id") or batch_id
            disp = _dispatch_alert(notifier, outbox, batch, {
                "event": "publicado", "period": period,
                "detail": "reintento de alerta (datos ya publicados; sin recargar DB)"})
            if disp.get("sent"):
                checkpoint.mark_notified(period, batch, {"event": "publicado"})
            result["alert"] = disp
        return result

    batch_id = batch_id or default_batch_id()
    rows, missing = rows_from_checkpoint(manifest, checkpoint, period, batch_id)
    # Gate semántico ANTES de cualquier mutación de DB (también con force).
    _validate_operational_state(checkpoint, period, PublishGateError)
    _validate_archives(rows, checkpoint, period, PublishGateError)
    quality = ensure_publication_quality(rows, db, PublishGateError, period=period)

    if missing and not force:
        raise PublishGateError(
            f"{len(missing)} unidades sin resultado terminal válido "
            f"(p.ej. {missing[:5]}) — no se publica")

    # v2.7: resolver goto de AIO justo antes de transformar/cargar (update_db).
    goto_v27 = resolve_goto_v27(rows, checkpoint, PublishGateError)

    # ── Carga del conjunto COMPLETO en una sola operación ────────────────
    expected = db.expected_counts(batch_id, rows)
    loaded = db.upsert_batch(batch_id, rows)
    actual = db.count_batch(batch_id)

    if actual != expected or loaded != expected:
        raise PublishGateError(
            f"verificación de batch falló (no se marca publicado): "
            f"expected={expected} loaded={loaded} actual={actual}")

    verification = {"expected": expected, "actual": actual, "rows": len(rows)}
    verification.update(_metric_verification(db, period, batch_id, quality))

    # Estado de DATOS: verificado y publicado. Es independiente del de alerta:
    # un fallo de webhook NO debe provocar recargar la DB.
    checkpoint.mark_published(period, batch_id, verification)

    # ── Refresco analytics + alerta (efectos secundarios; nunca recargan) ─
    alert, refresh = _finish_publication(db, checkpoint, batch_id, {
        "event": "publicado", "period": period, "rows": len(rows),
        "verification": verification}, notifier, outbox)
    if alert.get("sent"):
        checkpoint.mark_notified(period, batch_id, {"event": "publicado"})

    return {"period": period, "batch_id": batch_id, "rows": len(rows),
            "verification": verification, "notified": bool(alert.get("sent")),
            "alert": alert, "analytics_refresh": refresh, "publication_quality": quality}


# ── publicación AISLADA por país ─────────────────────────────────────────────

def _metric_verification(db, period, batch_id, quality):
    audit = quality.get('checks', {}).get('independent_metrics', {})
    result = {'independent_metrics': audit}
    verifier = getattr(db, 'dashboard_verifier', None)
    if verifier is None or audit.get('status') != 'checked':
        result['dashboard'] = {'verified': False, 'status': 'not_configured'}
        return result
    cases = []
    for country, summary in audit['summary']['by_country'].items():
        try:
            cases.append(verifier(period, country, batch_id, summary))
        except Exception as exc:
            cases.append({'verified': False, 'status': 'stale_or_unavailable',
                          'country': country, 'error_type': type(exc).__name__})
    result['dashboard'] = {'verified': bool(cases) and all(c.get('verified') for c in cases),
                           'countries': cases}
    return result


def _content_ok(db, batch_id: str, rows: List[dict]) -> dict:
    """Verificación por CLAVES y CONTENIDO (no sólo conteos)."""
    fn = getattr(db, "verify_batch_content", None)
    if fn is None:                                     # pragma: no cover - fake viejo
        return {"keys_match": True, "content_match": True, "note": "sin verificación de contenido"}
    return fn(batch_id, rows)


def publish_country(period: str, country: str, manifest, checkpoint: CheckpointStore,
                    db, batch_id: str, *, allocator=None, notifier=None, outbox=None,
                    force: bool = False, run_ts: str = None,
                    minimum_valid_replicates: Optional[int] = None) -> dict:
    """Publica el lote de UN país, de forma aislada y verificada.

    Protecciones (fail-closed):
      * Cobertura válida por prompt/motor SÓLO del país: estricta por defecto,
        o mínimo de réplicas explícitamente autorizado.
      * El `batch_id` debe ser válido (``YYYYMMDDTHHMMSSZ``).
      * Guardia de colisión: si el batch YA existe en la DB y no es nuestro
        (no está asignado por el allocator) se RECHAZA — no se pisa dato ajeno
        ni histórico.
      * Si el batch es nuestro pero el contenido NO coincide, se rechaza SIN
        borrar (no se destruye información desconocida).
      * Si el batch es nuestro y el contenido coincide, se RECONCILIA (crash
        tras commit, antes del marcador local): se marca publicado SIN recargar.
      * Verificación por claves + contenido, no sólo conteos.
    """
    country = (country or "").upper()
    if not country:
        raise CountryPublishError("país vacío en publish_country")

    # Idempotencia: ya publicado este país ⇒ no se recarga la DB.
    if checkpoint.is_country_published(period, country) and not force:
        pub = checkpoint.get_country_publication(period, country) or {}
        return {"period": period, "country": country, "already_published": True,
                "batch_id": pub.get("batch_id") or batch_id, "rows": 0}

    if not is_valid_batch_id(batch_id):
        raise CountryPublishError(
            f"batch_id inválido para {country}: {batch_id!r} (se exige "
            "YYYYMMDDTHHMMSSZ; no se deriva del periodo)")

    rows, missing = rows_for_country(manifest, checkpoint, period, country, batch_id)
    # Gate semántico ANTES de cualquier mutación de DB (también con force).
    _validate_operational_state(checkpoint, period, CountryPublishError)
    _validate_archives(rows, checkpoint, period, CountryPublishError)
    quality = ensure_publication_quality(rows, db, CountryPublishError, period=period)
    from .coverage import replica_coverage
    coverage = replica_coverage([u for u in manifest.units if u['country_iso'] == country],
                                checkpoint.load(period), minimum_valid_replicates)
    if not coverage['accepted'] and not force:
        raise CountryPublishError(
            f"{country}: {len(missing)} unidades sin resultado terminal válido "
            f"(p.ej. {missing[:5]}); cobertura por prompt/motor insuficiente — no se publica")

    # v2.7: resolver goto de AIO justo antes de transformar/cargar (update_db),
    # también antes de la reconciliación por contenido de un batch ya existente.
    goto_v27 = resolve_goto_v27(rows, checkpoint, CountryPublishError)

    exists = False
    probe = getattr(db, "batch_exists", None)
    if probe is not None:
        exists = bool(probe(batch_id))

    if exists:
        owned = bool(allocator is not None and allocator.owns(batch_id))
        if not owned:
            raise CountryPublishError(
                f"el batch {batch_id} ya existe en la DB y NO está asignado por este "
                "orquestador — colisión con datos ajenos/históricos; se rechaza sin "
                "borrar nada")
        content = _content_ok(db, batch_id, rows)
        if not (content.get("keys_match") and content.get("content_match")):
            raise CountryPublishError(
                f"el batch propio {batch_id} existe con contenido DISTINTO al esperado "
                f"({content}) — se rechaza SIN borrar (no se destruye dato desconocido)")
        # Reconciliación: el commit ocurrió; sólo faltaba el marcador local.
        verification = {"rows": len(rows), "reconciled": True, "content": content,
                        "coverage":coverage}
        verification.update(_metric_verification(db, period, batch_id, quality))
        checkpoint.mark_country_published(period, country, batch_id, verification,
                                          run_ts=run_ts)
        alert, refresh = _finish_publication(db, checkpoint, batch_id, {
            "event": "publicado", "country": country, "period": period,
            "minimum_valid_replicates":minimum_valid_replicates,
            "missing_replicas":len(missing),
            "rows": len(rows), "verification": verification,
            "detail": "reconciliado (crash tras commit, sin recarga)"}, notifier, outbox)
        return {"period": period, "country": country, "batch_id": batch_id,
                "rows": len(rows), "reconciled": True, "verification": verification,
                "notified": bool(alert.get("sent")), "alert": alert,
                "analytics_refresh": refresh, "publication_quality": quality}

    expected = db.expected_counts(batch_id, rows)
    loaded = db.upsert_batch(batch_id, rows)
    actual = db.count_batch(batch_id)
    content = _content_ok(db, batch_id, rows)

    if (actual != expected or loaded != expected
            or not content.get("keys_match") or not content.get("content_match")):
        raise CountryPublishError(
            f"verificación de batch falló para {country} (no se marca publicado): "
            f"expected={expected} loaded={loaded} actual={actual} content={content}")

    verification = {"expected": expected, "actual": actual, "rows": len(rows),
                    "content": content, "coverage":coverage}
    verification.update(_metric_verification(db, period, batch_id, quality))
    checkpoint.mark_country_published(period, country, batch_id, verification,
                                      run_ts=run_ts)

    alert, refresh = _finish_publication(db, checkpoint, batch_id, {
        "event": "publicado", "country": country, "period": period,
            "minimum_valid_replicates":minimum_valid_replicates,
            "missing_replicas":len(missing),
        "rows": len(rows), "verification": verification}, notifier, outbox)
    if alert.get("sent"):
        checkpoint.mark_notified(f"{period}-{country}", batch_id, {"event": "publicado"})

    return {"period": period, "country": country, "batch_id": batch_id,
            "rows": len(rows), "verification": verification,
            "notified": bool(alert.get("sent")), "alert": alert,
            "analytics_refresh": refresh, "publication_quality": quality}
