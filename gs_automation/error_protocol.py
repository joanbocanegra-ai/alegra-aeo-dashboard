"""Durable local error circuit breaker. Never makes API requests."""
from __future__ import annotations
import json
import os
import re
import secrets
from collections import Counter
from datetime import datetime
from decimal import Decimal
from .ledger import _atomic_write
from .sanitize import sanitize_text

ENGINES = ('chatgpt_search', 'google_aio')

class ErrorProtocolError(RuntimeError):
    pass

def attempt_receipt(outcome):
    error = outcome.error
    return {'provider_task_id':outcome.provider_task_id,
            'reported_cost_usd':outcome.reported_cost_usd,
            'http_code':getattr(outcome, 'http_status', None) or (error.http_code if error else None),
            'task_status_code':error.task_status_code if error else (outcome.task or {}).get('status_code'),
            'message':sanitize_text(error.task_status_message or error.message, max_len=200) if error else ''}

class ErrorProtocol:
    def __init__(self, directory, period, country, *, consecutive_limit=5, window_failure_limit=6):
        if (type(consecutive_limit) is not int or consecutive_limit < 1
                or (window_failure_limit is not None and
                    (type(window_failure_limit) is not int or not 1 <= window_failure_limit <= 20))):
            raise ErrorProtocolError('Invalid error-protocol thresholds')
        self.policy = {'consecutive_limit':consecutive_limit,
                       'window_failure_limit':window_failure_limit}
        from .periods import is_valid_period
        if not is_valid_period(period) or country not in ('MX','CO','DO','CR'):
            raise ErrorProtocolError('Invalid error-protocol scope')
        self.path = os.path.join(directory, f'error-protocol-{period}-{country}.json')
        try:
            with open(self.path, encoding='utf-8') as stream:
                self.state = json.load(stream)
        except FileNotFoundError:
            self.state = {'version':1, 'period':period, 'country':country,
                          'engines':{}, 'pause':None}
        except (OSError, ValueError) as exc:
            raise ErrorProtocolError('Cannot read error-protocol state; fail closed') from exc
        if (not isinstance(self.state, dict) or self.state.get('version') != 1
                or self.state.get('period') != period or self.state.get('country') != country
                or 'pause' not in self.state
                or not isinstance(self.state.get('engines'), dict)
                or any(k not in ENGINES for k in self.state['engines'])):
            raise ErrorProtocolError('Invalid error-protocol state; fail closed')
        for data in self.state['engines'].values():
            if (not isinstance(data, dict) or not isinstance(data.get('recent'), list)
                    or len(data['recent']) > 20
                    or not all(isinstance(r, dict) and type(r.get('failed')) is bool for r in data['recent'])
                    or type(data.get('consecutive')) is not int or data['consecutive'] < 0):
                raise ErrorProtocolError('Invalid error-protocol history; fail closed')
        pause = self.state.get('pause')
        if pause is not None and (not isinstance(pause, dict)
                or pause.get('engine') not in ENGINES
                or not re.fullmatch(r'[0-9a-f]{24}', str(pause.get('id', '')))):
            raise ErrorProtocolError('Invalid error-protocol pause; fail closed')

    @property
    def pause(self):
        return self.state['pause']

    def _save(self):
        self.state['policy'] = dict(self.policy)
        _atomic_write(self.path, json.dumps(self.state, ensure_ascii=False, indent=2))

    def authorize_resume(self, token, attempt_limits, now):
        if not self.pause or not isinstance(token, str) or not secrets.compare_digest(token, self.pause['id']):
            raise ErrorProtocolError('Pause authorization invalid or already used; no paid requests sent')
        previous = dict(self.pause)
        engine = previous['engine']
        self.state.setdefault('resume_history', []).append(dict(previous, authorized_at=now))
        self.state.setdefault('attempt_limits', {}).update(attempt_limits)
        self.state['engines'][engine] = {'recent':[], 'consecutive':0}
        self.state['pause'] = None
        self._save()

    def attempt_limit(self, key, default):
        return self.state.get('attempt_limits', {}).get(key, default)

    def record(self, engine, failed, details, observed_at):
        if engine not in ENGINES or type(failed) is not bool:
            raise ErrorProtocolError('Invalid attempt observation')
        if self.pause:
            raise ErrorProtocolError('Paused: authorization required before further attempts')
        data = self.state['engines'].setdefault(engine, {'recent':[], 'consecutive':0})
        cost = details.get('reported_cost_usd')
        self.state['observed_attempts'] = self.state.get('observed_attempts', 0) + 1
        self.state['confirmed_cost_usd'] = str(Decimal(self.state.get('confirmed_cost_usd', '0'))
                                               + (Decimal(cost) if cost is not None else Decimal('0')))
        self.state['unknown_cost_attempts'] = self.state.get('unknown_cost_attempts', 0) + int(cost is None)
        data['consecutive'] = data['consecutive'] + 1 if failed else 0
        data['recent'] = (data['recent'] + [dict(details, failed=failed, at=observed_at)])[-20:]
        failures = sum(r['failed'] for r in data['recent'])
        consecutive_limit = self.policy['consecutive_limit']
        window_limit = self.policy['window_failure_limit']
        reason = None
        if data['consecutive'] >= consecutive_limit:
            reason = ('five_consecutive_failures' if consecutive_limit == 5
                      else f'{consecutive_limit}_consecutive_failures')
        elif window_limit is not None and len(data['recent']) == 20 and failures >= window_limit:
            reason = ('six_failures_in_twenty' if window_limit == 6
                      else f'{window_limit}_failures_in_twenty')
        if reason:
            self.state['pause'] = {'id':secrets.token_hex(12), 'engine':engine,
                'reason':reason, 'at':observed_at, 'window_count':len(data['recent']),
                'window_failures':failures, 'consecutive_failures':data['consecutive']}
        self._save()
        return self.pause

    def diagnose(self, client, now):
        """Best effort, after durable pause; absence of remote errors proves nothing."""
        engine = self.pause['engine']
        recent = self.state['engines'][engine]['recent']
        ids = {r.get('provider_task_id') for r in recent if r['failed'] and r.get('provider_task_id')}
        diagnostic = {'status':'unavailable'}
        try:
            report = client.get_api_errors(engine, datetime.fromisoformat(recent[0].get('started_at', recent[0]['at'])), now)
            matched = [r for r in report['records'] if r.get('id') in ids]
            diagnostic = {'status':'ok', 'account_records':len(report['records']),
                'matched_task_ids':len({r['id'] for r in matched}),
                'matched_error_codes':dict(Counter(str(r.get('error_code')) for r in matched)),
                'may_be_truncated':report.get('may_be_truncated', True)}
        except Exception as exc:
            diagnostic['error'] = sanitize_text(type(exc).__name__ + ': ' + str(exc), max_len=200)
        self.state['pause']['diagnostic'] = diagnostic
        self._save()
        return diagnostic

    def summary(self):
        engine = self.pause['engine']
        recent = self.state['engines'][engine]['recent']
        codes = Counter(str(r.get('task_status_code') or r.get('http_code') or 'unknown')
                        for r in recent if r['failed'])
        return {'engine':engine, 'pause_id':self.pause['id'], 'error_codes':dict(codes),
            'confirmed_cost_usd':self.state.get('confirmed_cost_usd', '0'),
            'unknown_cost_attempts':self.state.get('unknown_cost_attempts', 0)}
