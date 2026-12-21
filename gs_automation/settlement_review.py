"""Revisión SOLO LECTURA + liquidación auditable de reservas de un país cerrado.

Generaliza ``validation/closed_run_reserve_review_20261020/audit.py`` (oct-2026)
a cualquier periodo (mensual ``YYYY-MM`` o semanal ``YYYY-Www``) y país, y la
encadena con el mecanismo existente ``closed_run_settlement``:

1. ``build_review``: relee el journal (sin reparar índices), verifica por intento
   el recibo original archivado (task id del proveedor, costo del cuerpo original
   = costo del journal = costo del recibo) y escribe ``review.json`` +
   ``attempts_audit.json`` FUERA del directorio de estado. No modifica el estado
   (lo comprueba con hashes antes/después).
2. ``settle``: ``closed_run_settlement.apply_settlement`` (re-verifica TODO con
   el lock del colector y agrega UN evento ``reviewed_cost_settlement``).
   Sólo libera ``reserva − costo confirmado`` de intentos con evidencia; los
   intentos sin costo conocido, con error de archivo o desviación no revisada
   quedan PROTEGIDOS (siguen contando su reserva).
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path


def _money(value):
    if value is None or isinstance(value, bool):
        raise ValueError('Unknown/invalid cost')
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError('Unknown/invalid cost')
    return amount


def _hashes(state: Path):
    return {p.relative_to(state).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in state.rglob('*') if p.is_file() and p.name != 'run.lock'}


def _verify_receipt(period, key, attempt, record, outcomes, archive):
    if record.get('reported') is None:
        return False, 'missing_per_attempt_reported_cost', None
    if record.get('archive_error'):
        return False, 'archive_error_block', None
    if (_money(record['reported']) > _money(record['reserved']) and
            _money(record.get('reviewed_bound', 0)) < _money(record['reported'])):
        return False, 'unreviewed_cost_deviation', None
    if len(outcomes) != 1:
        return False, 'outcome_not_uniquely_attributable', None
    receipt = outcomes[0].get('receipt') or {}
    reference = receipt.get('archive_reference')
    if not reference:
        return False, 'missing_original_response', None
    try:
        if (reference.get('period') != period or reference.get('unit_key') != key
                or reference.get('attempt') != attempt):
            return False, 'archive_reference_identity_mismatch', None
        doc = archive.load(reference)
        if any([doc.get('period') != period, doc.get('unit_key') != key,
                doc.get('attempt') != attempt, doc.get('country') != record['country'],
                doc.get('engine') != record['engine']]):
            return False, 'archive_document_identity_mismatch', None
        if _money(receipt.get('reported_cost_usd')) != _money(record['reported']):
            return False, 'journal_receipt_cost_mismatch', None
        if _money((doc.get('receipt') or {}).get('reported_cost_usd')) != _money(record['reported']):
            return False, 'archive_receipt_cost_mismatch', None
        body = json.loads(doc['body'])
        tasks = body.get('tasks') or []
        if len(tasks) != 1:
            return False, 'provider_task_not_unique', None
        provider_id = receipt.get('provider_task_id')
        if (not provider_id or tasks[0].get('id') != provider_id
                or (doc.get('receipt') or {}).get('provider_task_id') != provider_id):
            return False, 'provider_task_identity_mismatch', None
        values = [_money(o['cost']) for o in (body, tasks[0]) if o.get('cost') is not None]
        if not values or max(values) != _money(record['reported']):
            return False, 'original_provider_cost_mismatch', None
        return True, 'verified_original_receipt', {
            'provider_task_id': provider_id, 'archive_path': reference['path'],
            'archive_sha256': reference['sha256'], 'reported_cost_usd': str(max(values))}
    except (ValueError, KeyError, TypeError, InvalidOperation):
        return False, 'malformed_cost_evidence', None
    except Exception as exc:                       # archivo ilegible, etc.
        return False, 'archive_load_failure:' + type(exc).__name__, None


def build_review(state_dir, period, country, out_dir):
    """Revisión read-only. Escribe review.json/attempts_audit.json en out_dir."""
    from .ledger import SpendLedger
    from .periods import is_valid_period
    from .response_archive import ResponseArchive
    if not is_valid_period(period):
        raise ValueError('periodo inválido')
    state = Path(state_dir)
    out = Path(out_dir)
    if out.resolve() == state.resolve() or state.resolve() in out.resolve().parents:
        raise ValueError('La revisión se escribe FUERA del directorio de estado')
    before = _hashes(state)
    journal = state / f'ledger-{period}.jsonl'
    events = [json.loads(line) for line in journal.read_text(encoding='utf-8').splitlines() if line.strip()]
    ledger = SpendLedger(str(state))
    rebuilt = ledger._rebuild(period)
    index = state / f'ledger-{period}.index.json'
    if index.exists() and json.loads(index.read_text(encoding='utf-8')) != rebuilt:
        raise RuntimeError('Journal/índice no coinciden; revisar sin liquidar')
    reserves, outcomes = {}, defaultdict(list)
    for ev in events:
        ident = (ev.get('unit_key'), int(ev.get('attempt') or 0))
        if ev['kind'] == 'reserve':
            if ident in reserves:
                raise RuntimeError('Reserva duplicada')
            reserves[ident] = ev
        elif ev['kind'] == 'outcome':
            outcomes[ident].append(ev)
    archive = ResponseArchive(str(state / 'responses'))
    closed = (state / f'published-{period}-{country}.json').exists()
    already = {json.dumps([a['unit_key'], a['attempt']], separators=(',', ':'))
               for ev in events if ev['kind'] == 'reviewed_cost_settlement'
               for a in ev['plan']['adjustments']}
    details, provider_ids = [], []
    rep = {'closed': closed, 'attempts': 0, 'known_cost_attempts': 0,
           'archive_verified_attempts': 0, 'protected_attempts': 0,
           'budget_usage_usd': Decimal(0), 'known_reported_cost_usd': Decimal(0),
           'candidate_release_usd': Decimal(0), 'reasons': Counter()}
    for (key, attempt), _res in reserves.items():
        ident = json.dumps([key, attempt], separators=(',', ':'))
        record = rebuilt['cost_records'][ident]
        if record['country'] != country:
            continue
        ok, reason, proof = _verify_receipt(period, key, attempt, record, outcomes[(key, attempt)], archive)
        if not closed:
            ok, reason = False, 'country_not_closed'
        guard = _money(record['guard'])
        reported = _money(record['reported']) if record.get('reported') is not None else None
        if ok and ident in already:
            ok, reason = False, 'already_settled'
        release = max(Decimal(0), guard - reported) if ok else Decimal(0)
        if ok and release == 0:
            ok, reason = False, 'no_surplus'
        if ok:
            provider_ids.append(proof['provider_task_id'])
        rep['attempts'] += 1
        rep['known_cost_attempts'] += int(reported is not None)
        rep['archive_verified_attempts'] += int(ok)
        rep['protected_attempts'] += int(not ok and reason not in ('already_settled', 'no_surplus'))
        rep['budget_usage_usd'] += guard
        rep['known_reported_cost_usd'] += reported or Decimal(0)
        rep['candidate_release_usd'] += release
        rep['reasons'][reason] += 1
        details.append({'country': country, 'engine': record['engine'], 'unit_key': key,
                        'attempt': attempt, 'guard_usd': str(guard),
                        'reported_cost_usd': str(reported) if reported is not None else None,
                        'eligible_for_reviewed_settlement': ok, 'reason': reason,
                        'candidate_release_usd': str(release), 'proof': proof})
    if len(provider_ids) != len(set(provider_ids)):
        raise RuntimeError('Task id del proveedor repetido: no se libera evidencia duplicada')
    after = _hashes(state)
    if before != after:
        raise RuntimeError('El estado cambió durante la revisión read-only')
    report = {'checked_at': datetime.now(timezone.utc).isoformat(), 'period': period,
              'mode': 'read_only_review_no_settlement',
              'journal_sha256': before[f'ledger-{period}.jsonl'],
              'index_matches_journal': True, 'countries': {country: rep},
              'attempts_reviewed': len(details),
              'budget_usage_period_usd': str(_money(rebuilt['spent'])),
              'candidate_release_usd': str(rep['candidate_release_usd']),
              'settlement_applied': False, 'ledger_writes': 0, 'external_requests': 0,
              'production_state_unchanged': True}
    out.mkdir(parents=True, exist_ok=False)
    (out / 'attempts_audit.json').write_text(json.dumps(details, ensure_ascii=False, indent=2), encoding='utf-8')
    (out / 'review.json').write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    return json.loads(json.dumps(report, default=str))


def settle(state_dir, period, country, reviews_root, *, reason, approved=True, now=None):
    """Revisión + aplicación auditable. Devuelve dict; nunca libera sin evidencia."""
    from .closed_run_settlement import apply_settlement
    from .ledger import SpendLedger
    now = now or datetime.now(timezone.utc)
    out = Path(reviews_root) / f"{period}-{country}-{now.strftime('%Y%m%dT%H%M%SZ')}"
    review = build_review(state_dir, period, country, out)
    release = Decimal(review['candidate_release_usd'])
    before = SpendLedger(str(state_dir))._rebuild(period)['spent']
    if release <= 0:
        return {'applied': False, 'reason': 'sin excedente verificable', 'review_dir': str(out),
                'review': review, 'budget_before_usd': before, 'budget_after_usd': before}
    result = apply_settlement(str(state_dir), str(out / 'review.json'), period=period,
                              country=country, approved=approved,
                              expected_release_usd=str(release), reason=reason)
    after = SpendLedger(str(state_dir))._rebuild(period)['spent']
    rec = {'applied': bool(result.get('applied')), 'result': result, 'review_dir': str(out),
           'released_usd': str(release), 'budget_before_usd': before, 'budget_after_usd': after,
           'protected_attempts': review['countries'][country]['protected_attempts']}
    (out / 'application.json').write_text(json.dumps(rec, ensure_ascii=False, indent=2, default=str),
                                          encoding='utf-8')
    return rec


def main(argv=None):
    import argparse
    import os
    root = Path(__file__).resolve().parents[1]
    p = argparse.ArgumentParser(description='Liquidación auditable de reservas (país cerrado)')
    p.add_argument('--state', default=str(root / 'state' / 'production'))
    p.add_argument('--reviews-root', default=str(root / 'state' / 'settlement_reviews'))
    p.add_argument('--period', required=True)
    p.add_argument('--country', required=True)
    g = p.add_mutually_exclusive_group()
    g.add_argument('--review-only', action='store_true', help='[defecto] sólo revisión read-only')
    g.add_argument('--apply', action='store_true', help='aplica la liquidación (requiere --reason)')
    p.add_argument('--reason', default=None)
    a = p.parse_args(argv)
    country = a.country.strip().upper()
    if a.apply:
        if not a.reason:
            p.error('--apply requiere --reason (motivo auditable)')
        out = settle(a.state, a.period, country, a.reviews_root, reason=a.reason)
    else:
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        out = build_review(a.state, a.period, country,
                           Path(a.reviews_root) / f'{a.period}-{country}-{stamp}-review')
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
