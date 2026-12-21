"""Explicit, evidence-bound reconciliation of closed-country reservation surplus.
No automatic settlement is performed by collection, publication or imports.
"""
import hashlib,json,re
from decimal import Decimal,InvalidOperation

_HASH=re.compile(r'^[0-9a-f]{64}$')

def _money(value):
    if value is None or isinstance(value,bool): raise ValueError('Unknown or invalid amount')
    try: amount=Decimal(str(value))
    except (InvalidOperation,ValueError,TypeError) as exc: raise ValueError('Invalid amount') from exc
    if not amount.is_finite() or amount<0: raise ValueError('Amount must be finite and nonnegative')
    return amount

def _digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def replay_settlement(state,event):
    """Apply a fully validated difference-only event; never change attempt history."""
    from .ledger import LedgerCorrupt
    try:
        plan=event['plan']; sid=plan['settlement_id']
        if event.get('kind')!='reviewed_cost_settlement' or _money(event.get('amount'))!=0:
            raise ValueError('Invalid settlement event')
        if not isinstance(event.get('reason'),str) or not event['reason'].strip():
            raise ValueError('Explicit review reason is required')
        if plan.get('schema')!='gs.closed_cost_settlement/v1' or event.get('plan_sha256')!=_digest(plan):
            raise ValueError('Settlement plan hash mismatch')
        for name in ('settlement_id','review_sha256','audit_sha256','source_journal_sha256','closed_marker_sha256'):
            if not isinstance(plan.get(name),str) or not _HASH.fullmatch(plan[name]):
                raise ValueError('Invalid settlement evidence digest')
        from .periods import is_valid_period
        if not is_valid_period(plan['period']) or not re.fullmatch(r'[A-Z]{2}',plan['country']):
            raise ValueError('Invalid settlement scope')
        if sid in state.get('reviewed_settlements',{}): raise ValueError('Duplicate settlement event')
        total=_money(plan['released_usd'])
        if not plan.get('adjustments') or total<=0: raise ValueError('No positive verified surplus')
        seen=set(); updates=[]; minutes={}; actual=Decimal(0)
        for item in plan['adjustments']:
            key=item['unit_key']; attempt=item['attempt']
            if isinstance(attempt,bool) or not isinstance(attempt,int) or attempt<1:
                raise ValueError('Invalid attempt identity')
            identity=json.dumps([key,attempt],separators=(',',':'))
            if identity in seen: raise ValueError('Duplicate attempt in settlement')
            seen.add(identity)
            tokens=key.split('|')
            if len(tokens)!=5 or (tokens[0],tokens[2],tokens[3])!=(plan['period'],plan['country'],item['engine']):
                raise ValueError('Attempt outside approved settlement scope')
            record=state['cost_records'].get(identity)
            if not record or record.get('country')!=plan['country'] or record.get('engine')!=item['engine']:
                raise ValueError('Attempt is not owned by this country and engine')
            if record.get('reported') is None or record.get('archive_error'):
                raise ValueError('Unknown cost or failed evidence remains protected')
            reported=_money(record['reported']); guard=_money(record['guard'])
            if reported>_money(record['reserved']) and _money(record.get('reviewed_bound',0))<reported:
                raise ValueError('Unreviewed cost deviation remains protected')
            release=_money(item['release_usd'])
            if guard!=_money(item['guard_before_usd']) or reported!=_money(item['reported_usd']):
                raise ValueError('Stale settlement amounts')
            if release<=0 or release!=guard-reported:
                raise ValueError('Release must be exactly the proven surplus')
            if not item.get('provider_task_id') or not _HASH.fullmatch(str(item.get('archive_sha256',''))):
                raise ValueError('Missing original response identity')
            minute=item['reservation_minute']
            if minute not in state['by_minute']: raise ValueError('Unknown reservation minute')
            minutes[minute]=minutes.get(minute,Decimal(0))+release
            actual+=release; updates.append((record,reported,release))
        if actual!=total or total>_money(state['by_country'].get(plan['country'],0)) or total>_money(state['spent']):
            raise ValueError('Settlement total is inconsistent')
        if any(value>_money(state['by_minute'][minute]) for minute,value in minutes.items()):
            raise ValueError('Settlement exceeds a minute reservation')
    except (ValueError,TypeError,KeyError,InvalidOperation) as exc:
        raise LedgerCorrupt('Invalid reviewed settlement; no budget released: '+str(exc)) from exc
    # All checks precede mutation. Preserve original reservations, charges,
    # attempts, entries, unknown-unit quarantine and evidence/deviation flags.
    for record,reported,release in updates:
        record['guard']=float(reported)
        record['settlement_id']=sid
        record['settled_reported_usd']=str(reported)
    state['spent']=float(Decimal(str(state['spent']))-total)
    country=plan['country']
    state['by_country'][country]=float(Decimal(str(state['by_country'][country]))-total)
    for minute,value in minutes.items():
        state['by_minute'][minute]=float(Decimal(str(state['by_minute'][minute]))-value)
    state.setdefault('reviewed_settlements',{})[sid]={
        'period':plan['period'],'country':country,'released_usd':str(total),
        'review_sha256':plan['review_sha256'],'audit_sha256':plan['audit_sha256'],
        'plan_sha256':event['plan_sha256'],'attempts':len(updates),'reason':event['reason']}
    state['accounting_version']=3


def _load_review(review_path,period,country):
    from pathlib import Path
    review_path=Path(review_path)
    raw=review_path.read_bytes(); audit_raw=review_path.with_name('attempts_audit.json').read_bytes()
    review=json.loads(raw); details=json.loads(audit_raw)
    if (review.get('mode')!='read_only_review_no_settlement' or review.get('period')!=period
            or review.get('settlement_applied') is not False
            or review.get('countries',{}).get(country,{}).get('closed') is not True):
        raise ValueError('Review does not authorize this closed-country scope')
    hashes={'review_sha256':hashlib.sha256(raw).hexdigest(),'audit_sha256':hashlib.sha256(audit_raw).hexdigest()}
    sid=_digest(dict(hashes,period=period,country=country))
    return review,details,hashes,sid


def prepare_settlement(directory,review_path,*,period,country):
    """Pure preview: recheck every original; never repair index or write state."""
    from pathlib import Path
    from .ledger import SpendLedger
    from .response_archive import ResponseArchive
    from .batchid import is_valid_batch_id
    directory=Path(directory)
    if not directory.is_dir(): raise ValueError('Existing state directory required')
    review,details,hashes,sid=_load_review(review_path,period,country)
    ledger=SpendLedger(str(directory)); state=ledger._rebuild(period)
    previous=state.get('reviewed_settlements',{}).get(sid)
    if previous:
        return dict(previous,settlement_id=sid,already_applied=True)
    journal=directory/f'ledger-{period}.jsonl'; raw=journal.read_bytes()
    source_sha=hashlib.sha256(raw).hexdigest()
    if source_sha!=review.get('journal_sha256'):
        raise ValueError('Journal changed since review; no release permitted')
    marker_path=directory/f'published-{period}-{country}.json'
    marker_raw=marker_path.read_bytes(); marker=json.loads(marker_raw)
    if (marker.get('period'),marker.get('country'))!=(period,country) or not is_valid_batch_id(marker.get('batch_id','')):
        raise ValueError('Country has no valid closed publication marker')
    pause_path=directory/f'error-protocol-{period}-{country}.json'
    if pause_path.exists() and json.loads(pause_path.read_bytes()).get('pause'):
        raise ValueError('Country has an active pause; no settlement')
    archive_dir=directory/'responses'
    if not archive_dir.is_dir(): raise ValueError('Original response archive missing')
    archive=ResponseArchive(str(archive_dir))
    reservations={}; outcomes={}; used_provider_ids=set()
    for line in raw.splitlines():
        if not line.strip(): continue
        event=json.loads(line); key=(event.get('unit_key'),event.get('attempt'))
        if event['kind']=='reserve':
            if key in reservations: raise ValueError('Duplicate reserved attempt')
            reservations[key]=event
        elif event['kind']=='outcome': outcomes.setdefault(key,[]).append(event)
        elif event['kind']=='reviewed_cost_settlement':
            used_provider_ids.update(x['provider_task_id'] for x in event['plan']['adjustments'])
    selected=[d for d in details if d.get('country')==country and d.get('eligible_for_reviewed_settlement') is True]
    if not selected: raise ValueError('No individually verified surplus for this country')
    adjustments=[]; seen=set(); ids=set(); total=Decimal(0)
    for item in selected:
        key=(item['unit_key'],item['attempt'])
        if key in seen: raise ValueError('Duplicate attempt in review')
        seen.add(key)
        record=state['cost_records'].get(json.dumps(list(key),separators=(',',':')))
        if not record or record.get('country')!=country or record.get('engine')!=item['engine']:
            raise ValueError('Reviewed attempt has wrong owner')
        if record.get('reported') is None or record.get('archive_error'):
            raise ValueError('Unknown costs or evidence failures cannot be released')
        guard=_money(record['guard']); reported=_money(record['reported'])
        if guard!=_money(item['guard_usd']) or reported!=_money(item['reported_cost_usd']):
            raise ValueError('Reviewed amounts no longer match journal')
        if len(outcomes.get(key,[]))!=1 or key not in reservations:
            raise ValueError('Attempt lacks a unique original outcome')
        receipt=outcomes[key][0].get('receipt') or {}; ref=receipt.get('archive_reference')
        proof=item.get('proof') or {}; provider_id=proof.get('provider_task_id')
        if not ref or not provider_id or provider_id in ids or provider_id in used_provider_ids:
            raise ValueError('Missing or reused provider task evidence')
        if (ref.get('path'),ref.get('sha256'))!=(proof.get('archive_path'),proof.get('archive_sha256')):
            raise ValueError('Archive reference differs from reviewed proof')
        doc=archive.load(ref)
        if (doc.get('period'),doc.get('country'),doc.get('engine'),doc.get('unit_key'),doc.get('attempt'))!=(period,country,item['engine'],key[0],key[1]):
            raise ValueError('Original response has wrong identity')
        body=json.loads(doc['body']); tasks=body.get('tasks') or []
        if len(tasks)!=1 or tasks[0].get('id')!=provider_id:
            raise ValueError('Original provider task does not match review')
        if receipt.get('provider_task_id')!=provider_id or (doc.get('receipt') or {}).get('provider_task_id')!=provider_id:
            raise ValueError('Receipt provider identity mismatch')
        costs=[_money(obj['cost']) for obj in (body,tasks[0]) if obj.get('cost') is not None]
        if (not costs or max(costs)!=reported or _money(receipt.get('reported_cost_usd'))!=reported
            or _money((doc.get('receipt') or {}).get('reported_cost_usd'))!=reported
            or _money(proof.get('reported_cost_usd'))!=reported):
            raise ValueError('Charge is not proven by original provider response')
        release=guard-reported
        if release<=0 or release!=_money(item['candidate_release_usd']):
            raise ValueError('Reviewed surplus mismatch')
        ids.add(provider_id); total+=release
        adjustments.append({'unit_key':key[0],'attempt':key[1],'engine':item['engine'],
            'guard_before_usd':str(guard),'reported_usd':str(reported),'release_usd':str(release),
            'reservation_minute':reservations[key]['minute'],'provider_task_id':provider_id,
            'archive_sha256':ref['sha256']})
    if total!=_money(review['countries'][country]['candidate_release_usd']):
        raise ValueError('Country release total differs from reviewed amount')
    if hashlib.sha256(journal.read_bytes()).hexdigest()!=source_sha:
        raise ValueError('Journal changed during evidence verification')
    plan=dict(hashes,schema='gs.closed_cost_settlement/v1',period=period,country=country,
        settlement_id=sid,source_journal_sha256=source_sha,
        closed_marker_sha256=hashlib.sha256(marker_raw).hexdigest(),batch_id=marker['batch_id'],
        released_usd=str(total),adjustments=adjustments)
    # Exercise the very same fail-closed replay validation WITHOUT writing.
    replay_settlement(state,{'kind':'reviewed_cost_settlement','amount':0,'reason':'Read-only validation',
                             'plan':plan,'plan_sha256':_digest(plan)})
    return plan


def apply_settlement(directory,review_path,*,period,country,approved=False,
                     expected_release_usd=None,reason=None):
    """Explicit application only, serialized with the collector's OS lock.

    A single append-only event covers the whole reviewed country. An index-write
    crash is recovered from that event; retrying cannot release the delta twice.
    """
    from pathlib import Path
    from datetime import datetime,timezone
    from .ledger import SpendLedger
    from .lock import SingleInstanceLock
    from .sanitize import sanitize_text
    if approved is not True or not isinstance(reason,str) or not reason.strip():
        raise ValueError('Explicit approval and a review reason are required')
    expected=_money(expected_release_usd)
    if expected<=0: raise ValueError('Explicit positive approved release is required')
    directory=Path(directory)
    if not directory.is_dir(): raise ValueError('Existing state directory required')
    with SingleInstanceLock(str(directory/'run.lock')):
        plan=prepare_settlement(str(directory),review_path,period=period,country=country)
        if _money(plan['released_usd'])!=expected:
            raise ValueError('Approved release does not equal verified difference')
        if plan.get('already_applied'):
            return {'applied':False,'already_applied':True,'settlement_id':plan['settlement_id'],
                    'released_usd':plan['released_usd'],'additional_release_usd':'0'}
        ledger=SpendLedger(str(directory)); state=ledger._rebuild(period)
        journal=Path(ledger._jsonl(period))
        if hashlib.sha256(journal.read_bytes()).hexdigest()!=plan['source_journal_sha256']:
            raise ValueError('Journal changed before commit')
        review_file=Path(review_path)
        for path,name in [(review_file,'review_sha256'),
                          (review_file.with_name('attempts_audit.json'),'audit_sha256'),
                          (directory/f'published-{period}-{country}.json','closed_marker_sha256')]:
            if hashlib.sha256(path.read_bytes()).hexdigest()!=plan[name]:
                raise ValueError('Approved evidence changed before commit')
        event={'kind':'reviewed_cost_settlement','amount':0,
               'ts':datetime.now(timezone.utc).isoformat(),
               'reason':sanitize_text(reason,max_len=1000),'plan':plan,'plan_sha256':_digest(plan)}
        ledger._apply(state,event)
        ledger._append(period,event,state)
        loaded=SpendLedger(str(directory))._rebuild(period)
        if loaded!=state: raise RuntimeError('Settlement readback differs from committed event')
        return {'applied':True,'already_applied':False,'settlement_id':plan['settlement_id'],
                'released_usd':plan['released_usd'],'additional_release_usd':plan['released_usd'],
                'budget_used_usd':loaded['spent'],'attempts_preserved':True}
