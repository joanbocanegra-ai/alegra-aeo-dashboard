"""Reviewed, difference-only settlement; all writes are to temporary ledgers."""
import hashlib,json,tempfile,unittest
from pathlib import Path
from datetime import datetime,timezone
from gs_automation.ledger import SpendLedger
P='2026-10'
KEY='2026-10|CO-TEST|CO|google_aio|r01'

def digest(data):
    return hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def manual_event(ledger):
    original=Path(ledger._jsonl(P)).read_bytes()
    reserve=json.loads(original.splitlines()[0])
    plan={'schema':'gs.closed_cost_settlement/v1','period':P,'country':'CO',
          'settlement_id':'1'*64,'review_sha256':'2'*64,'audit_sha256':'3'*64,
          'source_journal_sha256':hashlib.sha256(original).hexdigest(),
          'closed_marker_sha256':'4'*64,'batch_id':'20261016T213528Z','released_usd':'0.0098',
          'adjustments':[{'unit_key':KEY,'attempt':1,'engine':'google_aio',
              'guard_before_usd':'0.0138','reported_usd':'0.004','release_usd':'0.0098',
              'reservation_minute':reserve['minute'],'provider_task_id':'synthetic-task',
              'archive_sha256':'5'*64}]}
    return {'kind':'reviewed_cost_settlement','amount':0,'ts':datetime.now(timezone.utc).isoformat(),
            'reason':'Explicit approval in a temporary test only','plan':plan,'plan_sha256':digest(plan)}

class SettlementReplayTests(unittest.TestCase):
    def test_settlement_releases_difference_without_erasing_charge_or_attempt(self):
        with tempfile.TemporaryDirectory() as td:
            ledger=SpendLedger(td)
            ledger.reserve(P,KEY,'CO','google_aio',.0138,1)
            ledger.record_outcome(P,KEY,1,'success',receipt={'reported_cost_usd':'0.004'})
            event=manual_event(ledger); state=ledger._load(P)
            ledger._apply(state,event); ledger._append(P,event,state)
            self.assertAlmostEqual(ledger.spent(P),.004)
            self.assertEqual(ledger.attempts(P,KEY),1)
            self.assertEqual(ledger.summary(P)['entries'],1)
            self.assertAlmostEqual(ledger.summary(P)['reserved_usd'],.0138)
            self.assertAlmostEqual(ledger.summary(P)['reported_cost_known_usd'],.004)
            self.assertAlmostEqual(ledger._rebuild(P)['spent'],.004)


def closed_fixture(td,cost='0.004'):
    from gs_automation.response_archive import ResponseArchive
    root=Path(td); state_dir=root/'state'; state_dir.mkdir()
    review_dir=root/'review'; review_dir.mkdir()
    ledger=SpendLedger(str(state_dir))
    ledger.reserve(P,KEY,'CO','google_aio',.0138,1)
    receipt={'provider_task_id':'synthetic-task','reported_cost_usd':cost,'http_code':200,'task_status_code':20000}
    body=json.dumps({'cost':float(cost),'tasks':[{'id':'synthetic-task','cost':float(cost)}]})
    ref=ResponseArchive(str(state_dir/'responses')).write(P,KEY,1,country='CO',engine='google_aio',
        response_text=body,receipt=receipt,extractor_version='synthetic-test-version')
    receipt['archive_reference']=ref
    ledger.record_outcome(P,KEY,1,'success',receipt=receipt)
    mx='2026-10|MX-TEST|MX|chatgpt_search|r01'
    ledger.reserve(P,mx,'MX','chatgpt_search',.0092,1)
    ledger.record_outcome(P,mx,1,'timeout_unknown')
    marker={'period':P,'country':'CO','batch_id':'20261016T213528Z','verification':{'rows':1}}
    (state_dir/f'published-{P}-CO.json').write_text(json.dumps(marker),encoding='utf-8')
    from decimal import Decimal
    release=str(Decimal('0.0138')-Decimal(cost))
    report={'mode':'read_only_review_no_settlement','period':P,'settlement_applied':False,
            'journal_sha256':hashlib.sha256(Path(ledger._jsonl(P)).read_bytes()).hexdigest(),
            'countries':{'CO':{'closed':True,'candidate_release_usd':release}}}
    details=[{'country':'CO','engine':'google_aio','unit_key':KEY,'attempt':1,
        'guard_usd':'0.0138','reported_cost_usd':cost,'eligible_for_reviewed_settlement':True,
        'candidate_release_usd':release,'proof':{'provider_task_id':'synthetic-task',
            'archive_path':ref['path'],'archive_sha256':ref['sha256'],'reported_cost_usd':cost}}]
    (review_dir/'review.json').write_text(json.dumps(report),encoding='utf-8')
    (review_dir/'attempts_audit.json').write_text(json.dumps(details),encoding='utf-8')
    return ledger,review_dir/'review.json',mx


class SettlementWorkflowTests(unittest.TestCase):
    def test_preview_and_explicit_apply_use_original_evidence_and_protect_mexico(self):
        from gs_automation import closed_run_settlement as S
        with tempfile.TemporaryDirectory() as td:
            ledger,review,mx=closed_fixture(td)
            before=Path(ledger._jsonl(P)).read_bytes()
            mx_record=dict(ledger._load(P)['cost_records'][json.dumps([mx,1],separators=(',',':'))])
            self.assertTrue(callable(getattr(S,'prepare_settlement',None)),'Missing evidence-bound preparation')
            plan=S.prepare_settlement(ledger.dir,str(review),period=P,country='CO')
            self.assertEqual(plan['released_usd'],'0.0098')
            self.assertEqual(Path(ledger._jsonl(P)).read_bytes(),before)
            result=S.apply_settlement(ledger.dir,str(review),period=P,country='CO',approved=True,
                expected_release_usd='0.0098',reason='Explicit test approval, temporary ledger only')
            self.assertTrue(result['applied'])
            self.assertTrue(Path(ledger._jsonl(P)).read_bytes().startswith(before))
            restarted=SpendLedger(ledger.dir)
            self.assertAlmostEqual(restarted.spent(P),.004+.0092)
            self.assertEqual(restarted._load(P)['cost_records'][json.dumps([mx,1],separators=(',',':'))],mx_record)
            self.assertEqual(restarted.attempts(P,KEY),1)
            self.assertEqual(restarted.attempts(P,mx),1)
            self.assertEqual(restarted.unknown_units(P),{mx})

    def test_reviewed_zero_cannot_be_refunded_again_as_unsent(self):
        from gs_automation.closed_run_settlement import apply_settlement
        with tempfile.TemporaryDirectory() as td:
            ledger,review,mx=closed_fixture(td,cost='0')
            apply_settlement(ledger.dir,str(review),period=P,country='CO',approved=True,
                expected_release_usd='0.0138',reason='Explicit synthetic zero-cost receipt review')
            with self.assertRaises(ValueError):
                ledger.settle_not_charged(P,KEY,1)
            self.assertAlmostEqual(ledger.spent(P),.0092)
            self.assertEqual(ledger.attempts(P,KEY),1)

    def test_changed_closed_marker_before_commit_blocks_application(self):
        from gs_automation import closed_run_settlement as S
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            ledger,review,mx=closed_fixture(td)
            original=Path(ledger._jsonl(P)).read_bytes(); prepare=S.prepare_settlement
            def changed(*args,**kwargs):
                plan=prepare(*args,**kwargs)
                (Path(ledger.dir)/f'published-{P}-CO.json').unlink()
                return plan
            with patch.object(S,'prepare_settlement',side_effect=changed):
                with self.assertRaises((ValueError,FileNotFoundError)):
                    S.apply_settlement(ledger.dir,str(review),period=P,country='CO',approved=True,
                        expected_release_usd='0.0098',reason='Synthetic concurrent marker change')
            self.assertEqual(Path(ledger._jsonl(P)).read_bytes(),original)

    def test_same_review_is_noop_after_new_process(self):
        from gs_automation.closed_run_settlement import apply_settlement
        with tempfile.TemporaryDirectory() as td:
            ledger,review,mx=closed_fixture(td)
            kwargs=dict(period=P,country='CO',approved=True,expected_release_usd='0.0098',reason='Synthetic approval')
            apply_settlement(ledger.dir,str(review),**kwargs)
            first=Path(ledger._jsonl(P)).read_bytes()
            result=apply_settlement(ledger.dir,str(review),**kwargs)
            self.assertTrue(result['already_applied'])
            self.assertEqual(result['additional_release_usd'],'0')
            self.assertEqual(Path(ledger._jsonl(P)).read_bytes(),first)
            self.assertAlmostEqual(SpendLedger(ledger.dir).spent(P),.004+.0092)

    def test_missing_approval_and_wrong_amount_cannot_change_journal(self):
        from gs_automation.closed_run_settlement import apply_settlement
        with tempfile.TemporaryDirectory() as td:
            ledger,review,mx=closed_fixture(td); original=Path(ledger._jsonl(P)).read_bytes()
            for kwargs in [dict(),dict(approved=1),dict(approved=True,expected_release_usd='NaN'),
                           dict(approved=True,expected_release_usd=True),dict(approved=True,expected_release_usd='0.02')]:
                with self.assertRaises(ValueError):
                    apply_settlement(ledger.dir,str(review),period=P,country='CO',reason='Synthetic review',**kwargs)
                self.assertEqual(Path(ledger._jsonl(P)).read_bytes(),original)

    def test_crash_after_append_before_index_recovers_without_second_release(self):
        from gs_automation.closed_run_settlement import apply_settlement
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            ledger,review,mx=closed_fixture(td)
            kwargs=dict(period=P,country='CO',approved=True,expected_release_usd='0.0098',reason='Synthetic approval')
            with patch('gs_automation.ledger._atomic_write',side_effect=OSError('Synthetic index failure')):
                with self.assertRaises(OSError): apply_settlement(ledger.dir,str(review),**kwargs)
            first=Path(ledger._jsonl(P)).read_bytes()
            self.assertAlmostEqual(SpendLedger(ledger.dir).spent(P),.004+.0092)
            result=apply_settlement(ledger.dir,str(review),**kwargs)
            self.assertTrue(result['already_applied'])
            self.assertEqual(Path(ledger._jsonl(P)).read_bytes(),first)
            self.assertEqual(SpendLedger(ledger.dir).attempts(P,KEY),1)

    def test_same_size_journal_corruption_invalidates_v3_cache(self):
        from gs_automation.closed_run_settlement import apply_settlement
        from gs_automation.ledger import LedgerCorrupt
        with tempfile.TemporaryDirectory() as td:
            ledger,review,mx=closed_fixture(td)
            apply_settlement(ledger.dir,str(review),period=P,country='CO',approved=True,
                expected_release_usd='0.0098',reason='Synthetic approval')
            path=Path(ledger._jsonl(P)); original=path.read_bytes()
            changed=original.replace(b'"reported_cost_usd": "0.004"',b'"reported_cost_usd": "0.003"',1)
            self.assertNotEqual(changed,original); self.assertEqual(len(changed),len(original))
            path.write_bytes(changed)
            with self.assertRaises(LedgerCorrupt): SpendLedger(ledger.dir).spent(P)

    def test_corrupt_original_and_stale_review_are_rejected(self):
        from gs_automation.closed_run_settlement import prepare_settlement
        from gs_automation.response_archive import ArchiveCorruptError
        with tempfile.TemporaryDirectory() as td:
            ledger,review,mx=closed_fixture(td)
            detail=json.loads(review.with_name('attempts_audit.json').read_bytes())[0]
            path=Path(ledger.dir)/'responses'/detail['proof']['archive_path']
            original=path.read_bytes(); path.write_bytes(original+b' ')
            with self.assertRaises(ArchiveCorruptError): prepare_settlement(ledger.dir,str(review),period=P,country='CO')
            path.write_bytes(original)
            ledger.record_outcome(P,mx,1,'timeout_unknown')
            with self.assertRaises(ValueError): prepare_settlement(ledger.dir,str(review),period=P,country='CO')

    def test_active_pause_and_collector_lock_are_not_bypassed(self):
        from gs_automation.closed_run_settlement import prepare_settlement,apply_settlement
        from gs_automation.lock import SingleInstanceLock,LockBusy
        with tempfile.TemporaryDirectory() as td:
            ledger,review,mx=closed_fixture(td)
            pause=Path(ledger.dir)/f'error-protocol-{P}-CO.json'
            pause.write_text(json.dumps({'pause':{'id':'synthetic-active-pause'}}))
            with self.assertRaises(ValueError): prepare_settlement(ledger.dir,str(review),period=P,country='CO')
            pause.unlink()
            with SingleInstanceLock(str(Path(ledger.dir)/'run.lock')):
                with self.assertRaises(LockBusy):
                    apply_settlement(ledger.dir,str(review),period=P,country='CO',approved=True,
                        expected_release_usd='0.0098',reason='Synthetic approval')

    def test_higher_later_charge_tops_up_and_still_blocks_new_paid_attempts(self):
        from gs_automation.closed_run_settlement import apply_settlement
        from gs_automation.ledger import CostDeviation
        with tempfile.TemporaryDirectory() as td:
            ledger,review,mx=closed_fixture(td)
            apply_settlement(ledger.dir,str(review),period=P,country='CO',approved=True,
                expected_release_usd='0.0098',reason='Synthetic approval')
            ledger.record_outcome(P,KEY,1,'success',receipt={'reported_cost_usd':'0.02'})
            self.assertAlmostEqual(SpendLedger(ledger.dir).spent(P),.02+.0092)
            with self.assertRaises(CostDeviation):
                SpendLedger(ledger.dir).reserve(P,'next','DO','google_aio',.0138,1,cap=12)

    def test_release_cannot_target_unknown_cost_or_reset_attempts(self):
        import copy
        from gs_automation.ledger import LedgerCorrupt
        with tempfile.TemporaryDirectory() as td:
            ledger=SpendLedger(td); ledger.reserve(P,KEY,'CO','google_aio',.0138,1)
            ledger.record_outcome(P,KEY,1,'timeout_unknown')
            event=manual_event(ledger); state=ledger._load(P); before=copy.deepcopy(state)
            with self.assertRaises(LedgerCorrupt): ledger._apply(state,event)
            self.assertEqual(state,before)
