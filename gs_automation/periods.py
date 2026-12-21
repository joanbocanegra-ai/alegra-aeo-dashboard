"""Periodos de medición: mensual ``YYYY-MM`` y semanal ISO ``YYYY-Www``.

* Mensual: ``2026-11`` (comportamiento original).
* Semanal: ``2026-W48`` (semana ISO, lunes a domingo). Se eligió el formato ISO
  y NO ``YYYY-MM-DD`` porque varios módulos detectan artefactos de estado con
  ``period in filename``: ``2026-11`` es subcadena de ``2026-11-23`` pero nunca
  de ``2026-W48``, así una semana no se confunde con el mes ya publicado.
* Una semana pertenece al MES DE SU LUNES (para catálogo y tope mensual
  agregado). Ej.: 2026-W49 (lunes 30/11) → 2026-11.
* Alias de config ``"current-week"``: se resuelve a la semana ISO actual en hora
  Colombia (UTC-05) al cargar el documento.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Tuple

MONTHLY_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
WEEKLY_RE = re.compile(r"^(\d{4})-W(0[1-9]|[1-4]\d|5[0-3])$")
CURRENT_WEEK_ALIAS = "current-week"
COLOMBIA_OFFSET_HOURS = -5


class PeriodError(ValueError):
    pass


def is_monthly(period) -> bool:
    return isinstance(period, str) and bool(MONTHLY_RE.match(period))


def is_weekly(period) -> bool:
    if not isinstance(period, str):
        return False
    m = WEEKLY_RE.match(period)
    if not m:
        return False
    try:
        date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
    except ValueError:              # p. ej. W53 en un año de 52 semanas
        return False
    return True


def is_valid_period(period) -> bool:
    return is_monthly(period) or is_weekly(period)


def period_kind(period) -> str:
    if is_monthly(period):
        return "monthly"
    if is_weekly(period):
        return "weekly"
    raise PeriodError(f"periodo inválido: {period!r} (se exige YYYY-MM o YYYY-Www ISO)")


def week_range(period: str) -> Tuple[date, date]:
    """(lunes, domingo) de una semana ISO."""
    if not is_weekly(period):
        raise PeriodError(f"no es un periodo semanal ISO: {period!r}")
    m = WEEKLY_RE.match(period)
    monday = date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
    return monday, monday + timedelta(days=6)


def month_range(period: str) -> Tuple[date, date]:
    if not is_monthly(period):
        raise PeriodError(f"no es un periodo mensual: {period!r}")
    y, mo = map(int, period.split("-"))
    first = date(y, mo, 1)
    nxt = date(y + (mo == 12), mo % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


def period_range(period: str) -> Tuple[date, date]:
    return week_range(period) if is_weekly(period) else month_range(period)


def month_of(period: str) -> str:
    """Mes al que pertenece el periodo (el mismo si es mensual; el del lunes si semanal)."""
    if is_monthly(period):
        return period
    return week_range(period)[0].strftime("%Y-%m")


def _local(now: Optional[datetime], offset_hours: int) -> datetime:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone(timedelta(hours=offset_hours)))


def current_week(now: Optional[datetime] = None, *,
                 offset_hours: int = COLOMBIA_OFFSET_HOURS) -> str:
    y, w, _ = _local(now, offset_hours).isocalendar()
    return f"{y}-W{w:02d}"


def resolve_alias(period, now: Optional[datetime] = None):
    if period == CURRENT_WEEK_ALIAS:
        return current_week(now)
    return period
