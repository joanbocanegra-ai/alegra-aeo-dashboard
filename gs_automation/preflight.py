"""Preflight fail-closed de saldo.

Antes de gastar un solo crédito pagado:
  1. GET gratuito /v3/appendix/user_data → saldo disponible.
  2. Cota superior conservadora del costo (precio × intentos × modificador).
  3. Exigir  balance >= cota + reserva  y  balance >= mínimo absoluto.

Cualquier dato faltante (saldo desconocido, precio ausente) ⇒ PreflightError.
No se inventan precios: si no hay config explícita, la carga de config ya falló.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict

from .config import MonitorConfig


class PreflightError(RuntimeError):
    """Preflight falló: NO ejecutar. Fail-closed."""


class PriceMismatch(PreflightError):
    """El precio devuelto por la API no coincide con la base documentada.

    Se RECHAZA en lugar de usar una tarifa recordada: una base distinta (o una
    forma de precios desconocida) invalida el tope de gasto.
    """


def find_cost(prices, path):
    """Localiza el primer `cost` numérico bajo `prices[path...]`.

    Recorre la ruta de claves y luego busca recursivamente un dict con `cost`.
    Devuelve None si no hay coincidencia (forma desconocida/cambiada).
    """
    node = prices
    for key in path or []:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]

    def _search(n):
        if isinstance(n, dict):
            if "cost" in n:
                try:
                    return float(n["cost"])
                except (TypeError, ValueError):
                    return None
            for v in n.values():
                found = _search(v)
                if found is not None:
                    return found
        elif isinstance(n, list):
            # Real user_data prices store cost entries in an array per priority.
            for v in n:
                found = _search(v)
                if found is not None:
                    return found
        return None

    return _search(node)


def reconcile_prices(user_data: dict, config) -> dict:
    """Reconcilia los precios REALES de `user_data.price` con la base documentada.

    Fail-closed: si hay rutas configuradas y el costo no aparece, o difiere de
    la base, o la cota efectiva no lo cubre → `PriceMismatch`.
    Si NO hay rutas configuradas, se reporta explícitamente que la
    reconciliación NO se hizo (no se afirma verificada).
    """
    paths = getattr(config.budget, "price_paths", {}) or {}
    bases = getattr(config.budget, "base_price_usd", {}) or {}
    if not paths:
        return {"checked": False,
                "reason": "sin config.budget.price_paths — reconciliación NO realizada"}

    prices = (user_data or {}).get("prices") or {}
    costs = {}
    for engine, path in paths.items():
        if engine not in bases:
            raise PriceMismatch(
                f"{engine}: hay price_paths pero no base_price_usd documentada")
        cost = find_cost(prices, path)
        if cost is None:
            raise PriceMismatch(
                f"{engine}: no se halló costo en price[{'.'.join(path)}] — "
                "forma de precios desconocida o cambiada (se rechaza)")
        if abs(cost - float(bases[engine])) > 1e-9:
            raise PriceMismatch(
                f"{engine}: base devuelta {cost} != base documentada "
                f"{bases[engine]} — tarifa cambiada (se rechaza)")
        eff = config.budget.price_per_call_usd.get(engine)
        if eff is None or eff + 1e-12 < cost:
            raise PriceMismatch(
                f"{engine}: cota efectiva {eff} no cubre la base devuelta {cost}")
        costs[engine] = cost
    return {"checked": True, "costs": costs}



@dataclass
class PreflightReport:
    ok: bool
    balance: float
    required: float
    upper_bound: float
    reserve: float
    currency: str
    calls_by_endpoint: Dict[str, int] = field(default_factory=dict)
    limits_present: bool = False
    limits_verified: bool = False
    limits_note: str = ""
    warnings: list = field(default_factory=list)

    def summary(self) -> str:
        lm = "límites verificados" if self.limits_verified else "límites NO verificados"
        return (f"saldo {self.balance:.4f} {self.currency} · "
                f"cota superior {self.upper_bound:.4f} · reserva {self.reserve:.4f} · "
                f"requerido {self.required:.4f} · {lm} · llamadas {self.calls_by_endpoint}")


def preflight(config: MonitorConfig, client, calls_by_endpoint: Dict[str, int],
              *, strict_limits: bool = False) -> PreflightReport:
    """Fail-closed sobre SALDO; HONESTO sobre LÍMITES.

    El saldo (`money.balance`) se exige siempre. Los límites (`money.limits`)
    se reportan, pero NO se afirman verificados sólo porque el saldo alcance:
    su estructura agrupa por día/minuto y por función, de modo que mapearlos a
    un endpoint concreto es ambiguo. Con `strict_limits=True`, un límite
    ausente/ambiguo BLOQUEA explícitamente en lugar de asumirse suficiente.
    """
    ud = client.get_user_data()          # FatalApiError propaga (abortar todo)
    balance = ud.get("balance")

    if balance is None:
        raise PreflightError("saldo desconocido (user_data.balance ausente) — fail-closed")

    upper = config.budget.upper_bound_usd(calls_by_endpoint)
    reserve = config.budget.reserve_usd
    required = config.budget.required_balance_usd(calls_by_endpoint)

    limits = ud.get("limits") or {}
    limits_present = bool(isinstance(limits, dict) and limits)
    warnings: list = []
    if limits_present:
        limits_note = ("money.limits recibido (agrupado por día/minuto y función) — "
                       "no se afirma que sea suficiente para este batch; un exceso "
                       "de límite produce 40203 y aborta.")
        warnings.append("límites presentes pero no verificados como suficientes")
    else:
        limits_note = ("money.limits ausente/vacío — saldo verificado, LÍMITES NO "
                       "verificados (no se afirma que el gasto esté permitido).")
    # Nunca se marca `limits_verified=True` a partir del saldo: exigiría un mapeo
    # fiable endpoint→límite que la API no ofrece de forma inequívoca.

    if strict_limits and not limits_present:
        raise PreflightError(
            "límites relevantes ausentes/ambiguos (money.limits) y strict_limits=True "
            "— se bloquea en lugar de asumir saldo suficiente")

    report = PreflightReport(
        ok=False, balance=float(balance), required=required, upper_bound=upper,
        reserve=reserve, currency=config.budget.currency,
        calls_by_endpoint=dict(calls_by_endpoint),
        limits_present=limits_present, limits_verified=False,
        limits_note=limits_note, warnings=warnings)

    if float(balance) < required:
        raise PreflightError(
            f"saldo insuficiente: {balance} < requerido {required:.4f} "
            f"(cota superior {upper:.4f} + reserva {reserve:.4f}) — abortado")

    report.ok = True
    return report
