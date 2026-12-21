"""Ledger durable de gasto: tope acumulado, reserva PREVIA y reintentos.

Modelo
------
Cada INTENTO de llamada pagada se **pre-carga** (se reserva su costo) ANTES de
que salga la petición HTTP. Así el tope mensual se respeta aunque:

  * el proceso muera a mitad de una llamada;
  * el resultado sea DESCONOCIDO (timeout): el proveedor puede haber facturado,
    por lo que **no se reembolsa** (política conservadora);
  * la reanudación ocurra en otro proceso: el ledger se relee del disco.

El acumulado sólo baja con una prueba explícita: una petición nunca enviada
(`settle_not_charged`) o la conciliación revisada del excedente de una corrida
cerrada (`reviewed_cost_settlement`). Un timeout no demuestra ausencia de cobro.
La conciliación preserva cargos, reservas históricas e intentos; nunca se aplica
por prioridad ni automáticamente al publicar un país.

Formato en disco: JSONL append-only (`ledger-<period>.jsonl`) + índice atómico
(`ledger-<period>.index.json`) para lecturas rápidas y consistentes.
"""

from __future__ import annotations

import json
import hashlib
import math
import os
import tempfile
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from typing import Dict, Optional

_OUTCOME_UNKNOWN = {"timeout", "timeout_unknown", "unknown", "transport_unknown"}


class BudgetExceeded(RuntimeError):
    """El tope acumulado (mensual) se agotaría con esta reserva. Fail-closed."""


class CostDeviation(BudgetExceeded):
    """A provider charge exceeded its reservation; explicit review is required."""


class LedgerCorrupt(RuntimeError):
    """A damaged journal must not silently free the paid budget."""


class EvidenceUnavailable(RuntimeError):
    """A paid response could not be archived; no automatic paid continuation."""


def _atomic_write(path: str, data: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".swp")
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


def _minute_key(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")


class SpendLedger:
    def __init__(self, directory: str):
        self.dir = directory
        os.makedirs(self.dir, exist_ok=True)

    # ── rutas ────────────────────────────────────────────────────────────
    def _jsonl(self, period: str) -> str:
        return os.path.join(self.dir, f"ledger-{period}.jsonl")

    def _index(self, period: str) -> str:
        return os.path.join(self.dir, f"ledger-{period}.index.json")

    # ── lectura ──────────────────────────────────────────────────────────
    def _load(self, period: str) -> dict:
        idx = self._index(period)
        if os.path.isfile(idx):
            try:
                with open(idx, "r", encoding="utf-8") as f:
                    state = json.load(f)
                    journal_size = os.path.getsize(self._jsonl(period)) if os.path.isfile(self._jsonl(period)) else 0
                    version = state.get('accounting_version')
                    if version in (2, 3) and state.get('journal_bytes') == journal_size:
                        if version == 2:
                            return state
                        with open(self._jsonl(period), 'rb') as journal:
                            if hashlib.sha256(journal.read()).hexdigest() == state.get('journal_sha256'):
                                return state
            except Exception:
                pass
        return self._rebuild(period)

    def _rebuild(self, period: str) -> dict:
        state = self._empty()
        path = self._jsonl(period)
        digest = hashlib.sha256()
        if os.path.isfile(path):
            with open(path, "rb") as f:
                for number, raw in enumerate(f, 1):
                    if not raw.strip():
                        digest.update(raw)
                        continue
                    try:
                        entry = json.loads(raw.decode('utf-8'))
                        if entry.get('kind') == 'reviewed_cost_settlement':
                            plan = entry.get('plan') or {}
                            if plan.get('period') != period or plan.get('source_journal_sha256') != digest.hexdigest():
                                raise LedgerCorrupt('Settlement is not bound to this exact journal prefix')
                        self._apply(state, entry)
                    except LedgerCorrupt:
                        raise
                    except Exception as exc:
                        raise LedgerCorrupt(f'Invalid budget journal at line {number}; no new calls permitted') from exc
                    digest.update(raw)
        state['journal_bytes'] = os.path.getsize(path) if os.path.isfile(path) else 0
        if state.get('accounting_version') == 3:
            state['journal_sha256'] = digest.hexdigest()
        return state

    @staticmethod
    def _empty() -> dict:
        return {"spent": 0.0, "entries": 0, "by_country": {}, "by_minute": {},
                "attempts": {}, "units": {}, "unknown": [],
                "accounting_version": 2, "journal_bytes": 0, "cost_records": {}}

    @staticmethod
    def _apply(state: dict, entry: dict) -> None:
        amount = float(entry.get("amount") or 0.0)
        kind = entry.get("kind")
        unit_key = entry.get("unit_key")
        identity = json.dumps([unit_key, int(entry.get('attempt') or 0)], separators=(',', ':'))
        if kind == 'reviewed_cost_settlement':
            from .closed_run_settlement import replay_settlement
            replay_settlement(state, entry)
            return
        if kind == 'cost_review':
            record = state['cost_records'].get(identity)
            if record is None:
                raise LedgerCorrupt('Cost review does not match a reserved attempt')
            record['reviewed_bound'] = float(entry['approved_reservation_usd'])
            record['review_reason'] = entry['reason']
            return
        if kind == 'outcome':
            cost_record = state['cost_records'].get(identity)
            if cost_record is None:
                cost_record = {'reserved': 0.0, 'guard': 0.0, 'reported': None,
                               'country': entry.get('country'), 'engine': None}
                state['cost_records'][identity] = cost_record
            receipt = entry.get('receipt') or {}
            if receipt.get('archive_error'):
                cost_record['archive_error'] = True
            raw_cost = receipt.get('reported_cost_usd')
            try:
                cost = Decimal(str(raw_cost)) if raw_cost is not None and not isinstance(raw_cost, bool) else None
                if cost is not None and (not cost.is_finite() or cost < 0):
                    cost = None
            except (InvalidOperation, ValueError, TypeError):
                cost = None
            if cost is not None:
                previous = cost_record['reported']
                reported = max(float(cost), float(previous)) if previous is not None else float(cost)
                cost_record['reported'] = reported
                delta = max(0.0, reported - cost_record['guard'])
                cost_record['guard'] += delta
                state['spent'] += delta
                c = cost_record.get('country')
                if c:
                    state['by_country'][c] = state['by_country'].get(c, 0.0) + delta
                minute = entry.get('minute')
                if minute:
                    state['by_minute'][minute] = state['by_minute'].get(minute, 0.0) + delta
            if entry.get('outcome') in _OUTCOME_UNKNOWN and unit_key not in state['unknown']:
                state['unknown'].append(unit_key)
            return
        if kind == "settle_not_charged":
            cost_record = state['cost_records'].get(identity)
            if cost_record is not None:
                cost_record['reserved'] = max(0.0, cost_record['reserved'] - amount)
                cost_record['guard'] = max(0.0, cost_record['guard'] - amount)
                if cost_record['reserved'] == 0:
                    cost_record['reported'] = 0.0
                    cost_record['not_charged'] = True
            # única vía legítima de reducir: resta lo reservado para ese intento
            state["spent"] = max(0.0, state["spent"] - amount)
            state["entries"] = max(0, state["entries"] - 1)
            c = entry.get("country")
            if c:
                state["by_country"][c] = max(0.0, state["by_country"].get(c, 0.0) - amount)
            if unit_key:
                u = state["units"].setdefault(unit_key, {"reserved": 0.0, "attempts": 0})
                u["reserved"] = max(0.0, u["reserved"] - amount)
                u["attempts"] = max(0, u["attempts"] - 1)
                state["attempts"][unit_key] = u["attempts"]
            return

        state["spent"] += amount
        state["entries"] += 1
        c = entry.get("country")
        if c:
            state["by_country"][c] = state["by_country"].get(c, 0.0) + amount
        mk = entry.get("minute")
        if mk:
            state["by_minute"][mk] = state["by_minute"].get(mk, 0.0) + amount
        if unit_key:
            if kind == 'reserve':
                state['cost_records'][identity] = {'reserved': amount, 'guard': amount,
                    'reported': None, 'country': c, 'engine': entry.get('engine')}
            u = state["units"].setdefault(unit_key, {"reserved": 0.0, "attempts": 0})
            u["reserved"] += amount
            if kind == "reserve":
                u["attempts"] += 1
            state["attempts"][unit_key] = u["attempts"]
            if entry.get("outcome") in _OUTCOME_UNKNOWN and unit_key not in state["unknown"]:
                state["unknown"].append(unit_key)

    # ── consultas ────────────────────────────────────────────────────────
    def spent(self, period: str) -> float:
        return float(self._load(period)["spent"])

    def periods(self) -> list:
        """Periodos con journal en este directorio (mensuales y semanales)."""
        import re
        from .periods import is_valid_period
        out = []
        for name in sorted(os.listdir(self.dir)) if os.path.isdir(self.dir) else []:
            m = re.fullmatch(r"ledger-(.+)\.jsonl", name)
            if m and is_valid_period(m.group(1)):
                out.append(m.group(1))
        return out

    def spent_in_month(self, month: str, extra_periods=()) -> float:
        """Gasto AGREGADO del mes: periodo mensual + semanas cuyo lunes cae en él."""
        from .periods import month_of
        periods = set(self.periods()) | set(extra_periods)
        return sum(self.spent(p) for p in periods if month_of(p) == month)

    def spent_in_month_by_countries(self, month: str, countries, extra_periods=()) -> float:
        """Como spent_in_month pero sólo para `countries` (by_country ya neto de liquidaciones)."""
        from .periods import month_of
        wanted = {str(c).upper() for c in countries}
        periods = set(self.periods()) | set(extra_periods)
        return sum(v for p in periods if month_of(p) == month
                   for c, v in self.spent_by_country(p).items() if c.upper() in wanted)

    def budget_breakdown(self, period: str) -> Dict[str, float]:
        """Uso de presupuesto = confirmado liquidado + reservas abiertas.

        * confirmed_settled: intentos cuyo guard ya es el costo reportado
          (liquidados por ``reviewed_cost_settlement``).
        * open_reservations: el resto (reserva de peor caso aún no liquidada,
          incluidos costos desconocidos, que siguen protegidos).
        """
        st = self._load(period)
        settled = sum(r['guard'] for r in st['cost_records'].values() if r.get('settlement_id'))
        spent = float(st['spent'])
        return {'budget_used_usd': spent, 'confirmed_settled_usd': settled,
                'open_reservations_usd': max(0.0, spent - settled),
                'reported_cost_known_usd': sum(r['reported'] for r in st['cost_records'].values()
                                               if r['reported'] is not None)}

    def month_breakdown(self, month: str, extra_periods=()) -> Dict[str, object]:
        from .periods import month_of
        periods = sorted(p for p in set(self.periods()) | set(extra_periods) if month_of(p) == month)
        per = {p: self.budget_breakdown(p) for p in periods}
        tot = {k: sum(v[k] for v in per.values()) for k in
               ('budget_used_usd', 'confirmed_settled_usd', 'open_reservations_usd', 'reported_cost_known_usd')}
        return {'month': month, 'periods': per, **tot}

    def spent_by_country(self, period: str) -> Dict[str, float]:
        return dict(self._load(period)["by_country"])

    def spent_by_minute(self, period: str) -> Dict[str, float]:
        return dict(self._load(period)["by_minute"])

    def attempts(self, period: str, unit_key: str) -> int:
        return int(self._load(period)["attempts"].get(unit_key, 0))

    def reservation_without_outcome(self, period: str, unit_key: str) -> bool:
        """True si hay una reserva sin desenlace (el proceso murió a mitad)."""
        path = self._jsonl(period)
        if not os.path.isfile(path):
            return False
        reserved, outcomes = set(), set()
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry.get("unit_key") != unit_key:
                    continue
                attempt = int(entry.get("attempt") or 0)
                kind = entry.get("kind")
                if kind == "reserve":
                    reserved.add(attempt)
                elif kind == "outcome":
                    outcomes.add(attempt)
        return bool(reserved - outcomes)

    def dangling_attempts(self, period: str) -> list:
        """[(unit_key, attempt)] con reserva y SIN desenlace (una sola pasada)."""
        path = self._jsonl(period)
        if not os.path.isfile(path):
            return []
        reserved, outcomes = {}, set()
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                kind = entry.get("kind")
                if kind not in ("reserve", "outcome"):
                    continue
                ident = (entry.get("unit_key"), int(entry.get("attempt") or 0))
                if kind == "reserve":
                    reserved[ident] = True
                else:
                    outcomes.add(ident)
        return sorted(i for i in reserved if i not in outcomes)

    def reserved(self, period: str, unit_key: str) -> float:
        return float(self._load(period)["units"].get(unit_key, {}).get("reserved", 0.0))

    def unknown_units(self, period: str) -> set:
        return set(self._load(period)["unknown"])

    def remaining(self, period: str, cap: float) -> float:
        return max(0.0, float(cap) - self.spent(period))

    def cost_deviations(self, period: str) -> list:
        state = self._load(period)
        return [dict(record, unit_key=json.loads(key)[0], attempt=json.loads(key)[1])
                for key, record in state['cost_records'].items()
                if record['reported'] is not None
                and record['reported'] > record['reserved'] + 1e-12
                and record.get('reviewed_bound', 0.0) + 1e-12 < record['reported']]

    def reviewed_reservation_floor(self, period, engine):
        return max((r.get('reviewed_bound', 0.0)
                    for r in self._load(period)['cost_records'].values()
                    if r.get('engine') == engine), default=0.0)

    def evidence_failures(self, period):
        return [dict(record, unit_key=json.loads(key)[0], attempt=json.loads(key)[1])
                for key, record in self._load(period)['cost_records'].items()
                if record.get('archive_error')]

    def review_cost_deviation(self, period, unit_key, attempt, *, approved_reservation_usd, reason):
        """Explicit operator review. Never resets costs, attempts or unrelated pauses."""
        state = self._load(period)
        identity = json.dumps([unit_key, int(attempt)], separators=(',', ':'))
        record = state['cost_records'].get(identity)
        bound = float(approved_reservation_usd)
        pending = any(r['unit_key'] == unit_key and r['attempt'] == attempt for r in self.cost_deviations(period))
        if (not pending or record is None or not math.isfinite(bound)
                or isinstance(approved_reservation_usd, bool)
                or record['reported'] is None or bound + 1e-12 < record['reported']
                or not isinstance(reason, str) or not reason.strip()):
            raise ValueError('Review requires an unresolved deviation, adequate reservation and explicit reason')
        from .sanitize import sanitize_text
        entry = {'kind': 'cost_review', 'unit_key': unit_key, 'attempt': int(attempt),
                 'amount': 0.0, 'approved_reservation_usd': bound,
                 'reason': sanitize_text(reason, max_len=1000),
                 'ts': datetime.now(timezone.utc).isoformat()}
        self._apply(state, entry)
        self._append(period, entry, state)

    def summary(self, period: str) -> dict:
        st = self._load(period)
        records = list(st['cost_records'].values())
        unknown = [r for r in records if r['reported'] is None]
        return {"spent": st["spent"], "entries": st["entries"],
                "by_country": dict(st["by_country"]),
                "by_minute": dict(st["by_minute"]),
                "unknown_units": sorted(st["unknown"]),
                'budget_used_usd': st['spent'],
                'reserved_usd': sum(r['reserved'] for r in records),
                'reported_cost_known_usd': sum(r['reported'] for r in records if r['reported'] is not None),
                'reported_cost_complete': not unknown,
                'cost_unknown_attempts': len(unknown),
                'unknown_reserved_usd': sum(r['reserved'] for r in unknown),
                'reviewed_release_usd': sum(float(s['released_usd']) for s in st.get('reviewed_settlements', {}).values()),
                'reviewed_settlements': len(st.get('reviewed_settlements', {})),
                'unreviewed_cost_deviations': self.cost_deviations(period)}

    # ── escritura ────────────────────────────────────────────────────────
    def _append(self, period: str, entry: dict, state: dict) -> None:
        with open(self._jsonl(period), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        state['journal_bytes'] = os.path.getsize(self._jsonl(period))
        if state.get('accounting_version') == 3:
            with open(self._jsonl(period), 'rb') as journal:
                state['journal_sha256'] = hashlib.sha256(journal.read()).hexdigest()
        _atomic_write(self._index(period), json.dumps(state, ensure_ascii=False))

    def reserve(self, period: str, unit_key: str, country: str, engine: str,
                amount: float, attempt: int, *, cap: Optional[float] = None,
                now: Optional[datetime] = None) -> float:
        """Pre-carga el costo de UN intento ANTES de la llamada HTTP.

        Devuelve el nuevo total. Si `cap` está dado y la reserva lo superaría,
        lanza `BudgetExceeded` SIN escribir nada (el total no cambia).
        """
        now = now or datetime.now(timezone.utc)
        if isinstance(amount, bool):
            raise ValueError('amount must be a finite nonnegative number')
        amount = float(amount)
        if not math.isfinite(amount) or amount < 0:
            raise ValueError('amount must be a finite nonnegative number')
        if cap is not None and (not math.isfinite(float(cap)) or float(cap) < 0):
            raise ValueError('cap must be a finite nonnegative number')
        if self.cost_deviations(period):
            raise CostDeviation('Provider charge exceeded reservation; explicit review required before new calls')
        if self.evidence_failures(period):
            raise EvidenceUnavailable('Response archive failed; operator recovery required before new calls')
        state = self._load(period)
        floor = max((r.get('reviewed_bound', 0.0) for r in state['cost_records'].values()
                     if r.get('engine') == engine), default=0.0)
        identity = json.dumps([unit_key, int(attempt)], separators=(',', ':'))
        if identity in state['cost_records']:
            raise ValueError('This attempt is already reserved; refusing duplicate authorization')
        if amount + 1e-12 < floor:
            raise CostDeviation('Configured reservation is below the explicitly reviewed cost bound')
        projected = state["spent"] + amount
        if cap is not None and projected > float(cap) + 1e-12:
            raise BudgetExceeded(
                f"tope acumulado excedido: gastado {state['spent']:.6f} + "
                f"reserva {amount:.6f} > tope {float(cap):.6f} (intento {attempt} "
                f"de {unit_key})")
        entry = {
            "kind": "reserve", "ts": now.astimezone(timezone.utc).isoformat(),
            "minute": _minute_key(now), "unit_key": unit_key, "country": country,
            "engine": engine, "amount": amount, "attempt": int(attempt),
        }
        self._apply(state, entry)
        self._append(period, entry, state)
        return projected

    def record_outcome(self, period: str, unit_key: str, attempt: int,
                       outcome: str, *, now: Optional[datetime] = None,
                       receipt: Optional[dict] = None) -> None:
        """Registra el desenlace de un intento ya reservado.

        NUNCA reduce el total. Un resultado desconocido marca la unidad como
        incierta (posible doble cobro del proveedor) para cuarentena.
        """
        now = now or datetime.now(timezone.utc)
        state = self._load(period)
        entry = {
            "kind": "outcome", "ts": now.astimezone(timezone.utc).isoformat(),
            "minute": _minute_key(now), "unit_key": unit_key, "amount": 0.0,
            "attempt": int(attempt), "outcome": outcome,
        }
        if receipt is not None:
            entry['receipt'] = dict(receipt)
        if outcome in _OUTCOME_UNKNOWN and unit_key not in state["unknown"]:
            state["unknown"].append(unit_key)
        self._apply(state, entry)
        self._append(period, entry, state)

    def settle_not_charged(self, period: str, unit_key: str, attempt: int,
                           amount: Optional[float] = None, *,
                           now: Optional[datetime] = None) -> None:
        """Reembolso SÓLO con certeza de que la petición no se envió.

        `amount=None` reembolsa todo lo reservado para esa unidad. Jamás para
        timeouts/resultados desconocidos.
        """
        now = now or datetime.now(timezone.utc)
        state = self._load(period)
        if amount is None:
            identity = json.dumps([unit_key, int(attempt)], separators=(',', ':'))
            record = state['cost_records'].get(identity)
            amount = record['reserved'] if record is not None else None
        identity = json.dumps([unit_key, int(attempt)], separators=(',', ':'))
        record = state['cost_records'].get(identity)
        if record is None or record.get('settlement_id') or (record['reported'] is not None and record['reported'] > 0):
            raise ValueError('Cannot refund a missing reservation or a reported charge')
        if amount is None or not math.isfinite(float(amount)) or float(amount) < 0 or float(amount) > record['reserved'] + 1e-12:
            raise ValueError('Refund exceeds this attempt reservation')
        entry = {
            "kind": "settle_not_charged",
            "ts": now.astimezone(timezone.utc).isoformat(),
            "minute": _minute_key(now), "unit_key": unit_key, "amount": float(amount),
            "attempt": int(attempt),
        }
        self._apply(state, entry)
        self._append(period, entry, state)
