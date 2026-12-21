"""Configuración del runner seguro — fail-closed.

Principios:
  * Los cuatro países y la prioridad P1 son el alcance; cualquier desviación
    es error, no un filtro silencioso (sin fallbacks).
  * El presupuesto es obligatorio. Los precios por llamada NO se inventan:
    el operador los aporta explícitamente (verificados en la página de
    precios / panel de DataForSEO). Sin precios → ConfigError.
  * El upper bound de costo cuenta los reintentos y el modificador conservador.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from .errors import FATAL_HTTP, FATAL_TASK, RETRYABLE_HTTP

REQUIRED_COUNTRIES = ("CO", "MX", "DO", "CR")
REQUIRED_PRIORITY = "P1"
REQUIRED_ENGINES = ("chatgpt_search", "google_aio")
# Orden de ejecución SECUENCIAL por prioridad del usuario (no simultáneo).
DEFAULT_ORDER = ("MX", "CO", "DO", "CR")


class ConfigError(ValueError):
    """Configuración inválida o incompleta. El runner debe abortar."""


@dataclass
class BudgetConfig:
    currency: str
    price_per_call_usd: Dict[str, float]
    reserve_usd: float
    max_attempts: int
    retry_cost_modifier: float
    min_balance_required_usd: float
    # Tope de gasto ACUMULADO (mensual). None ⇒ el orquestador secuencial exige
    # configurarlo antes de una corrida real (fail-closed).
    monthly_spend_cap_usd: Optional[float] = None
    # Tope POR PERIODO SEMANAL (ISO YYYY-Www). El mensual sigue siendo el tope
    # AGREGADO del mes (mensual + semanas cuyo lunes cae en ese mes).
    weekly_spend_cap_usd: Optional[float] = None
    # Liquidación automática (closed_run_settlement) tras publicar un periodo
    # SEMANAL: libera reserva − costo confirmado con evidencia archivada.
    auto_settle_after_publish: bool = False
    settlement_reviews_dir: Optional[str] = None
    # Alcance del tope mensual en periodos SEMANALES: "all" (defecto: suma los 4
    # países, comportamiento histórico) o "weekly_countries" (el subtope mensual
    # del semanal cuenta solo los países de cadence.weekly_countries). Los
    # periodos MENSUALES siempre suman todos los países.
    weekly_monthly_cap_scope: str = "all"
    # Base DOCUMENTADA por motor (para reconciliar con lo que devuelve la API).
    base_price_usd: Dict[str, float] = field(default_factory=dict)
    # Ruta dentro de user_data.price → motor, p.ej. serp.google.organic.advanced.live
    price_paths: Dict[str, list] = field(default_factory=dict)
    # Reintentos con espera exponencial ENTRE rondas (auto-reanudación):
    #   espera(ronda n) = min(backoff_max, backoff_base * backoff_factor**(n-1)) * (1±jitter).
    # backoff_base_seconds=0 ⇒ sin espera (comportamiento histórico).
    backoff_base_seconds: float = 0.0
    backoff_factor: float = 2.0
    backoff_max_seconds: float = 0.0
    backoff_jitter: float = 0.0
    # Intentos que se asumen en la COTA de preflight (gate saldo/presupuesto).
    # None ⇒ max_attempts (histórico). El tope real se sigue aplicando en cada
    # intento (ledger.reserve con cap): un reintento que lo pasaría NO se envía.
    gate_attempts: Optional[int] = None


    def upper_bound_usd(self, calls_by_endpoint: Dict[str, int]) -> float:
        """Cota superior conservadora del costo de ejecutar esos calls.

        Cada llamada puede consumirse hasta `max_attempts` veces (cada intento
        se factura), multiplicado por un modificador para parámetros extra.
        """
        total = 0.0
        for endpoint, n in calls_by_endpoint.items():
            price = self.price_per_call_usd.get(endpoint)
            if price is None:
                raise ConfigError(f"sin precio configurado para endpoint '{endpoint}'")
            total += n * price * self.max_attempts
        return total * self.retry_cost_modifier

    def required_balance_usd(self, calls_by_endpoint: Dict[str, int]) -> float:
        ub = self.upper_bound_usd(calls_by_endpoint) + self.reserve_usd
        return max(ub, self.min_balance_required_usd)


@dataclass
class CatalogSourceConfig:
    """Fuente remota del catálogo (Google Sheet gviz CSV) — opt-in, mensual.

    Desactivada por defecto: los modos estáticos originales (pilotos) siguen
    funcionando leyendo `catalog.path`. Si `enabled`, el período `YYYY-MM` se
    resuelve en hora de Colombia y se congela un snapshot local por período.
    """
    enabled: bool = False
    url: str = ""
    snapshots_root: str = "catalog/snapshots"
    timezone_offset_hours: int = -5
    timeout: float = 60.0


@dataclass
class MonitorConfig:
    countries: tuple
    priority: str
    period: Optional[str]
    catalog_path: str
    catalog_hash: Optional[str]
    checkpoint_dir: str
    base_url: str
    endpoints: Dict[str, str]
    budget: BudgetConfig
    order: tuple = DEFAULT_ORDER
    notifications_enabled: bool = False
    webhook_url: Optional[str] = None
    webhook_url_file: Optional[str] = None
    notify_timeout: float = 15.0
    watch: Dict[str, Any] = field(default_factory=dict)
    minimum_valid_replicates_by_country: Dict[str, int] = field(default_factory=dict)
    error_protocol_by_country: Dict[str, dict] = field(default_factory=dict)
    prompt_corrections_file: Optional[str] = None
    # Países autorizados para periodos semanales (piloto: sólo CO).
    weekly_countries: tuple = ("CO",)
    # Si False (defecto), una semana con un batch YA existente en la DB para el
    # país (p. ej. el mensual publicado) se salta sin pagar.
    allow_existing_week_batch: bool = False

    def resolve_webhook_url(self) -> Optional[str]:
        """Devuelve la URL del webhook (de config o del archivo enlazado), sin exponerla."""
        if self.webhook_url:
            return self.webhook_url.strip()
        if self.webhook_url_file:
            try:
                with open(self.webhook_url_file, "r", encoding="utf-8") as f:
                    first = ""
                    for line in f:
                        if line.strip():
                            first = line.strip()
                            break
                return first or None
            except OSError as e:
                raise ConfigError(f"no se pudo leer notifications.webhook_url_file: {e}")
        return None


def _require(mapping: dict, key: str, where: str):
    if not isinstance(mapping, dict) or key not in mapping or mapping[key] in (None, ""):
        raise ConfigError(f"falta '{where}.{key}'")
    return mapping[key]


def load_config_dict(d: dict) -> MonitorConfig:
    if not isinstance(d, dict):
        raise ConfigError("la configuración debe ser un objeto JSON")

    scope = _require(d, "scope", "config")
    countries = _require(scope, "countries", "config.scope")
    if not isinstance(countries, (list, tuple)):
        raise ConfigError("config.scope.countries debe ser una lista")
    got = [str(c).strip().upper() for c in countries]
    if len(got) != len(set(got)):
        raise ConfigError("config.scope.countries contiene duplicados")
    if set(got) != set(REQUIRED_COUNTRIES):
        raise ConfigError(
            f"el alcance debe ser exactamente {list(REQUIRED_COUNTRIES)}, "
            f"se recibió {sorted(got)} (sin fallbacks)")

    priority = str(_require(scope, "priority", "config.scope")).strip().upper()
    if priority != REQUIRED_PRIORITY:
        raise ConfigError(f"la prioridad debe ser {REQUIRED_PRIORITY}, se recibió '{priority}'")

    # ── Orden de ejecución secuencial (debe ser una permutación de los 4) ─
    raw_order = scope.get("order")
    if raw_order in (None, ""):
        order = DEFAULT_ORDER
    else:
        if not isinstance(raw_order, (list, tuple)):
            raise ConfigError("config.scope.order debe ser una lista")
        order = tuple(str(c).strip().upper() for c in raw_order)
        if len(order) != len(set(order)):
            raise ConfigError("config.scope.order contiene países duplicados")
        if set(order) != set(REQUIRED_COUNTRIES):
            raise ConfigError(
                f"config.scope.order debe contener exactamente "
                f"{list(REQUIRED_COUNTRIES)}, se recibió {list(order)} (sin fallbacks)")

    from .periods import is_valid_period, resolve_alias
    period = resolve_alias(d.get("period"))
    if period:
        if not is_valid_period(str(period)):
            raise ConfigError("config.period debe tener formato YYYY-MM (mensual) "
                              "o YYYY-Www (semana ISO), o 'current-week'")

    catalog = _require(d, "catalog", "config")
    catalog_path = _require(catalog, "path", "config.catalog")

    checkpoint = _require(d, "checkpoint", "config")
    checkpoint_dir = _require(checkpoint, "dir", "config.checkpoint")

    endpoints = _require(d, "endpoints", "config")
    base_url = _require(endpoints, "base_url", "config.endpoints")
    ep = {}
    for engine in REQUIRED_ENGINES:
        path = endpoints.get(engine)
        if not path:
            raise ConfigError(
                f"config.endpoints.{engine} es obligatorio (no se permite desactivar motores)")
        ep[engine] = path

    # ── Presupuesto (fail-closed) ────────────────────────────────────────
    budget = _require(d, "budget", "config")
    prices = _require(budget, "price_per_call_usd", "config.budget")
    if not isinstance(prices, dict):
        raise ConfigError("config.budget.price_per_call_usd debe ser un objeto")
    clean_prices = {}
    for engine in REQUIRED_ENGINES:
        if engine not in prices:
            raise ConfigError(
                f"config.budget.price_per_call_usd.{engine} es obligatorio — "
                "no se inventan precios")
        try:
            v = float(prices[engine])
        except (TypeError, ValueError):
            raise ConfigError(f"precio inválido para {engine}: {prices[engine]!r}")
        if v <= 0:
            raise ConfigError(f"precio de {engine} debe ser > 0 (recibido {v})")
        clean_prices[engine] = v

    def _num(key, *, minimum=None, default=None):
        if key not in budget:
            if default is None:
                raise ConfigError(f"config.budget.{key} es obligatorio")
            return default
        try:
            v = float(budget[key])
        except (TypeError, ValueError):
            raise ConfigError(f"config.budget.{key} debe ser numérico")
        if minimum is not None and v < minimum:
            raise ConfigError(f"config.budget.{key} debe ser >= {minimum}")
        return v

    max_attempts = _num("max_attempts", minimum=1)
    if int(max_attempts) != max_attempts:
        raise ConfigError("config.budget.max_attempts debe ser entero")
    reserve_usd = _num("reserve_usd", minimum=0)
    modifier = _num("retry_cost_modifier", minimum=1.0)
    min_balance = _num("min_balance_required_usd", minimum=0)

    # Atestación explícita de precios: evita usar placeholders sin verificar.
    if "prices_verified" in budget and not budget["prices_verified"]:
        raise ConfigError(
            "config.budget.prices_verified es false — verifica los precios reales "
            "en la página de precios / panel de DataForSEO y márcalo true antes de ejecutar")

    # Tope de gasto acumulado (opcional aquí; el orquestador secuencial lo exige).
    _cap = None
    if budget.get("monthly_spend_cap_usd") not in (None, ""):
        try:
            _cap = float(budget["monthly_spend_cap_usd"])
        except (TypeError, ValueError):
            raise ConfigError("config.budget.monthly_spend_cap_usd debe ser numérico")
        if _cap <= 0:
            raise ConfigError("config.budget.monthly_spend_cap_usd debe ser > 0")

    _wcap = None
    if budget.get("weekly_spend_cap_usd") not in (None, ""):
        try:
            _wcap = float(budget["weekly_spend_cap_usd"])
        except (TypeError, ValueError):
            raise ConfigError("config.budget.weekly_spend_cap_usd debe ser numérico")
        if _wcap <= 0:
            raise ConfigError("config.budget.weekly_spend_cap_usd debe ser > 0")
        if _cap is not None and _wcap > _cap:
            raise ConfigError("config.budget.weekly_spend_cap_usd no puede superar el tope mensual")

    _auto_settle = budget.get("auto_settle_after_publish", False)
    if type(_auto_settle) is not bool:
        raise ConfigError("config.budget.auto_settle_after_publish debe ser booleano")

    _cap_scope = budget.get("weekly_monthly_cap_scope", "all")
    if _cap_scope not in ("all", "weekly_countries"):
        raise ConfigError("config.budget.weekly_monthly_cap_scope debe ser 'all' o 'weekly_countries'")

    # Base documentada por motor + ruta en user_data.price (reconciliación).
    _base_prices = {}
    _raw_base = budget.get("base_price_usd") or {}
    if not isinstance(_raw_base, dict):
        raise ConfigError("config.budget.base_price_usd debe ser un objeto")
    for eng, val in _raw_base.items():
        try:
            v = float(val)
        except (TypeError, ValueError):
            raise ConfigError(f"config.budget.base_price_usd.{eng} no es numérico")
        if v <= 0:
            raise ConfigError(f"config.budget.base_price_usd.{eng} debe ser > 0")
        _base_prices[eng] = v

    _price_paths = {}
    _raw_paths = budget.get("price_paths") or {}
    if not isinstance(_raw_paths, dict):
        raise ConfigError("config.budget.price_paths debe ser un objeto")
    for eng, path in _raw_paths.items():
        if isinstance(path, str):
            path = [path]
        if not isinstance(path, (list, tuple)) or not path:
            raise ConfigError(f"config.budget.price_paths.{eng} debe ser una lista de claves")
        _price_paths[eng] = [str(p) for p in path]

    _gate = budget.get("gate_attempts")
    if _gate is not None:
        if type(_gate) is not int or not 1 <= _gate <= int(max_attempts):
            raise ConfigError("config.budget.gate_attempts debe ser entero entre 1 y max_attempts")
    _bb = _num("backoff_base_seconds", default=0.0, minimum=0)
    _bf = _num("backoff_factor", default=2.0, minimum=1.0)
    _bm = _num("backoff_max_seconds", default=0.0, minimum=0)
    _bj = _num("backoff_jitter", default=0.0, minimum=0)
    if _bj > 0.5:
        raise ConfigError("config.budget.backoff_jitter debe ser <= 0.5")

    budget_cfg = BudgetConfig(
        currency=str(budget.get("currency", "USD")),
        price_per_call_usd=clean_prices,
        reserve_usd=reserve_usd,
        max_attempts=int(max_attempts),
        retry_cost_modifier=modifier,
        min_balance_required_usd=min_balance,
        monthly_spend_cap_usd=_cap,
        weekly_spend_cap_usd=_wcap,
        auto_settle_after_publish=_auto_settle,
        settlement_reviews_dir=budget.get("settlement_reviews_dir") or None,
        weekly_monthly_cap_scope=_cap_scope,
        base_price_usd=_base_prices,
        price_paths=_price_paths,
        backoff_base_seconds=_bb, backoff_factor=_bf, backoff_max_seconds=_bm,
        backoff_jitter=_bj, gate_attempts=_gate,
    )

    ncfg = d.get("notifications") or {}
    notif_enabled = bool(ncfg.get("enabled", False))
    webhook_url = ncfg.get("webhook_url")
    webhook_url_file = ncfg.get("webhook_url_file")
    try:
        notify_timeout = float(ncfg.get("timeout", 15))
    except (TypeError, ValueError):
        raise ConfigError("config.notifications.timeout debe ser numérico")
    if notif_enabled and not (webhook_url or webhook_url_file):
        raise ConfigError(
            "config.notifications.enabled=true exige 'webhook_url' o 'webhook_url_file'")

    watch = d.get("watch") or {}
    publication = d.get('publication', {})
    if not isinstance(publication, dict):
        raise ConfigError('config.publication debe ser un objeto')
    minimums = publication.get('minimum_valid_replicates_by_country', {})
    if (not isinstance(minimums, dict) or any(c not in REQUIRED_COUNTRIES or
            type(n) is not int or n < 1 for c,n in minimums.items())):
        raise ConfigError('Mínimos de publicación inválidos: país exacto y entero positivo requeridos')

    policies = d.get('error_protocol_by_country', {})
    if not isinstance(policies, dict) or any(c not in REQUIRED_COUNTRIES for c in policies):
        raise ConfigError('Invalid country-specific error protocol')
    clean_policies = {}
    for country, policy in policies.items():
        if (not isinstance(policy, dict)
                or set(policy) != {'consecutive_limit','window_failure_limit'}):
            raise ConfigError('Error protocol requires explicit consecutive and window limits')
        consecutive = policy['consecutive_limit']
        window = policy['window_failure_limit']
        if (type(consecutive) is not int or consecutive < 1
                or (window is not None and (type(window) is not int or not 1 <= window <= 20))):
            raise ConfigError('Invalid error-protocol limits')
        clean_policies[country] = dict(policy)

    cadence = d.get('cadence') or {}
    if not isinstance(cadence, dict):
        raise ConfigError('config.cadence debe ser un objeto')
    weekly_countries = tuple(str(c).strip().upper() for c in cadence.get('weekly_countries', ['CO']))
    if not weekly_countries or any(c not in REQUIRED_COUNTRIES for c in weekly_countries) \
            or len(set(weekly_countries)) != len(weekly_countries):
        raise ConfigError('config.cadence.weekly_countries inválido')
    allow_existing = cadence.get('allow_existing_week_batch', False)
    if type(allow_existing) is not bool:
        raise ConfigError('config.cadence.allow_existing_week_batch debe ser booleano')

    correction_file = d.get('prompt_corrections_file')
    if correction_file is not None and (not isinstance(correction_file,str) or not correction_file.strip()):
        raise ConfigError('Invalid prompt_corrections_file')
    return MonitorConfig(
        countries=tuple(got), priority=priority, period=period or None,
        catalog_path=catalog_path, catalog_hash=catalog.get("hash"),
        checkpoint_dir=checkpoint_dir, base_url=base_url, endpoints=ep,
        budget=budget_cfg, order=tuple(order),
        notifications_enabled=notif_enabled,
        webhook_url=webhook_url, webhook_url_file=webhook_url_file,
        notify_timeout=notify_timeout, watch=watch,
        minimum_valid_replicates_by_country=dict(minimums),
        error_protocol_by_country=clean_policies,
        prompt_corrections_file=correction_file,
        weekly_countries=weekly_countries,
        allow_existing_week_batch=allow_existing)


def load_config(path: str) -> MonitorConfig:
    with open(path, "r", encoding="utf-8") as f:
        d = json.load(f)
    return load_config_dict(d)


# Reexport para conveniencia de consumidores (documental).
FATAL_CODES_REFERENCE = {"http": FATAL_HTTP, "task": FATAL_TASK, "retryable_http": RETRYABLE_HTTP}
