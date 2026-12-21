"""Authorized, bounded Costa Rica exhausted-retry recovery (4 units, max 12 attempts).

Why a subclass
--------------
The sequential runner, the error protocol, the ledger and the publication gates
already enforce the production invariants. Recovery needs to *raise a limit for
four exact units* without touching any shared module, so everything here is an
additive subclass plus a CLI envelope:

  * `CostaRicaRecoveryOrchestrator(SequentialOrchestrator)` overrides only
    `__init__` (accepts the tamper-evident approval payload), `_run_locked`
    (gates before anything is extended), `_execute_country` (CR + approved keys
    only) and `_alerts` (suppresses the generic sequence-complete notice).
  * `sequential.py`, `error_protocol.py`, `ledger.py`, `publish.py` etc. are
    untouched: no global `max_attempts` change, no counter reset, no fake pause.

Approval payload (version 1)
----------------------------
    {
      "version": 1,
      "period": "2026-10",
      "country": "CR",
      "approval_id": "sha256:<hex>",          # hash of the payload without it
      "config_sha256": "<64 hex>",           # bound at load time
      "catalog_hash": "sha256:<hex>",        # frozen October snapshot
      "batch_id": "YYYYMMDDTHHMMSSZ",        # owned CR batch, never renumbered
      "user_authorization": "<explicit user text>",
      "unit_keys": [<the four exhausted unit keys, ascending>],
      "initial_attempts_per_unit": 3,
      "max_additional_attempts_per_unit": 3,
      "unit_limits": {<each unit key>: 6}
    }

`approval_id` is the SHA256 of the canonical JSON of every other field, so any
edit (units, limits, period, batch, text) invalidates it. On first grant the
runner persists (in `error-protocol-2026-10-CR.json`):

    state['targeted_retry_authorizations'][approval_id] = {
        approval_id, payload_digest, unit_keys, unit_limits:{key:6},
        authorized_at, reason }

and writes `attempt_limits` = {key: 6} exactly once. A restart verifies that
grant and those limits and never recomputes `current_attempts + 3`; if the grant
is removed, altered or inflated the run fails closed without any new attempt.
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
from .ledger import _atomic_write
from .notify import AlertDispatcher
from .planner import pending_units, unit_key
from .publish import rows_for_country
from .sequential import SequentialOrchestrator

PERIOD = '2026-10'
COUNTRY = 'CR'
ORDER = ('MX', 'CO', 'DO', 'CR')
PRIOR_COUNTRIES = ('MX', 'CO', 'DO')
REQUIRED_PRIORITY = 'P1'
CUMULATIVE_CAP_USD = 12.0
DEFAULT_ATTEMPTS = 3
INITIAL_ATTEMPTS_PER_UNIT = 3
MAX_ADDITIONAL_ATTEMPTS_PER_UNIT = 3
FINAL_ATTEMPT_LIMIT = INITIAL_ATTEMPTS_PER_UNIT + MAX_ADDITIONAL_ATTEMPTS_PER_UNIT
TARGET_REPLICATES = 3
CR_POLICY = {'consecutive_limit': 20, 'window_failure_limit': None}
EXTRACTOR_VERSION = 'brand_extractor_v1.2'

# The four exhausted units the user authorized (already charged 3 attempts each).
APPROVED_UNIT_KEYS = (
    '2026-10|CRI-016|CR|google_aio|r02',
    '2026-10|CRI-016|CR|google_aio|r03',
    '2026-10|CRI-034|CR|google_aio|r02',
    '2026-10|CRI-041|CR|google_aio|r02',
)

AUTH_VERSION = 1
AUTH_FIELDS = frozenset({
    'version', 'period', 'country', 'approval_id', 'config_sha256',
    'catalog_hash', 'batch_id', 'user_authorization', 'unit_keys',
    'initial_attempts_per_unit', 'max_additional_attempts_per_unit',
    'unit_limits',
})

_HEX64 = re.compile(r'^[0-9a-f]{64}$')
_SHA256_PREFIXED = re.compile(r'^sha256:[0-9a-f]{64}$')


class RecoveryAuthorizationError(RuntimeError):
    """The recovery authorization is missing, inconsistent or tampered with."""


# ── approval payload: canonical form, digest and validation ──────────────────
def authorization_payload(authorization: dict) -> dict:
    """Payload fields that the stable approval digest covers (no approval_id)."""
    if not isinstance(authorization, dict):
        raise RecoveryAuthorizationError('Authorization payload must be an object')
    return {key: authorization[key] for key in sorted(AUTH_FIELDS - {'approval_id'})}


def canonical_json(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False)


def approval_digest(payload: dict) -> str:
    return hashlib.sha256(canonical_json(payload).encode('utf-8')).hexdigest()


def approval_id_for(payload: dict) -> str:
    return 'sha256:' + approval_digest(payload)


def make_authorization(*, config_sha256: str, catalog_hash: str, batch_id: str,
                       user_authorization: str,
                       unit_keys=APPROVED_UNIT_KEYS,
                       version: int = AUTH_VERSION, period: str = PERIOD,
                       country: str = COUNTRY) -> dict:
    """Build a version-1 approval payload with its stable `approval_id`."""
    keys = sorted(unit_keys)
    payload = {
        'version': version, 'period': period, 'country': country,
        'config_sha256': config_sha256, 'catalog_hash': catalog_hash,
        'batch_id': batch_id, 'user_authorization': user_authorization,
        'unit_keys': keys,
        'initial_attempts_per_unit': INITIAL_ATTEMPTS_PER_UNIT,
        'max_additional_attempts_per_unit': MAX_ADDITIONAL_ATTEMPTS_PER_UNIT,
        'unit_limits': {key: FINAL_ATTEMPT_LIMIT for key in keys},
    }
    payload['approval_id'] = approval_id_for(payload)
    return payload


def validate_authorization(authorization: dict) -> dict:
    """Fail-closed validation of the approval payload; returns a private copy."""
    if not isinstance(authorization, dict):
        raise RecoveryAuthorizationError('Authorization payload must be an object')
    if set(authorization) != AUTH_FIELDS:
        missing = sorted(AUTH_FIELDS - set(authorization))
        extra = sorted(set(authorization) - AUTH_FIELDS)
        raise RecoveryAuthorizationError(
            'Authorization payload fields differ from version 1 '
            f'(missing={missing}, unexpected={extra})')
    if type(authorization['version']) is not int or authorization['version'] != AUTH_VERSION:
        raise RecoveryAuthorizationError('Authorization version must be 1')
    if authorization['period'] != PERIOD:
        raise RecoveryAuthorizationError('Authorization period must be ' + PERIOD)
    if authorization['country'] != COUNTRY:
        raise RecoveryAuthorizationError('Authorization country must be CR')
    digest = authorization['config_sha256']
    if not isinstance(digest, str) or not _HEX64.match(digest):
        raise RecoveryAuthorizationError('config_sha256 must be a lowercase sha256 hex digest')
    if not isinstance(authorization['catalog_hash'], str) or not _SHA256_PREFIXED.match(
            authorization['catalog_hash']):
        raise RecoveryAuthorizationError('catalog_hash must be "sha256:<64 hex>"')
    if not is_valid_batch_id(authorization['batch_id']):
        raise RecoveryAuthorizationError('batch_id must be the owned CR batch id (YYYYMMDDTHHMMSSZ)')
    text = authorization['user_authorization']
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        raise RecoveryAuthorizationError('user_authorization must quote the explicit user approval')
    keys = authorization['unit_keys']
    if (not isinstance(keys, list) or len(keys) != len(APPROVED_UNIT_KEYS)
            or any(not isinstance(key, str) for key in keys)
            or keys != sorted(APPROVED_UNIT_KEYS)):
        raise RecoveryAuthorizationError(
            'unit_keys must be exactly the four authorized CR units in ascending order')
    if (type(authorization['initial_attempts_per_unit']) is not int
            or authorization['initial_attempts_per_unit'] != INITIAL_ATTEMPTS_PER_UNIT):
        raise RecoveryAuthorizationError('initial_attempts_per_unit must be 3')
    if (type(authorization['max_additional_attempts_per_unit']) is not int
            or authorization['max_additional_attempts_per_unit'] != MAX_ADDITIONAL_ATTEMPTS_PER_UNIT):
        raise RecoveryAuthorizationError('max_additional_attempts_per_unit must be 3')
    limits = authorization['unit_limits']
    expected_limits = {key: FINAL_ATTEMPT_LIMIT for key in APPROVED_UNIT_KEYS}
    if (not isinstance(limits, dict) or set(limits) != set(expected_limits)
            or any(type(value) is not int for value in limits.values())
            or limits != expected_limits):
        raise RecoveryAuthorizationError(
            'unit_limits must map exactly the four units to the final limit 6')
    supplied = authorization['approval_id']
    recomputed = approval_id_for(authorization_payload(authorization))
    if not isinstance(supplied, str) or not hmac.compare_digest(supplied, recomputed):
        raise RecoveryAuthorizationError(
            'approval_id does not match the authorized payload; the approval was altered')
    return copy.deepcopy(authorization)


def load_authorization_file(path) -> dict:
    """Read and validate an approval JSON file (no state, no network)."""
    try:
        document = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise RecoveryAuthorizationError('Approval file is not readable JSON') from exc
    return validate_authorization(document)


# ── config binding (frozen snapshot, no fetch, hash from the approval) ───────
def load_recovery_config(path, *, authorization=None):
    """Load the config bound to the approved SHA256, resolving no remote catalog.

    The frozen snapshot is resolved with `allow_fetch=False` BEFORE
    `load_config_dict`, so a recovery can never pull a different sheet.
    """
    if authorization is not None:
        authorization = validate_authorization(authorization)
    raw = Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if authorization is not None and not hmac.compare_digest(
            digest, authorization['config_sha256']):
        raise RecoveryAuthorizationError(
            'Config file SHA256 does not match the approved config_sha256')
    try:
        document = json.loads(raw.decode('utf-8-sig'))
    except ValueError as exc:
        raise RecoveryAuthorizationError('Config file is not valid JSON') from exc
    from .monthly_catalog import resolve_document      # patched in tests
    document, _info = resolve_document(document, allow_fetch=False)
    from .config import load_config_dict
    config = load_config_dict(document)
    # Instance-level binding: the orchestrator re-checks this against the approval.
    config.config_file_sha256 = digest
    return config


# ── alert dispatch: keep operational alerts, drop generic sequence notices ───
class _RecoveryAlertDispatcher(AlertDispatcher):
    """Passes every operational alert through; suppresses the generic tail."""

    SUPPRESSED = frozenset({'secuencia_completa', 'alcance_autorizado_completo'})

    def dispatch(self, event, batch_id='', **summary):
        if event in self.SUPPRESSED:
            return {'sent': False, 'queued': False,
                    'skipped': 'recovery: no repeated sequence notice'}
        return super().dispatch(event, batch_id, **summary)


class CostaRicaRecoveryOrchestrator(SequentialOrchestrator):
    """Bounded recovery of four exhausted CR units; CR-only, four exact keys."""

    def __init__(self, config, *, authorization, **kwargs):
        super().__init__(config, **kwargs)
        self.authorization = validate_authorization(authorization)
        self.recovery_keys = tuple(self.authorization['unit_keys'])
        self.recovery_key_set = frozenset(self.recovery_keys)
        self.payload_digest = approval_digest(
            authorization_payload(self.authorization))

    def _modelo_detection_enabled(self) -> bool:
        # Job de recuperación: solo las unidades ya autorizadas; sin centinela extra.
        return False

    # ── helpers ─────────────────────────────────────────────────────────
    def _alerts(self) -> AlertDispatcher:
        return _RecoveryAlertDispatcher(self.notifier, self.outbox)

    def _check_scope(self) -> None:
        config = self.config
        budget = config.budget
        problems = []
        if config.period != PERIOD:
            problems.append(f'period={config.period!r}')
        if tuple(config.order) != ORDER:
            problems.append(f'order={tuple(config.order)!r}')
        if config.priority != REQUIRED_PRIORITY:
            problems.append(f'priority={config.priority!r}')
        if len(set(config.countries)) != 4 or set(config.countries) != set(ORDER):
            problems.append(f'countries={tuple(config.countries)!r}')
        if budget.monthly_spend_cap_usd != CUMULATIVE_CAP_USD:
            problems.append(f'monthly_spend_cap_usd={budget.monthly_spend_cap_usd!r}')
        if int(budget.max_attempts) != DEFAULT_ATTEMPTS:
            problems.append(f'max_attempts={budget.max_attempts!r}')
        if config.minimum_valid_replicates_by_country.get(COUNTRY) not in (None,
                                                                          TARGET_REPLICATES):
            problems.append('CR replica minimum is not the strict target 3')
        if config.error_protocol_by_country.get(COUNTRY) != CR_POLICY:
            problems.append('CR error protocol is not 20 consecutive / no rolling window')
        if getattr(config, 'config_file_sha256', None) != self.authorization['config_sha256']:
            problems.append('config file digest is not the approved one')
        if problems:
            raise RecoveryAuthorizationError(
                'Recovery scope differs from the approved CR constraints: '
                + '; '.join(problems))
        from update_db import BRAND_EXTRACTOR_VERSION
        if BRAND_EXTRACTOR_VERSION != EXTRACTOR_VERSION:
            raise RecoveryAuthorizationError('Recovery requires the approved brand extractor v1.2')

    def _assert_manifest_binding(self, manifest) -> set:
        period = manifest.period
        if self.authorization['catalog_hash'] != manifest.catalog_hash:
            raise RecoveryAuthorizationError(
                'The approved catalog_hash does not match the frozen snapshot of this period')
        if self.config.catalog_hash and self.config.catalog_hash != manifest.catalog_hash:
            raise RecoveryAuthorizationError('config.catalog.hash differs from the built manifest')
        # Freezes/verifies the exact catalog of the period before any extension.
        self.checkpoint.assert_manifest(period, manifest.catalog_hash,
                                        {'units': len(manifest.units)})
        cr_units = [u for u in manifest.units if u['country_iso'] == COUNTRY]
        keys = {unit_key(u) for u in cr_units}
        absent = sorted(self.recovery_key_set - keys)
        if absent:
            raise RecoveryAuthorizationError(
                'Approved units are absent from the frozen manifest: ' + ', '.join(absent))
        if any(u['period'] != PERIOD for u in cr_units):
            raise RecoveryAuthorizationError('CR manifest contains another period')
        groups = Counter((u['prompt_id'], u['model_source']) for u in cr_units)
        off_target = sorted(k for k, n in groups.items() if n != TARGET_REPLICATES)
        if off_target:
            raise RecoveryAuthorizationError(
                'CR target is 3 replicas per prompt/engine; differs for '
                + ', '.join(f'{p}/{e}' for p, e in off_target[:5]))
        return keys

    def _owned_batch(self, manifest):
        period = manifest.period
        if self.allocator is None:
            raise RecoveryAuthorizationError('An allocator with the owned CR batch is required')
        batch = self.allocator.get(period, COUNTRY)
        if not batch or self.allocator.owner_of(batch) != (period, COUNTRY):
            raise RecoveryAuthorizationError('An existing CR-owned batch is required')
        if batch != self.authorization['batch_id']:
            raise RecoveryAuthorizationError(
                'The approved batch_id is not the batch already owned by CR')
        return batch

    def _assert_readiness(self, manifest, batch) -> None:
        if self.db is None or not hasattr(self.db, 'readiness_precheck'):
            raise RecoveryAuthorizationError(
                'A read-only database readiness precheck is required before new attempts')
        preview, _missing = rows_for_country(manifest, self.checkpoint,
                                             manifest.period, COUNTRY, batch)
        readiness = self.db.readiness_precheck(preview)
        if not isinstance(readiness, dict) or readiness.get('ready') is not True:
            raise RecoveryAuthorizationError(
                'Read-only database readiness failed; no new attempt was made')

    # ── durable grant: create once, then only verify ─────────────────────
    def _apply_or_verify_grant(self, protocol: ErrorProtocol, pending_keys: set) -> dict:
        period = self.config.period
        registry = protocol.state.get('targeted_retry_authorizations')
        if registry is None:
            registry = {}
        if not isinstance(registry, dict):
            raise RecoveryAuthorizationError('Invalid retry-authorization registry; fail closed')
        approval_id = self.authorization['approval_id']
        grant = registry.get(approval_id)
        if grant is None:
            self._require_first_grant_state(protocol, pending_keys)
            limits = {key: FINAL_ATTEMPT_LIMIT for key in self.recovery_keys}
            protocol.state.setdefault('targeted_retry_authorizations', {})[approval_id] = {
                'approval_id': approval_id,
                'payload_digest': self.payload_digest,
                'unit_keys': list(self.recovery_keys),
                'unit_limits': dict(limits),
                'authorized_at': self._clock().isoformat(),
                'reason': ('User authorized up to 3 additional attempts for each of the '
                           '4 exhausted CR replicas (maximum 12); counters are not reset'),
            }
            protocol.state.setdefault('attempt_limits', {}).update(limits)
            protocol._save()
            return protocol.state['targeted_retry_authorizations'][approval_id]
        self._assert_grant_matches(protocol, grant)
        for key in self.recovery_keys:
            if self.ledger.attempts(period, key) > FINAL_ATTEMPT_LIMIT:
                raise RecoveryAuthorizationError(
                    f'Ledger attempts for {key} exceed the approved 6; refusing to extend')
        return grant

    def _require_first_grant_state(self, protocol: ErrorProtocol, pending_keys: set) -> None:
        period = self.config.period
        if pending_keys != self.recovery_key_set:
            unexpected = sorted(pending_keys - self.recovery_key_set)
            missing = sorted(self.recovery_key_set - pending_keys)
            raise RecoveryAuthorizationError(
                'First grant requires exactly the four approved pending units '
                f'(unexpected={unexpected}, not_pending={missing})')
        limits = protocol.state.get('attempt_limits') or {}
        if not isinstance(limits, dict):
            raise RecoveryAuthorizationError('Invalid attempt-limit registry; fail closed')
        for key in self.recovery_keys:
            attempts = self.ledger.attempts(period, key)
            if attempts != INITIAL_ATTEMPTS_PER_UNIT:
                raise RecoveryAuthorizationError(
                    f'Ledger attempts for {key} are {attempts}, not the approved 3; '
                    'the allowance is never recomputed from the current count')
            effective = protocol.attempt_limit(key, DEFAULT_ATTEMPTS)
            if effective != DEFAULT_ATTEMPTS:
                raise RecoveryAuthorizationError(
                    f'Effective attempt limit for {key} is already {effective}, not 3; '
                    'the recovery allowance must not be granted twice')

    def _assert_grant_matches(self, protocol: ErrorProtocol, grant) -> None:
        expected_limits = {key: FINAL_ATTEMPT_LIMIT for key in self.recovery_keys}
        if (not isinstance(grant, dict)
                or grant.get('approval_id') != self.authorization['approval_id']
                or grant.get('payload_digest') != self.payload_digest
                or grant.get('unit_keys') != list(self.recovery_keys)
                or grant.get('unit_limits') != expected_limits
                or not isinstance(grant.get('reason'), str)
                or not grant['reason'].strip()):
            raise RecoveryAuthorizationError(
                'Persisted retry grant does not match this approval; restart cannot refill it')
        limits = protocol.state.get('attempt_limits')
        if not isinstance(limits, dict):
            raise RecoveryAuthorizationError('Persisted attempt limits are missing; refusing to extend')
        for key, limit in expected_limits.items():
            if limits.get(key) != limit:
                raise RecoveryAuthorizationError(
                    f'Persisted attempt limit for {key} is {limits.get(key)!r}, not the '
                    'approved 6; refusing to extend or inflate the allowance')

    # ── guarded human notice (distinct from the catch-up start notice) ────
    def _dispatch_recovery_notice(self, period: str) -> None:
        digest = self.authorization['approval_id'].split(':', 1)[-1]
        marker = Path(self.config.checkpoint_dir) / f'notified-recovery-CR-{digest[:16]}.json'
        if marker.exists():
            return
        result = self._alerts().dispatch(
            'inicio_programado', period=period, country=COUNTRY,
            cap=self.config.budget.monthly_spend_cap_usd,
            detail=('Recuperación puntual de Costa Rica: se reintentan solo las 4 réplicas '
                    'que agotaron sus 3 intentos, con hasta 3 intentos nuevos cada una '
                    '(máximo 12). Se conservan los demás resultados, la numeración y el gasto '
                    'acumulado; no se repite Costa Rica completa.'))
        if result.get('sent') or result.get('queued'):
            _atomic_write(str(marker), json.dumps(result, ensure_ascii=False))

    # ── main gate + inherited execution ──────────────────────────────────
    def _run_locked(self, *, run_ts=None, do_publish=True, stop_after_country=None,
                    resume_error_pause=None) -> dict:
        if stop_after_country != COUNTRY:
            raise RecoveryAuthorizationError(
                'Recovery is limited to Costa Rica (stop_after_country="CR")')
        if resume_error_pause is not None:
            raise RecoveryAuthorizationError(
                'Recovery must never resume an error pause; a pause needs its own authorization')
        self._check_scope()
        if self.client is None:
            raise RecoveryAuthorizationError('Recovery requires an API client')
        manifest = self._build_manifest()
        self._verify_catalog_hash(manifest)
        period = manifest.period
        self._assert_manifest_binding(manifest)

        for iso in PRIOR_COUNTRIES:
            if not self.checkpoint.is_country_published(period, iso):
                raise RecoveryAuthorizationError(
                    iso + ' must already be published; recovery neither measures nor repeats it')
        if self.checkpoint.is_country_published(period, COUNTRY):
            print('Costa Rica | ya publicada; recuperación sin efecto, sin consultas ni avisos.',
                  flush=True)
            return {'period': period, 'country': COUNTRY, 'already_published': True,
                    'halted': False, 'calls': 0,
                    'published': self.checkpoint.published_countries(period)}

        # Guards that must hold BEFORE any allowance is extended or any call is sent.
        if self.ledger.cost_deviations(period) or self.ledger.evidence_failures(period):
            raise RecoveryAuthorizationError('Unresolved cost/evidence guard; no new requests')
        protocol = ErrorProtocol(self.config.checkpoint_dir, period, COUNTRY,
                                 **self.config.error_protocol_by_country[COUNTRY])
        if protocol.pause:
            raise RecoveryAuthorizationError(
                'An active error pause requires its own authorization; recovery never resumes it')
        prepared = self.prepare()
        plan = (prepared.get('countries') or {}).get(COUNTRY) or {}
        if not plan.get('budget_ok') or not plan.get('balance_ok'):
            raise RecoveryAuthorizationError(
                'Insufficient balance or cumulative budget headroom for the bounded recovery')
        batch = self._owned_batch(manifest)
        self._assert_readiness(manifest, batch)

        cr_units = [u for u in manifest.units if u['country_iso'] == COUNTRY]
        pending = pending_units(cr_units, self.checkpoint, period)
        pending_keys = {unit_key(u) for u in pending}
        stray = sorted(pending_keys - self.recovery_key_set)
        if stray:
            raise RecoveryAuthorizationError(
                'Pending CR units outside the approved four: ' + ', '.join(stray))

        self._apply_or_verify_grant(protocol, pending_keys)
        self._dispatch_recovery_notice(period)
        print('Costa Rica | recuperación puntual autorizada: 4 réplicas agotadas, hasta 3 '
              'intentos nuevos por réplica (máximo 12); se conservan resultados, numeración y '
              'acumulado.', flush=True)
        return super()._run_locked(run_ts=run_ts, do_publish=do_publish,
                                   stop_after_country=COUNTRY,
                                   resume_error_pause=None)

    def _execute_country(self, country, pending, *args, **kwargs) -> dict:
        if country != COUNTRY:
            raise RecoveryAuthorizationError('Recovery must never measure ' + str(country))
        keys = {unit_key(u) for u in pending}
        stray = sorted(keys - self.recovery_key_set)
        if stray:
            raise RecoveryAuthorizationError(
                'Refusing to measure units outside the approved four: ' + ', '.join(stray))
        return super()._execute_country(country, pending, *args, **kwargs)


# ── CLI envelope ────────────────────────────────────────────────────────────
RESULT_SUFFIX = '-result.json'


def _authorize_cli(config_path, approval_path):
    """Validate the approval first, then bind the config file SHA256 to it."""
    authorization = load_authorization_file(approval_path)
    config = load_recovery_config(config_path, authorization=authorization)
    return config, authorization


def main(argv=None) -> int:
    from contextlib import redirect_stdout, redirect_stderr
    parser = argparse.ArgumentParser(
        description='Bounded Costa Rica exhausted-retry recovery (4 units, max 12 attempts)')
    parser.add_argument('--config', required=True)
    parser.add_argument('--approval', required=True)
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    approval_path = Path(args.approval)
    log_path = root / 'logs/golden_stack_CR_2026-10.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    db = None
    from .progress import DualOutput
    with log_path.open('a', encoding='utf-8', buffering=1) as log:
        with redirect_stdout(DualOutput(sys.stdout, log)), \
                redirect_stderr(DualOutput(sys.stderr, log)):
            try:
                config, authorization = _authorize_cli(args.config, approval_path)
                from .api import DfsClient
                from .creds import load_credentials
                from .dashboard_metrics import verify_live_dashboard
                from .db import PostgresDbClient
                from .notify import GoogleChatNotifier
                from .outbox import Outbox
                credentials = load_credentials(env_file=str(root / 'set-credenciales.txt'))
                client = DfsClient(credentials['DATAFORSEO_LOGIN'],
                                   credentials['DATAFORSEO_PASSWORD'],
                                   config.base_url, timeout=(10, 180), max_attempts=1)
                if getattr(client, 'max_attempts', None) != 1:
                    raise RecoveryAuthorizationError(
                        'Live transport must use max_attempts=1; internal retries are forbidden')
                db = PostgresDbClient(credentials['DATABASE_URL'], project_dir=str(root),
                                      dashboard_verifier=verify_live_dashboard)
                notifier = (GoogleChatNotifier(config.resolve_webhook_url(),
                                               timeout=config.notify_timeout)
                            if config.notifications_enabled else None)
                orchestrator = CostaRicaRecoveryOrchestrator(
                    config, authorization=authorization, client=client, db=db,
                    notifier=notifier,
                    outbox=Outbox(str(Path(config.checkpoint_dir) / 'outbox')))
                result = orchestrator.run(stop_after_country=COUNTRY)
                result_path = approval_path.parent / (approval_path.stem + RESULT_SUFFIX)
                _atomic_write(str(result_path),
                              json.dumps(result, ensure_ascii=False, indent=2, default=str))
                if result.get('already_published'):
                    print('Costa Rica | ya publicada; recuperación sin efecto, sin consultas '
                          'ni avisos.', flush=True)
                else:
                    print('Costa Rica | recuperación finalizada; resultado local guardado junto '
                          'a la aprobación.', flush=True)
                print(json.dumps(result, ensure_ascii=False, indent=2, default=str), flush=True)
                return 6 if result.get('halted') else 0
            except Exception as exc:
                from .sanitize import sanitize_text
                print('Costa Rica | recuperación detenida: '
                      + sanitize_text(str(exc), max_len=300), flush=True)
                return 6
            finally:
                if db is not None:
                    try:
                        db.close()
                    except Exception:
                        pass


if __name__ == '__main__':
    raise SystemExit(main())
