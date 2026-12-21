"""Monthly refresh acceptance. Synthetic Sheet responses; no paid requests."""
import csv, io, json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from datetime import datetime, timezone
from tests.test_sequential_orchestrator import country_rows
from gs_automation.monthly_catalog import resolve_document, CatalogNotPrepared
from gs_automation.catalog_snapshot import (SHEET_CSV_URL, SnapshotCorruptError,
    MissingOriginalSnapshot, CatalogFetchError)


def csv_text(label='first'):
    rows=country_rows(label)
    s=io.StringIO(); w=csv.DictWriter(s,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
    return s.getvalue()

def config(td):
    return {'period':'2026-10','scope':{'countries':['MX','CO','DO','CR'],'priority':'P1'},
        'catalog':{'source':{'enabled':True,'url':SHEET_CSV_URL,'snapshots_root':os.path.join(td,'catalog')}},
        'checkpoint':{'dir':os.path.join(td,'state')}}

class MonthlyCatalogAcceptance(unittest.TestCase):
    def test_cli_free_prepare_catalog_without_budget_or_credentials(self):
        from gs_automation.sequential_cli import main
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'config.json';path.write_text(json.dumps(config(td)),encoding='utf-8')
            with patch('gs_automation.catalog_snapshot.urllib_fetch_csv',return_value=(200,csv_text())) as fetch:
                self.assertEqual(main(['--config',str(path),'--prepare-catalog']),0)
                self.assertEqual(fetch.call_count,1)

    def test_new_month_reads_sheet_but_resume_does_not(self):
        with tempfile.TemporaryDirectory() as td:
            doc=config(td);calls=[]
            def first(url,**kw):calls.append(url);return 200,csv_text('first')
            a,one=resolve_document(doc,allow_fetch=True,transport=first)
            self.assertEqual(one['units_total'],8)
            def forbidden(*a,**kw):raise AssertionError('Resume attempted a download')
            b,two=resolve_document(doc,allow_fetch=True,transport=forbidden)
            self.assertEqual(a['catalog']['hash'],b['catalog']['hash'])
            self.assertTrue(two['snapshot_reused'])
            doc['period']='2026-11'
            c,three=resolve_document(doc,allow_fetch=True,transport=lambda *a,**k:(200,csv_text('changed-day16')))
            self.assertNotEqual(a['catalog']['hash'],c['catalog']['hash'])
            self.assertTrue(three['snapshot_created'])

    def test_check_only_never_downloads_or_creates_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(CatalogNotPrepared):
                resolve_document(config(td),transport=lambda *a,**k:self.fail('network called'))
            self.assertFalse((Path(td)/'catalog').exists())

    def test_corrupt_snapshot_is_not_silently_refetched(self):
        with tempfile.TemporaryDirectory() as td:
            doc=config(td);resolved,_=resolve_document(doc,allow_fetch=True,transport=lambda *a,**k:(200,csv_text()))
            Path(resolved['catalog']['path']).write_text('damaged',encoding='utf-8')
            with self.assertRaises(SnapshotCorruptError):
                resolve_document(doc,allow_fetch=True,transport=lambda *a,**k:self.fail('network called'))

    def test_missing_original_with_existing_state_blocks_download(self):
        with tempfile.TemporaryDirectory() as td:
            doc=config(td);state=Path(doc['checkpoint']['dir']);state.mkdir();(state/'ledger-2026-10.jsonl').write_text('{}')
            with self.assertRaises(MissingOriginalSnapshot):
                resolve_document(doc,allow_fetch=True,transport=lambda *a,**k:self.fail('network called'))

    def test_html_instead_of_sheet_is_rejected_without_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            doc=config(td)
            with self.assertRaises(CatalogFetchError):
                resolve_document(doc,allow_fetch=True,transport=lambda *a,**k:(200,'<html>login</html>'))
            self.assertFalse((Path(td)/'catalog'/'2026-10').exists())

    def test_period_uses_colombia_not_utc_at_month_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            doc=config(td);doc['period']=None
            resolved,_=resolve_document(doc,allow_fetch=True,now=datetime(2026,11,1,2,0,tzinfo=timezone.utc),
                transport=lambda *a,**k:(200,csv_text()))
            self.assertEqual(resolved['period'],'2026-10')

if __name__=='__main__':unittest.main()
