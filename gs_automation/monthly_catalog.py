"""Monthly catalog resolver: new month fetch, same month reuse, no paid APIs."""
from __future__ import annotations
import copy
import os
import re
from datetime import datetime
from .catalog_snapshot import (CatalogSnapshotStore, CatalogSnapshotError,
    MissingOriginalSnapshot, SHEET_CSV_URL, current_period, state_artifacts_for_period)

class CatalogNotPrepared(CatalogSnapshotError):
    pass

def resolve_document(document, *, allow_fetch=False, now=None, transport=None):
    from .periods import resolve_alias, is_weekly, month_of
    resolved = copy.deepcopy(document)
    if resolved.get('period'):
        resolved['period'] = resolve_alias(resolved['period'], now)
    catalog = resolved.get('catalog') or {}
    source = catalog.get('source') or {}
    if not source.get('enabled', False):
        return resolved, None
    scope = resolved.get('scope') or {}
    countries = tuple(scope.get('countries') or ())
    if set(countries) != {'MX','CO','DO','CR'} or len(countries) != 4 or scope.get('priority') != 'P1':
        raise CatalogSnapshotError('El catálogo mensual exige los cuatro países y prioridad P1')
    url = source.get('url', SHEET_CSV_URL)
    if url != SHEET_CSV_URL:
        raise CatalogSnapshotError('La fuente debe ser el Sheet canónico de Golden Stack')
    run_period = resolved.get('period') or current_period(now)
    # Semanal: reutiliza el catálogo MENSUAL vigente (mes del lunes de la semana).
    if is_weekly(run_period):
        period = month_of(run_period)
    else:
        period = run_period
    if not isinstance(period, str) or not re.fullmatch(r'\d{4}-\d{2}',period):
        raise CatalogSnapshotError('Período inválido: se exige YYYY-MM o YYYY-Www')
    try:
        datetime.strptime(period, '%Y-%m')
    except ValueError:
        raise CatalogSnapshotError('Mes inválido') from None
    root = source.get('snapshots_root', 'catalog/monthly')
    store = CatalogSnapshotStore(root, url=url, transport=transport)
    if os.path.exists(store.period_dir(period)):
        info = store.reuse(period)
        if set(info['metadata'].get('countries',[])) != set(countries) or info['metadata'].get('priority') != 'P1':
            raise CatalogSnapshotError('El alcance guardado no coincide con la configuración')
    else:
        state_dir = (resolved.get('checkpoint') or {}).get('dir', 'state')
        if state_artifacts_for_period(state_dir, period):
            raise MissingOriginalSnapshot('Hay estado de la corrida pero falta su catálogo original; no se reemplaza')
        if not allow_fetch:
            raise CatalogNotPrepared('Catálogo mensual pendiente; ejecutar --prepare-catalog (lectura gratuita del Sheet)')
        info = store.ensure(period, countries=countries, priority='P1')
    resolved['period'] = run_period
    info = dict(info, catalog_period=period, run_period=run_period)
    resolved['catalog']['path'] = info['path']
    resolved['catalog']['hash'] = info['catalog_hash']
    return resolved, info
