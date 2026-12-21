"""Provider input contracts: no paid calls or reservations on invalid country inputs."""
import tempfile,unittest
from tests.test_sequential_orchestrator import make,country_rows
from gs_automation.preflight import PreflightError

class InputContractTests(unittest.TestCase):
    def test_overlong_google_prompt_blocks_entire_country_before_spend(self):
        with tempfile.TemporaryDirectory() as td:
            rows=country_rows()
            rows[0]['prompt_text']='x'*701
            job,client,_,ledger,_=make(td,rows)
            with self.assertRaises(PreflightError):
                job.run(stop_after_country='MX')
            self.assertFalse(client.calls)
            self.assertEqual(ledger.spent('2026-10'),0)

    def test_boundaries_are_characters_not_utf8_bytes_and_text_is_unchanged(self):
        from gs_automation.api import build_payload
        for engine,limit in [('google_aio',700),('chatgpt_search',2000)]:
            unit={'prompt_id':'CO-100','prompt_text':'á'*limit,'location_code':'2170'}
            original=dict(unit)
            self.assertEqual(build_payload(engine,unit)[0]['keyword'],unit['prompt_text'])
            self.assertEqual(unit,original)
            unit['prompt_text']+='á'
            with self.assertRaises((PreflightError,ValueError)):
                build_payload(engine,unit)

    def test_prepare_and_check_only_expose_invalid_inputs_without_paid_calls(self):
        with tempfile.TemporaryDirectory() as td:
            rows=country_rows(); rows[0]['prompt_text']='x'*701
            job,client,_,_,_=make(td,rows)
            prepared=job.prepare()['countries']['MX']
            self.assertFalse(prepared['inputs_ok'])
            self.assertEqual(prepared['input_contracts']['invalid_units'],1)
            self.assertFalse(client.calls)

    def test_input_contract_does_not_replace_missing_location_with_a_default(self):
        from gs_automation.input_contracts import validate_units
        for loc in ['', '9999','2170']:
            report=validate_units([{'prompt_id':'MX-001','model_source':'google_aio',
                'country_iso':'MX','prompt_text':'Alegra','location_code':loc}])
            self.assertFalse(report['ok'])

    def test_google_mobile_is_rejected_while_collector_sends_windows(self):
        from gs_automation.input_contracts import validate_units
        report=validate_units([{'prompt_id':'CO-100','model_source':'google_aio',
            'country_iso':'CO','prompt_text':'Alegra','location_code':'2170','device':'mobile'}])
        self.assertFalse(report['ok'])

    def test_concrete_client_cannot_send_an_invalid_keyword(self):
        from gs_automation.api import DfsClient
        calls=[]
        def transport(*args):
            calls.append(args)
            raise AssertionError('Transport must not be reached for invalid inputs')
        client=DfsClient('synthetic-login','synthetic-password','https://api.dataforseo.com',
                         transport=transport,max_attempts=1)
        for text in ['',None,'x'*701,'text\x00text']:
            with self.assertRaises((ValueError,PreflightError)):
                client.post_unit('google_aio',{'prompt_id':'CO-100','prompt_text':text,
                    'location_code':'2170'},'/not-sent')
        self.assertFalse(calls)
