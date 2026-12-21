"""Authorized, bounded Mexico 2026-11 exhausted-retry recovery (69 units, +2 attempts).

Joan's verbatim approval (20/11/2026 12:36 Bogotá, relayed by Rogelio; Vania asked
to consult him):
    "Apruebo 2 intentos adicionales solo para las 69 unidades de MX noviembre, monto
     máximo US$2, vía job de recuperación por unidad probado en seco primero. Si
     después quedan pares sin cobertura, publica MX marcándolos como cobertura
     insuficiente."

Pattern: same as `costa_rica_recovery_job.py` / `colombia_recovery_job.py`, an
additive subclass of `SequentialOrchestrator`; no shared module is modified.

Guarantees
----------
* Scope: period 2026-11, country MX only, exactly the 69 unit keys below.
* Global `budget.max_attempts` stays 2 (verified); the per-unit allowance is
  `ledger.attempts(key) + 2`, computed ONCE at first grant and persisted in
  `error-protocol-2026-11-MX.json` (`targeted_retry_authorizations[approval_id]`
  + `attempt_limits`). A restart only verifies it, never recomputes it.
* Transport must use `max_attempts=1` (no hidden internal retries).
* Own job cap US$2: every reservation for an approved unit beyond its pre-grant
  attempt count is summed from the durable ledger journal; a reservation that
  would push that sum over US$2 raises `BudgetExceeded` BEFORE it is written.
  The monthly cap (US$22) is enforced as usual by the inherited ledger gate.
* Never publishes (`do_publish=False` forced). Publication is a separate step
  (`finalize_country.py`).
* `--dry-run` sends no paid request and writes no state: it uses only the free
  `/v3/appendix/user_data` GET and the read-only DB readiness precheck.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

from .batchid import is_valid_batch_id
from .error_protocol import ErrorProtocol
from .ledger import BudgetExceeded, _atomic_write
from .notify import AlertDispatcher
from .planner import pending_units, unit_key
from .publish import rows_for_country
from .sequential import SequentialOrchestrator

PERIOD = '2026-11'
COUNTRY = 'MX'
ORDER = ('MX', 'CO', 'DO', 'CR')
OTHER_COUNTRIES = ('CO', 'DO', 'CR')
REQUIRED_PRIORITY = 'P1'
MONTHLY_CAP_USD = 22.0
JOB_CAP_USD = 2.0
DEFAULT_ATTEMPTS = 2
ADDITIONAL_ATTEMPTS_PER_UNIT = 2
MIN_VALID_REPLICATES = 2
TARGET_REPLICATES = 3
MX_POLICY = {'consecutive_limit': 20, 'window_failure_limit': None}
EXTRACTOR_VERSION = 'brand_extractor_v1.2'

# The 69 terminal failed units of logs/monthly/run-2026-11-MX-d.json (countries[0].missing).
APPROVED_UNIT_KEYS = (
    '2026-11|MX-021|MX|google_aio|r01',
    '2026-11|MX-021|MX|google_aio|r02',
    '2026-11|MX-023|MX|google_aio|r02',
    '2026-11|MX-026|MX|google_aio|r01',
    '2026-11|MX-028|MX|chatgpt_search|r02',
    '2026-11|MX-028|MX|google_aio|r02',
    '2026-11|MX-028|MX|google_aio|r03',
    '2026-11|MX-031|MX|google_aio|r02',
    '2026-11|MX-032|MX|google_aio|r01',
    '2026-11|MX-033|MX|google_aio|r02',
    '2026-11|MX-033|MX|google_aio|r03',
    '2026-11|MX-035|MX|google_aio|r03',
    '2026-11|MX-036|MX|google_aio|r01',
    '2026-11|MX-038|MX|google_aio|r01',
    '2026-11|MX-040|MX|google_aio|r01',
    '2026-11|MX-040|MX|google_aio|r02',
    '2026-11|MX-041|MX|google_aio|r01',
    '2026-11|MX-042|MX|google_aio|r03',
    '2026-11|MX-043|MX|google_aio|r03',
    '2026-11|MX-045|MX|google_aio|r02',
    '2026-11|MX-047|MX|google_aio|r02',
    '2026-11|MX-050|MX|google_aio|r03',
    '2026-11|MX-051|MX|google_aio|r02',
    '2026-11|MX-051|MX|google_aio|r03',
    '2026-11|MX-053|MX|google_aio|r03',
    '2026-11|MX-055|MX|google_aio|r02',
    '2026-11|MX-059|MX|google_aio|r01',
    '2026-11|MX-060|MX|google_aio|r02',
    '2026-11|MX-061|MX|google_aio|r02',
    '2026-11|MX-061|MX|google_aio|r03',
    '2026-11|MX-065|MX|google_aio|r03',
    '2026-11|MX-066|MX|google_aio|r03',
    '2026-11|MX-067|MX|google_aio|r02',
    '2026-11|MX-069|MX|google_aio|r03',
    '2026-11|MX-070|MX|google_aio|r02',
    '2026-11|MX-071|MX|google_aio|r02',
    '2026-11|MX-071|MX|google_aio|r03',
    '2026-11|MX-072|MX|google_aio|r01',
    '2026-11|MX-075|MX|google_aio|r01',
    '2026-11|MX-078|MX|google_aio|r01',
    '2026-11|MX-078|MX|google_aio|r02',
    '2026-11|MX-078|MX|google_aio|r03',
    '2026-11|MX-080|MX|google_aio|r02',
    '2026-11|MX-080|MX|google_aio|r03',
    '2026-11|MX-081|MX|google_aio|r01',
    '2026-11|MX-086|MX|google_aio|r02',
    '2026-11|MX-087|MX|google_aio|r03',
    '2026-11|MX-093|MX|google_aio|r02',
    '2026-11|MX-095|MX|google_aio|r03',
    '2026-11|MX-097|MX|google_aio|r03',
    '2026-11|MX-099|MX|google_aio|r01',
    '2026-11|MX-099|MX|google_aio|r02',
    '2026-11|MX-100|MX|google_aio|r01',
    '2026-11|MX-100|MX|google_aio|r02',
    '2026-11|MX-100|MX|google_aio|r03',
    '2026-11|MX-101|MX|google_aio|r01',
    '2026-11|MX-101|MX|google_aio|r02',
    '2026-11|MX-106|MX|google_aio|r03',
    '2026-11|MX-107|MX|google_aio|r01',
    '2026-11|MX-108|MX|google_aio|r02',
    '2026-11|MX-108|MX|google_aio|r03',
    '2026-11|MX-109|MX|google_aio|r01',
    '2026-11|MX-109|MX|google_aio|r02',
    '2026-11|MX-112|MX|google_aio|r01',
    '2026-11|MX-115|MX|google_aio|r02',
    '2026-11|MX-115|MX|google_aio|r03',
    '2026-11|MX-116|MX|google_aio|r01',
    '2026-11|MX-120|MX|google_aio|r02',
    '2026-11|MX-121|MX|google_aio|r02',
)

AUTH_VERSION = 1
AUTH_FIELDS = frozenset({
    'version', 'period', 'country', 'approval_id', 'config_sha256', 'catalog_hash',
    'batch_id', 'user_authorization', 'unit_keys', 'additional_attempts_per_unit',
    'job_cap_usd',
})
_HEX64 = re.compile(r'^[0-9a-f]{64}$')
_SHA256_PREFIXED = re.compile(r'^sha256:[0-9a-f]{64}$')


class RecoveryAuthorizationError(RuntimeError):
    """The recovery authorization is missing, inconsistent or tampered with."""


# ── approval payload ─────────────────────────────────────────────────────
def authorization_payload(authorization: dict) -> dict:
    if not isinstance(authorization, dict):
        raise RecoveryAuthorizationError('Authorization payload must be an object')
    return {key: authorization[key] for key in sorted(AUTH_FIELDS - {'approval_id'})}


def canonical_json(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def approval_digest(payload: dict) -> str:
    return hashlib.sha256(canonical_json(payload).encode('utf-8')).hexdigest()


def approval_id_for(payload: dict) -> str:
    return 'sha256:' + approval_digest(payload)


def make_authorization(*, config_sha256, catalog_hash, batch_id, user_authorization,
                       unit_keys=APPROVED_UNIT_KEYS, period=PERIOD, country=COUNTRY,
                       version=AUTH_VERSION) -> dict:
    payload = {
        'version': version, 'period': period, 'country': country,
        'config_sha256': config_sha256, 'catalog_hash': catalog_hash,
        'batch_id': batch_id, 'user_authorization': user_authorization,
        'unit_keys': sorted(unit_keys),
        'additional_attempts_per_unit': ADDITIONAL_ATTEMPTS_PER_UNIT,
        'job_cap_usd': JOB_CAP_USD,
    }
    payload['approval_id'] = approval_id_for(payload)
    return payload


def validate_authorization(authorization: dict) -> dict:
    if not isinstance(authorization, dict):
        raise RecoveryAuthorizationError('Authorization payload must be an object')
    if set(authorization) != AUTH_FIELDS:
        raise RecoveryAuthorizationError(
            'Authorization payload fields differ from version 1 (missing=%s, unexpected=%s)'
            % (sorted(AUTH_FIELDS - set(authorization)), sorted(set(authorization) - AUTH_FIELDS)))
    if type(authorization['version']) is not int or authorization['version'] != AUTH_VERSION:
        raise RecoveryAuthorizationError('Authorization version must be 1')
    if authorization['period'] != PERIOD:
        raise RecoveryAuthorizationError('Authorization period must be ' + PERIOD)
    if authorization['country'] != COUNTRY:
        raise RecoveryAuthorizationError('Authorization country must be MX')
    if not isinstance(authorization['config_sha256'], str) or not _HEX64.match(authorization['config_sha256']):
        raise RecoveryAuthorizationError('config_sha256 must be a lowercase sha256 hex digest')
    if not isinstance(authorization['catalog_hash'], str) or not _SHA256_PREFIXED.match(authorization['catalog_hash']):
        raise RecoveryAuthorizationError('catalog_hash must be "sha256:<64 hex>"')
    if not is_valid_batch_id(authorization['batch_id']):
        raise RecoveryAuthorizationError('batch_id must be the owned MX batch id')
    text = authorization['user_authorization']
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        raise RecoveryAuthorizationError('user_authorization must quote the explicit approval')
    keys = authorization['unit_keys']
    if (not isinstance(keys, list) or any(not isinstance(k, str) for k in keys)
            or keys != sorted(APPROVED_UNIT_KEYS)):
        raise RecoveryAuthorizationError(
            'unit_keys must be exactly the 69 authorized MX units in ascending order')
    if (type(authorization['additional_attempts_per_unit']) is not int
            or authorization['additional_attempts_per_unit'] != ADDITIONAL_ATTEMPTS_PER_UNIT):
        raise RecoveryAuthorizationError('additional_attempts_per_unit must be 2')
    cap = authorization['job_cap_usd']
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or float(cap) != JOB_CAP_USD:
        raise RecoveryAuthorizationError('job_cap_usd must be 2.0')
    supplied = authorization['approval_id']
    recomputed = approval_id_for(authorization_payload(authorization))
    if not isinstance(supplied, str) or not hmac.compare_digest(supplied, recomputed):
        raise RecoveryAuthorizationError('approval_id does not match the payload; the approval was altered')
    return copy.deepcopy(authorization)


def load_authorization_file(path) -> dict:
    try:
        document = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise RecoveryAuthorizationError('Approval file is not readable JSON') from exc
    return validate_authorization(document)


def load_recovery_config(path, *, authorization=None):
    """Load the config bound to the approved SHA256; frozen snapshot only (no fetch)."""
    if authorization is not None:
        authorization = validate_authorization(authorization)
    raw = Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if authorization is not None and not hmac.compare_digest(digest, authorization['config_sha256']):
        raise RecoveryAuthorizationError('Config file SHA256 does not match the approved config_sha256')
    try:
        document = json.loads(raw.decode('utf-8-sig'))
    except ValueError as exc:
        raise RecoveryAuthorizationError('Config file is not valid JSON') from exc
    from .monthly_catalog import resolve_document
    document, _info = resolve_document(document, allow_fetch=False)
    from .config import load_config_dict
    config = load_config_dict(document)
    config.config_file_sha256 = digest
    return config


# ── job-scoped spend cap (durable, from the ledger journal) ────────────────
class JobCapLedger:
    """Ledger proxy: refuses any reservation outside the approved keys or one that
    would push the job's cumulative reservations over `job_cap`.

    The job's reservations are the `reserve` entries of approved keys whose attempt
    number exceeds the pre-grant attempt count (`baseline[key]`). They are read from
    the durable journal on every call, so a restart cannot reset the job cap.
    """

    def __init__(self, inner, keys, job_cap=JOB_CAP_USD):
        self._inner = inner
        self._keys = frozenset(keys)
        self._job_cap = float(job_cap)
        self.baseline = None          # {key: attempts before the grant}; set by the job

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def job_reserved(self, period) -> float:
        if not self.baseline:
            return 0.0
        path = self._inner._jsonl(period)
        total = 0.0
        if not os.path.exists(path):
            return 0.0
        with open(path, encoding='utf-8') as stream:
            for line in stream:
                if not line.strip():
                    continue
                entry = json.loads(line)
                key = entry.get('unit_key')
                if (entry.get('kind') == 'reserve' and key in self._keys
                        and int(entry.get('attempt') or 0) > self.baseline.get(key, 0)):
                    total += float(entry.get('amount') or 0.0)
        return total

    def job_reported_cost(self, period) -> float:
        """Provider-reported cost of the job's attempts (sum of receipts)."""
        if not self.baseline:
            return 0.0
        path = self._inner._jsonl(period)
        total = 0.0
        if not os.path.exists(path):
            return 0.0
        with open(path, encoding='utf-8') as stream:
            for line in stream:
                if not line.strip():
                    continue
                entry = json.loads(line)
                key = entry.get('unit_key')
                if (entry.get('kind') == 'outcome' and key in self._keys
                        and int(entry.get('attempt') or 0) > self.baseline.get(key, 0)):
                    cost = (entry.get('receipt') or {}).get('reported_cost_usd')
                    if cost is not None:
                        total += float(cost)
        return total

    def reserve(self, period, unit_key, country, engine, amount, attempt, *, cap=None, now=None):
        if unit_key not in self._keys or country != COUNTRY or period != PERIOD:
            raise RecoveryAuthorizationError('Refusing to reserve outside the approved MX units: ' + str(unit_key))
        if self.baseline is None:
            raise RecoveryAuthorizationError('Job baseline missing; refusing to reserve')
        projected = self.job_reserved(period) + float(amount)
        if projected > self._job_cap + 1e-12:
            raise BudgetExceeded(
                'tope del job de recuperación MX excedido: reservas del job %.6f + %.6f > %.2f'
                % (projected - float(amount), float(amount), self._job_cap))
        return self._inner.reserve(period, unit_key, country, engine, amount, attempt,
                                   cap=cap, now=now)


class _RecoveryAlertDispatcher(AlertDispatcher):
    SUPPRESSED = frozenset({'secuencia_completa', 'alcance_autorizado_completo'})

    def dispatch(self, event, batch_id='', **summary):
        if event in self.SUPPRESSED:
            return {'sent': False, 'queued': False, 'skipped': 'recovery: no sequence notice'}
        return super().dispatch(event, batch_id, **summary)


class MexicoRecoveryOrchestrator(SequentialOrchestrator):
    """Bounded recovery of the 69 exhausted MX 2026-11 units; MX-only, never publishes."""

    job_cap_usd = JOB_CAP_USD

    def __init__(self, config, *, authorization, **kwargs):
        super().__init__(config, **kwargs)
        self.authorization = validate_authorization(authorization)
        self.recovery_keys = tuple(self.authorization['unit_keys'])
        self.recovery_key_set = frozenset(self.recovery_keys)
        self.payload_digest = approval_digest(authorization_payload(self.authorization))
        self.ledger = JobCapLedger(self.ledger, self.recovery_keys, self.job_cap_usd)

    def _modelo_detection_enabled(self) -> bool:
        # Job de recuperación: solo las unidades ya autorizadas; sin centinela extra.
        return False

    def _alerts(self):
        return _RecoveryAlertDispatcher(self.notifier, self.outbox)

    # ── scope ─────────────────────────────────────────────────────────
    def _check_scope(self):
        config, budget = self.config, self.config.budget
        problems = []
        if config.period != PERIOD:
            problems.append('period=%r' % config.period)
        if tuple(config.order) != ORDER:
            problems.append('order=%r' % (tuple(config.order),))
        if config.priority != REQUIRED_PRIORITY:
            problems.append('priority=%r' % config.priority)
        if set(config.countries) != set(ORDER):
            problems.append('countries=%r' % (tuple(config.countries),))
        if budget.monthly_spend_cap_usd != MONTHLY_CAP_USD:
            problems.append('monthly_spend_cap_usd=%r' % budget.monthly_spend_cap_usd)
        if int(budget.max_attempts) != DEFAULT_ATTEMPTS:
            problems.append('max_attempts=%r (global must stay 2)' % budget.max_attempts)
        if config.minimum_valid_replicates_by_country.get(COUNTRY) != MIN_VALID_REPLICATES:
            problems.append('MX replica minimum is not 2')
        if config.error_protocol_by_country.get(COUNTRY) != MX_POLICY:
            problems.append('MX error protocol is not 20 consecutive / no window')
        if getattr(config, 'config_file_sha256', None) != self.authorization['config_sha256']:
            problems.append('config file digest is not the approved one')
        if problems:
            raise RecoveryAuthorizationError('Recovery scope differs from the approved MX constraints: '
                                             + '; '.join(problems))
        from update_db import BRAND_EXTRACTOR_VERSION
        if BRAND_EXTRACTOR_VERSION != EXTRACTOR_VERSION:
            raise RecoveryAuthorizationError('Recovery requires brand extractor v1.2')

    def _assert_manifest_binding(self, manifest):
        if self.authorization['catalog_hash'] != manifest.catalog_hash:
            raise RecoveryAuthorizationError('The approved catalog_hash does not match the frozen snapshot')
        if self.config.catalog_hash and self.config.catalog_hash != manifest.catalog_hash:
            raise RecoveryAuthorizationError('config.catalog.hash differs from the built manifest')
        self.checkpoint.assert_manifest(manifest.period, manifest.catalog_hash,
                                        {'units': len(manifest.units)})
        mx_units = [u for u in manifest.units if u['country_iso'] == COUNTRY]
        keys = {unit_key(u) for u in mx_units}
        absent = sorted(self.recovery_key_set - keys)
        if absent:
            raise RecoveryAuthorizationError('Approved units absent from the manifest: ' + ', '.join(absent))
        groups = Counter((u['prompt_id'], u['model_source']) for u in mx_units)
        off = sorted(k for k, n in groups.items() if n != TARGET_REPLICATES)
        if off:
            raise RecoveryAuthorizationError('MX target is 3 replicas per prompt/engine')
        return mx_units

    def _owned_batch(self, manifest):
        if self.allocator is None:
            raise RecoveryAuthorizationError('An allocator with the owned MX batch is required')
        batch = self.allocator.get(manifest.period, COUNTRY)
        if not batch or self.allocator.owner_of(batch) != (manifest.period, COUNTRY):
            raise RecoveryAuthorizationError('An existing MX-owned batch is required')
        if batch != self.authorization['batch_id']:
            raise RecoveryAuthorizationError('The approved batch_id is not the batch owned by MX')
        return batch

    def _assert_readiness(self, manifest, batch):
        if self.db is None or not hasattr(self.db, 'readiness_precheck'):
            raise RecoveryAuthorizationError('A read-only DB readiness precheck is required')
        preview, _ = rows_for_country(manifest, self.checkpoint, manifest.period, COUNTRY, batch)
        readiness = self.db.readiness_precheck(preview)
        if not isinstance(readiness, dict) or readiness.get('ready') is not True:
            raise RecoveryAuthorizationError('Read-only DB readiness failed; no new attempt was made')

    def _gates(self):
        """Every check that must hold before any extension or paid call. Read-only."""
        self._check_scope()
        if self.client is None:
            raise RecoveryAuthorizationError('Recovery requires an API client')
        manifest = self._build_manifest()
        self._verify_catalog_hash(manifest)
        mx_units = self._assert_manifest_binding(manifest)
        period = manifest.period
        for iso in OTHER_COUNTRIES:
            if not self.checkpoint.is_country_published(period, iso):
                raise RecoveryAuthorizationError(iso + ' must already be published; recovery never measures it')
        if self.checkpoint.is_country_published(period, COUNTRY):
            return manifest, None, None, None
        if self.ledger.cost_deviations(period) or self.ledger.evidence_failures(period):
            raise RecoveryAuthorizationError('Unresolved cost/evidence guard; no new requests')
        protocol = ErrorProtocol(self.config.checkpoint_dir, period, COUNTRY,
                                 **self.config.error_protocol_by_country[COUNTRY])
        if protocol.pause:
            raise RecoveryAuthorizationError('An active error pause requires its own authorization')
        prepared = self.prepare()
        plan = (prepared.get('countries') or {}).get(COUNTRY) or {}
        if not plan.get('budget_ok') or not plan.get('balance_ok'):
            raise RecoveryAuthorizationError('Insufficient balance or monthly budget headroom')
        batch = self._owned_batch(manifest)
        self._assert_readiness(manifest, batch)
        pending = pending_units(mx_units, self.checkpoint, period)
        pending_keys = {unit_key(u) for u in pending}
        stray = sorted(pending_keys - self.recovery_key_set)
        if stray:
            raise RecoveryAuthorizationError('Pending MX units outside the approved 69: ' + ', '.join(stray))
        return manifest, protocol, prepared, pending_keys

    # ── durable grant ──────────────────────────────────────────────────
    def _proposed_limits(self):
        period = self.config.period
        return {key: self.ledger.attempts(period, key) + ADDITIONAL_ATTEMPTS_PER_UNIT
                for key in self.recovery_keys}

    def _registry(self, protocol):
        registry = protocol.state.get('targeted_retry_authorizations') or {}
        if not isinstance(registry, dict):
            raise RecoveryAuthorizationError('Invalid retry-authorization registry; fail closed')
        return registry

    def _apply_or_verify_grant(self, protocol, pending_keys):
        period = self.config.period
        approval_id = self.authorization['approval_id']
        grant = self._registry(protocol).get(approval_id)
        if grant is None:
            if pending_keys != self.recovery_key_set:
                raise RecoveryAuthorizationError(
                    'First grant requires exactly the 69 approved pending units (unexpected=%s, not_pending=%s)'
                    % (sorted(pending_keys - self.recovery_key_set)[:5],
                       sorted(self.recovery_key_set - pending_keys)[:5]))
            existing = protocol.state.get('attempt_limits') or {}
            if not isinstance(existing, dict):
                raise RecoveryAuthorizationError('Invalid attempt-limit registry; fail closed')
            baseline = {key: self.ledger.attempts(period, key) for key in self.recovery_keys}
            for key, used in baseline.items():
                if used < 1:
                    raise RecoveryAuthorizationError('%s has no prior attempts; not an exhausted unit' % key)
                if protocol.attempt_limit(key, DEFAULT_ATTEMPTS) != DEFAULT_ATTEMPTS:
                    raise RecoveryAuthorizationError(
                        'Effective attempt limit for %s is already %r; allowance must not be granted twice'
                        % (key, protocol.attempt_limit(key, DEFAULT_ATTEMPTS)))
            limits = {key: used + ADDITIONAL_ATTEMPTS_PER_UNIT for key, used in baseline.items()}
            protocol.state.setdefault('targeted_retry_authorizations', {})[approval_id] = {
                'approval_id': approval_id, 'payload_digest': self.payload_digest,
                'unit_keys': list(self.recovery_keys), 'baseline_attempts': dict(baseline),
                'unit_limits': dict(limits), 'job_cap_usd': JOB_CAP_USD,
                'authorized_at': self._clock().isoformat(),
                'reason': ('Joan approved 2 additional attempts only for the 69 exhausted MX '
                           '2026-11 units, max US$2 (20/11/2026 12:36 Bogotá, via Rogelio); '
                           'counters are not reset; global max_attempts stays 2'),
            }
            protocol.state.setdefault('attempt_limits', {}).update(limits)
            protocol._save()
            grant = protocol.state['targeted_retry_authorizations'][approval_id]
        self._assert_grant_matches(protocol, grant)
        self.ledger.baseline = dict(grant['baseline_attempts'])
        for key, limit in grant['unit_limits'].items():
            if self.ledger.attempts(period, key) > limit:
                raise RecoveryAuthorizationError('Ledger attempts for %s exceed the approved %d' % (key, limit))
        return grant

    def _assert_grant_matches(self, protocol, grant):
        ok = (isinstance(grant, dict)
              and grant.get('approval_id') == self.authorization['approval_id']
              and grant.get('payload_digest') == self.payload_digest
              and grant.get('unit_keys') == list(self.recovery_keys)
              and isinstance(grant.get('baseline_attempts'), dict)
              and set(grant['baseline_attempts']) == self.recovery_key_set
              and isinstance(grant.get('unit_limits'), dict)
              and set(grant['unit_limits']) == self.recovery_key_set
              and all(type(grant['unit_limits'][k]) is int
                      and grant['unit_limits'][k] == grant['baseline_attempts'][k] + ADDITIONAL_ATTEMPTS_PER_UNIT
                      for k in self.recovery_keys)
              and grant.get('job_cap_usd') == JOB_CAP_USD)
        if not ok:
            raise RecoveryAuthorizationError('Persisted retry grant does not match this approval; refusing')
        limits = protocol.state.get('attempt_limits')
        if not isinstance(limits, dict):
            raise RecoveryAuthorizationError('Persisted attempt limits missing; refusing to extend')
        for key, limit in grant['unit_limits'].items():
            if limits.get(key) != limit:
                raise RecoveryAuthorizationError(
                    'Persisted attempt limit for %s is %r, not the granted %d' % (key, limits.get(key), limit))

    # ── dry run (no paid call, no state write) ──────────────────────────
    def dry_run(self) -> dict:
        manifest, protocol, prepared, pending_keys = self._gates()
        if protocol is None:
            return {'mode': 'dry-run', 'already_published': True, 'calls': 0}
        period = manifest.period
        grant = self._registry(protocol).get(self.authorization['approval_id'])
        if grant is not None:
            self._assert_grant_matches(protocol, grant)
            limits = dict(grant['unit_limits'])
            baseline = dict(grant['baseline_attempts'])
        else:
            baseline = {k: self.ledger.attempts(period, k) for k in self.recovery_keys}
            limits = {k: v + ADDITIONAL_ATTEMPTS_PER_UNIT for k, v in baseline.items()}
        budget = self.config.budget
        per_engine = {}
        max_reserve = 0.0
        for key in self.recovery_keys:
            engine = key.split('|')[3]
            unit_cost = max(budget.price_per_call_usd[engine] * budget.retry_cost_modifier,
                            self.ledger.reviewed_reservation_floor(period, engine))
            left = max(0, limits[key] - self.ledger.attempts(period, key))
            per_engine.setdefault(engine, {'units': 0, 'max_attempts': 0, 'unit_reserve_usd': unit_cost})
            per_engine[engine]['units'] += 1
            per_engine[engine]['max_attempts'] += left
            max_reserve += left * unit_cost
        bview = self._budget_view(period)
        return {
            'mode': 'dry-run', 'period': period, 'country': COUNTRY,
            'approval_id': self.authorization['approval_id'],
            'batch_id': self.authorization['batch_id'],
            'unit_keys': len(self.recovery_keys), 'pending_keys_match': pending_keys == self.recovery_key_set,
            'baseline_attempts': dict(Counter(baseline.values())),
            'resulting_limits': dict(Counter(limits.values())),
            'grant_already_persisted': grant is not None,
            'global_max_attempts': budget.max_attempts,
            'per_engine': per_engine,
            'max_job_reserve_usd': round(max_reserve, 6), 'job_cap_usd': JOB_CAP_USD,
            'job_cap_ok': max_reserve <= JOB_CAP_USD + 1e-12,
            'month_spent_usd': round(bview['spent_month_aggregate_usd'], 6),
            'monthly_cap_usd': bview['monthly_cap_usd'],
            'month_after_max_reserve_usd': round(bview['spent_month_aggregate_usd'] + max_reserve, 6),
            'monthly_cap_ok': bview['spent_month_aggregate_usd'] + max_reserve <= MONTHLY_CAP_USD + 1e-12,
            'balance_usd': prepared['balance_usd'],
            'prepare_mx': prepared['countries'][COUNTRY],
            'paid_calls': 0, 'state_written': False,
        }

    # ── real run ───────────────────────────────────────────────────────
    def _run_locked(self, *, run_ts=None, do_publish=True, stop_after_country=None,
                    resume_error_pause=None) -> dict:
        if stop_after_country != COUNTRY:
            raise RecoveryAuthorizationError('Recovery is limited to Mexico (stop_after_country="MX")')
        if resume_error_pause is not None:
            raise RecoveryAuthorizationError('Recovery never resumes an error pause')
        manifest, protocol, _prepared, pending_keys = self._gates()
        if protocol is None:
            print('México | ya publicada; recuperación sin efecto.', flush=True)
            return {'period': manifest.period, 'country': COUNTRY, 'already_published': True,
                    'halted': False, 'calls': 0}
        self._apply_or_verify_grant(protocol, pending_keys)
        print('México | recuperación puntual autorizada: 69 unidades, hasta 2 intentos nuevos por '
              'unidad; tope del job US$2; no publica.', flush=True)
        result = super()._run_locked(run_ts=run_ts, do_publish=False,
                                     stop_after_country=COUNTRY, resume_error_pause=None)
        result['job_reserved_usd'] = round(self.ledger.job_reserved(manifest.period), 6)
        result['job_reported_cost_usd'] = round(self.ledger.job_reported_cost(manifest.period), 6)
        return result

    def _execute_country(self, country, pending, *args, **kwargs):
        if country != COUNTRY:
            raise RecoveryAuthorizationError('Recovery must never measure ' + str(country))
        stray = sorted({unit_key(u) for u in pending} - self.recovery_key_set)
        if stray:
            raise RecoveryAuthorizationError('Refusing to measure units outside the approved 69: '
                                             + ', '.join(stray[:5]))
        return super()._execute_country(country, pending, *args, **kwargs)


# ── CLI ───────────────────────────────────────────────────────────────────
JOAN_TEXT = ('Apruebo 2 intentos adicionales solo para las 69 unidades de MX noviembre, monto '
             'máximo US$2, vía job de recuperación por unidad probado en seco primero. Si después '
             'quedan pares sin cobertura, publica MX marcándolos como cobertura insuficiente.')


def main(argv=None) -> int:
    from contextlib import redirect_stdout, redirect_stderr
    parser = argparse.ArgumentParser(description='Bounded MX 2026-11 recovery (69 units, +2 attempts, US$2)')
    parser.add_argument('--config', required=True)
    parser.add_argument('--approval', required=True)
    parser.add_argument('--creds-file', default=None)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--make-approval', action='store_true',
                      help='Write the approval payload (no network, no state)')
    mode.add_argument('--dry-run', action='store_true', help='Free GET + read-only checks; no paid calls')
    mode.add_argument('--run', action='store_true', help='PAID bounded recovery (never publishes)')
    parser.add_argument('--result', default=None)
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    approval_path = Path(args.approval)

    if args.make_approval:
        from .batchid import BatchIdAllocator
        config = load_recovery_config(args.config)
        orchestrator = SequentialOrchestrator(config)
        manifest = orchestrator._build_manifest()
        batch = BatchIdAllocator(os.path.join(config.checkpoint_dir, 'batches.json')).get(PERIOD, COUNTRY)
        payload = make_authorization(config_sha256=config.config_file_sha256,
                                     catalog_hash=manifest.catalog_hash, batch_id=batch,
                                     user_authorization=JOAN_TEXT)
        _atomic_write(str(approval_path), json.dumps(payload, ensure_ascii=False, indent=2))
        print(json.dumps({k: v for k, v in payload.items() if k != 'unit_keys'}, ensure_ascii=False, indent=2))
        return 0

    db = None
    try:
        authorization = load_authorization_file(approval_path)
        config = load_recovery_config(args.config, authorization=authorization)
        from .api import DfsClient
        from .creds import load_credentials
        from .db_factory import make_db_client, required_credential_keys
        from .dashboard_metrics import verify_live_dashboard
        from .outbox import Outbox
        credentials = load_credentials(env_file=args.creds_file or str(root / 'set-credenciales.txt'),
                                       required=required_credential_keys())
        client = DfsClient(credentials['DATAFORSEO_LOGIN'], credentials['DATAFORSEO_PASSWORD'],
                           config.base_url, timeout=(10, 180), max_attempts=1)
        if getattr(client, 'max_attempts', None) != 1:
            raise RecoveryAuthorizationError('Live transport must use max_attempts=1')
        db = make_db_client(credentials, str(root), dashboard_verifier=verify_live_dashboard)
        notifier = None
        if config.notifications_enabled:
            from .notify import GoogleChatNotifier
            notifier = GoogleChatNotifier(config.resolve_webhook_url(), timeout=config.notify_timeout)
        orchestrator = MexicoRecoveryOrchestrator(
            config, authorization=authorization, client=client, db=db, notifier=notifier,
            outbox=Outbox(str(Path(config.checkpoint_dir) / 'outbox')))
        if args.dry_run:
            result = orchestrator.dry_run()
        else:
            print('ATENCIÓN: recuperación MX PAGADA (69 unidades, +2 intentos, tope US$2).', file=sys.stderr)
            result = orchestrator.run(stop_after_country=COUNTRY)
        if args.result:
            _atomic_write(args.result, json.dumps(result, ensure_ascii=False, indent=2, default=str))
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str), flush=True)
        return 6 if result.get('halted') else 0
    except Exception as exc:
        from .sanitize import sanitize_text
        print('México | recuperación detenida: ' + sanitize_text(type(exc).__name__ + ': ' + str(exc), max_len=400),
              flush=True)
        return 6
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


if __name__ == '__main__':
    raise SystemExit(main())
