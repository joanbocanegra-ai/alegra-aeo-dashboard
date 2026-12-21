"""Pre-publicación: gate SEMÁNTICO puro y offline.

Publicar exige más que contar filas: el contenido debe ser coherente. Este módulo
es la única autoridad de esa coherencia y NO reimplementa el extractor ni el
método v1.1 — reutiliza la transformación vigente llamando a ``db._groups(rows)``
(la del :class:`gs_automation.db.PostgresDbClient`, que a su vez invoca
``update_db.process_group``).

Chequeos
--------
(a) forma de fila: ``success`` ⇒ cuerpo no vacío; ``no_aio`` ⇒ sin cuerpo NI
    citas; ``country_id`` con formato ISO de 2 letras.
(b) integridad de citas: toda cita debe tener URL http(s) utilizable
    (referencia/tipo/host, sin credenciales) y ninguna cita numerada explícita
    ``[[n]](url)`` de AIO puede quedar omitida por el extractor.
(c) semántica transformada: ``num_success`` real; presencia de Alegra coherente
    con ``mention_rate`` (tolerancia de redondeo); una marca SIN posición no
    puede ser ``is_top_brand``; la etiqueta ``top_brand`` no reinterpreta el
    liderazgo (se parsea con :mod:`gs_leadership`); NO se exige que todas las
    respuestas citen fuentes; y el país del grupo es consistente y válido.
(d) provenance de archivo (opcional): cuando hay cuerpo archivado, las citas
    numeradas explícitas deben conservarse; un checkpoint viejo SIN cuerpo no
    se completa inventando un cuerpo ni citas.

Detección de capacidad del transform
------------------------------------
Los chequeos concretos (c) sólo corren cuando ``db._groups`` devuelve una salida
ITERABLE real de grupos con ``metrica``. Un ``FakeDB`` legado cuyo ``_groups``
devuelve un entero (ausencia de transform real) se permite explícitamente; un
transform iterable MALFORMADO (o que lanza) NO se ignora: falla cerrado.

``ensure_publication_quality`` es el envoltorio fail-closed: devuelve el reporte
para logging y lanza la excepción de publicación del llamador si algo falla.
"""
from __future__ import annotations

import json
import re
from typing import List, Optional

import gs_leadership

from .aio_citations import extract_aio_citations

SUCCESS = "success"
NO_AIO = "no_aio"
TERMINAL_OK = frozenset({SUCCESS, NO_AIO})

_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_ALEGRA_BRAND = "Alegra"
_MENTION_RATE_ABS_TOL = 0.01          # redondeo de mention_rate a 4 dp

#: Salidas no iterables de ``_groups`` (p.ej. ``FakeDB`` legado que devuelve un
#: conteo entero) ⇒ NO hay transform real y los chequeos (c) se omiten.
_NON_TRANSFORM_TYPES = (int, float, str, bytes, dict, bool)


class PublicationQualityError(RuntimeError):
    """Publicación bloqueada por incoherencia semántica de contenido (fail-closed)."""


def _where(row: dict) -> str:
    return (f"{row.get('prompt_id')}/{row.get('model_source')}"
            f"/r{row.get('replicate_id')}")


def _parse_citations(row: dict):
    """Devuelve ``(citations, error)``; ``citations`` es lista o ``None``."""
    try:
        cites = json.loads(row.get("raw_citations_json") or "[]")
    except (ValueError, TypeError):
        return None, "JSON de citas inválido"
    if not isinstance(cites, list):
        return None, "las citas no son una lista"
    return cites, None


def _truthy(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "t", "yes", "y")
    return bool(value)


def _has_ranks(marca: dict) -> bool:
    """Una marca tiene posición si su rank promedio existe y hay ranks por réplica."""
    if marca.get("brand_rank_avg") is None:
        return False
    raw = marca.get("brand_ranks_by_rep")
    if raw in (None, "", "[]"):
        return False
    try:
        ranks = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return False
    return bool(ranks)


# ── (a) forma de fila ────────────────────────────────────────────────────────
def _check_row_shapes(rows: List[dict]) -> List[str]:
    errors: List[str] = []
    for row in rows:
        where = _where(row)
        status = row.get("status")
        if status not in TERMINAL_OK:
            errors.append(f"{where}: estado no terminal {status!r}; no se publica")
            continue
        country = row.get("country_id")
        if not isinstance(country, str) or not _COUNTRY_RE.match(country):
            errors.append(f"{where}: country_id inválido {country!r}; no se publica")
        text = row.get("raw_response_text") or ""
        cites, cite_error = _parse_citations(row)
        if status == SUCCESS:
            if not text.strip():
                errors.append(f"{where}: success sin texto (cuerpo vacío); no se publica")
        else:  # no_aio
            if text.strip():
                errors.append(f"{where}: no_aio con texto no vacío; no se publica")
            if cite_error is None and cites:
                errors.append(f"{where}: no_aio con citas; no se publica")
    return errors


# ── (b) integridad de citas ──────────────────────────────────────────────────
def _check_citations(rows: List[dict], period=None) -> List[str]:
    errors: List[str] = []
    for row in rows:
        where = _where(row)
        cites, cite_error = _parse_citations(row)
        if cite_error is not None:
            errors.append(f"{where}: {cite_error}; no se publica")
            continue
        usable = {c["url"] for c in extract_aio_citations({"references": cites}, period=period)}
        if any(not isinstance(c, dict) or c.get("url") not in usable for c in cites):
            errors.append(f"{where}: hay citas sin URL utilizable "
                          "(referencia/tipo/http); no se publica")
        if row.get("model_source") == "google_aio":
            explicit = extract_aio_citations({"markdown": row.get("raw_response_text", "")}, period=period)
            if any(c["url"] not in usable for c in explicit):
                errors.append(f"{where}/google_aio: hay citas numeradas "
                              "explícitas omitidas por el extractor; no se publica")
    return errors


# ── (d) provenance de archivo ────────────────────────────────────────────────
def _check_archive_provenance(rows: List[dict], period=None):
    errors: List[str] = []
    checked = 0
    for row in rows:
        where = _where(row)
        body = row.get("raw_response_text") or ""
        if not body.strip():
            continue                       # sin cuerpo archivado: nunca se inventa
        explicit = [c["url"] for c in extract_aio_citations({"markdown": body}, period=period)]
        if not explicit:
            continue                       # sin citas numeradas explícitas que retener
        checked += 1
        cites, _ = _parse_citations(row)
        retained = {c.get("url") for c in (cites or []) if isinstance(c, dict)}
        missing = [u for u in explicit if u not in retained]
        if missing:
            errors.append(f"{where}: cuerpo archivado con citas numeradas no retenidas "
                          f"({missing[:3]}); provenance incompleta; no se publica")
    return errors, checked


# ── (c) capacidad del transform + semántica ──────────────────────────────────
def _iter_groups(rows: List[dict], db):
    """``(groups, status, detail)`` con ``status`` ∈ {'absent','present','malformed'}."""
    fn = getattr(db, "_groups", None)
    if fn is None:
        return None, "absent", ""
    try:
        out = fn(rows)
    except Exception as exc:                              # transform real caído
        return None, "malformed", f"_groups falló: {exc}"
    if out is None or isinstance(out, _NON_TRANSFORM_TYPES):
        return None, "absent", ""                         # FakeDB legado (int)
    if not hasattr(out, '__iter__') and not hasattr(out, '__getitem__'):
        return None, "absent", ""
    try:
        groups = list(out)
    except Exception as exc:
        return None, "malformed", f"_groups falló al materializar: {exc}"
    for g in groups:
        if not isinstance(g, dict) or "metrica" not in g:
            return None, "malformed", "_groups produjo salidas sin 'metrica'"
    return groups, "present", ""


def _check_transform_semantics(rows: List[dict], groups: List[dict]) -> List[str]:
    errors: List[str] = []
    by_key: dict = {}
    for r in rows:
        key = (r.get("batch_id"), r.get("prompt_id"), r.get("model_source"))
        by_key.setdefault(key, []).append(r)

    for g in groups:
        metrica = g.get("metrica") or {}
        key = (metrica.get("batch_id"), metrica.get("prompt_id"),
               metrica.get("model_source"))
        where = f"{key[1]}/{key[2]}"
        grows = by_key.get(key)
        if grows is None:
            errors.append(f"{where}: grupo transformado no corresponde a ninguna fila")
            continue

        n_success = sum(1 for r in grows if r.get("status") == SUCCESS)
        if metrica.get("num_success") != n_success:
            errors.append(f"{where}: num_success={metrica.get('num_success')} "
                          f"!= filas success={n_success}")
        if metrica.get("num_replicates") != len(grows):
            errors.append(f"{where}: num_replicates={metrica.get('num_replicates')} "
                          f"!= filas={len(grows)}")

        countries = {r.get("country_id") for r in grows}
        metric_country = metrica.get("country_id")
        if (len(countries) != 1
                or not _COUNTRY_RE.match(str(metric_country or ""))
                or str(metric_country) != str(next(iter(countries)))):
            errors.append(f"{where}: metadata de país inconsistente "
                          f"(filas={sorted(map(str, countries))}, metrica={metric_country!r})")

        n = metrica.get("num_success") or 0
        rate = metrica.get("mention_rate")
        if n and rate is not None:
            alegra_rows = [m for m in (g.get('marcas') or []) if m.get('is_alegra')]
            tolerance = _MENTION_RATE_ABS_TOL * n + _MENTION_RATE_ABS_TOL
            if not alegra_rows and abs(float(rate) * n) > tolerance:
                errors.append(f"{where}: mention_rate={rate} sin presencia de Alegra en marcas")
            score = metrica.get('consistency_score')
            if score is not None and abs(float(score) - float(rate) * 100) > 0.05:
                errors.append(f"{where}: consistency_score={score} no coincide con mention_rate={rate}")
            for marca in alegra_rows:
                total = marca.get("brand_mentions_total")
                tolerance = _MENTION_RATE_ABS_TOL * n + _MENTION_RATE_ABS_TOL
                if total is None or abs(float(total) - float(rate) * n) > tolerance:
                    errors.append(f"{where}: presencia Alegra {total} no coincide con "
                                  f"mention_rate={rate} (num_success={n})")
                pct = marca.get("brand_presence_pct")
                if total is not None and pct is not None:
                    expected_pct = round(float(total) / n * 100, 2)
                    if abs(float(pct) - expected_pct) > 0.05:
                        errors.append(f"{where}: brand_presence_pct {pct} "
                                      f"!= {expected_pct} (Alegra)")

        leaders = set()
        for marca in (g.get("marcas") or []):
            if not _truthy(marca.get("is_top_brand")):
                continue
            if not _has_ranks(marca):
                errors.append(f"{where}/{marca.get('brand_name')}: is_top_brand sin ranks "
                              "(una marca sin posición no puede liderar)")
            leaders.add(marca.get("brand_name"))

        label = metrica.get("top_brand")
        if label:
            unknown = [nm for nm in gs_leadership.parse_top_brand_label(label)
                       if nm not in leaders]
            if unknown:
                errors.append(f"{where}: top_brand {label!r} no corresponde a las marcas "
                              f"is_top_brand {sorted(map(str, leaders))}")
    return errors


# ── modelo_detectado (advertencias, no bloquean) ─────────────────────────────
def _modelo_detectado_warnings(rows: List[dict]) -> List[str]:
    """Avisa si ChatGPT de un país queda sin modelo, con un sufijo no listado,
    con varios modelos del proveedor o con proveedor y centinela distintos."""
    from collections import defaultdict
    from .modelo import (
        empty_modelo_warning, mismatch_modelo_warning, mixed_modelo_warning,
        modelos_coinciden, unrecognized_suffix_warning,
    )

    by_country = defaultdict(list)
    suffixes = {}
    provider_vals = defaultdict(set)
    sentinels = {}
    for row in rows or []:
        if row.get("model_source") != "chatgpt_search":
            continue
        country = row.get("country_id") or row.get("country_iso")
        if not country:
            continue
        val = (row.get("modelo_detectado") or "").strip() or None
        by_country[country].append(val)
        if val and (row.get("modelo_fuente") or "") == "proveedor":
            provider_vals[country].add(val)
        sent = (row.get("modelo_centinela") or "").strip()
        if sent and country not in sentinels:
            sentinels[country] = sent
        suffix = (row.get("modelo_unrecognized_suffix") or "").strip()
        if suffix and country not in suffixes:
            suffixes[country] = suffix
    warnings: List[str] = []
    for country in sorted(by_country):
        if not any(by_country[country]):
            warnings.append(empty_modelo_warning(country))
        if len(provider_vals[country]) > 1:
            warnings.append(mixed_modelo_warning(country, provider_vals[country]))
        for pv in sorted(provider_vals[country]):
            if not modelos_coinciden(pv, sentinels.get(country)):
                warnings.append(mismatch_modelo_warning(country, pv, sentinels[country]))
        if suffixes.get(country):
            warnings.append(unrecognized_suffix_warning(country, suffixes[country]))
    return warnings


# ── API pública ──────────────────────────────────────────────────────────────
def validate_publication(rows, db=None, period=None) -> dict:
    """Reporte puro de calidad semántica; no escribe nada."""
    rows = list(rows or [])
    report = {
        "ok": True,
        "errors": [],
        "warnings": [],
        "rows": len(rows),
        "transform": None,
        "groups": None,
        "checks": {
            "row_shape": {"ok": True, "errors": []},
            "citations": {"ok": True, "errors": []},
            "archive_provenance": {"ok": True, "errors": [], "checked_rows": 0},
            "transform_semantics": {"ok": True, "errors": []},
        },
    }

    shape_errors = _check_row_shapes(rows)
    citation_errors = _check_citations(rows, period=period)
    prov_errors, prov_checked = _check_archive_provenance(rows, period=period)

    groups, tstatus, tdetail = _iter_groups(rows, db)
    semantic_errors: List[str] = []
    if tstatus == "malformed":
        report["transform"] = "malformed"
        semantic_errors.append(f"transform iterable malformado: {tdetail}; "
                               "no se omite en silencio")
    elif tstatus == "present":
        report["transform"] = "present"
        report["groups"] = len(groups)
        semantic_errors = _check_transform_semantics(rows, groups)
    else:
        report["transform"] = "absent"

    report["checks"]["row_shape"]["errors"] = shape_errors
    report["checks"]["row_shape"]["ok"] = not shape_errors
    report["checks"]["citations"]["errors"] = citation_errors
    report["checks"]["citations"]["ok"] = not citation_errors
    report["checks"]["archive_provenance"]["errors"] = prov_errors
    report["checks"]["archive_provenance"]["ok"] = not prov_errors
    report["checks"]["archive_provenance"]["checked_rows"] = prov_checked
    report["checks"]["transform_semantics"]["errors"] = semantic_errors
    report["checks"]["transform_semantics"]["ok"] = not semantic_errors

    from .metric_audit import audit_metrics
    independent = audit_metrics(rows, groups) if tstatus == 'present' else {
        'ok': True, 'errors': [], 'status': 'skipped_no_transform', 'summary': None}
    report['checks']['independent_metrics'] = independent
    report["errors"] = shape_errors + citation_errors + prov_errors + semantic_errors + independent['errors']
    report["warnings"] = list(report.get("warnings") or []) + _modelo_detectado_warnings(rows)
    report["ok"] = not report["errors"]
    return report


def ensure_publication_quality(rows, db=None, error_class=None, period=None) -> dict:
    """Fail-closed: devuelve el reporte o lanza ``error_class`` si no está ok."""
    report = validate_publication(rows, db, period=period)
    if not report["ok"]:
        cls = error_class or PublicationQualityError
        raise cls("calidad semántica de publicación insuficiente; no se publica: "
                  + "; ".join(report["errors"][:5]))
    return report
