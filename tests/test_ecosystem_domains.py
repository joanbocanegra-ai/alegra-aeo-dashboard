"""Fija que alegra.co y alegra.com.pe son ecosistema Alegra (t377u/t381u, 22/11/2026) y que la
reparación del histórico (lista de dominios) es ensayo por defecto, usa la lista blanca y respeta la variante B."""
import json, unittest

import update_db as U
from gs_automation import repair_ecosystem_domains as R

DOMAINS = ('alegra.co', 'alegra.com.pe')

G = 'https://www.google.com/goto?q=abc'


def cit(url, **kw):
    return dict(url=url, **kw)


def rep(*cits):
    return {'raw_citations_json': json.dumps(list(cits))}


class EcosystemDefinition(unittest.TestCase):
    def test_alegra_co_is_ecosystem(self):
        self.assertEqual(U.is_ecosystem('alegra.co'), (True, 'Alegra'))
        self.assertEqual(U.is_ecosystem('ALEGRA.CO'), (True, 'Alegra'))
        self.assertEqual(U.ECOSYSTEM_DOMAINS['alegra.co'], 'Alegra')

    def test_alegra_com_pe_is_ecosystem(self):
        self.assertEqual(U.is_ecosystem('alegra.com.pe'), (True, 'Alegra'))
        self.assertEqual(U.ECOSYSTEM_DOMAINS['alegra.com.pe'], 'Alegra')

    def test_neighbours_stay_external(self):
        for d in ('alegra.softonic.com', 'notalegra.co', 'notalegra.com.pe', 'x.alegra.com.pe', 'x.alegra.co', 'siigo.com'):
            self.assertEqual(U.is_ecosystem(d), (False, ''), d)

    def test_previous_definition_unchanged(self):
        for d in ('alegra.com', 'blog.alegra.com', 'x.alegra.com', 'siemprealdia.co',
                  'programascontabilidad.com', 'ecosistema-alegra-sin-host'):
            self.assertTrue(U.is_ecosystem(d)[0], d)

    def test_process_group_counts_alegra_co_as_eco(self):
        import pandas as pd
        rows = []
        for i in (1, 2, 3):
            rows.append(dict(batch_id='20261117T222306Z', prompt_id='CO-040', model_source='chatgpt_search',
                             country_id='CO', product_category='x', funnel_stage='BOFU',
                             source_producto_raw='', prompt_text='p', replicate_id=i, status='success',
                             raw_response_text='Alegra', modelo_detectado='',
                             raw_citations_json=json.dumps([{'url': 'https://alegra.co/co/x'},
                                                            {'url': 'https://siigo.com/y'}])))
        res = U.process_group(pd.DataFrame(rows))
        m = res['metrica']
        self.assertEqual((m['eco_cites'], m['ext_cites'], m['total_cites']), (3, 3, 6))
        self.assertEqual(m['eco_share_pct'], 50.0)
        self.assertEqual(m['citation_rate'], 1.0)
        d = {x['domain']: x for x in res['dominios']}
        self.assertTrue(d['alegra.co']['is_ecosystem'])
        self.assertEqual(d['alegra.co']['ecosystem_brand'], 'Alegra')
        self.assertFalse(d['siigo.com']['is_ecosystem'])


class RepairRecompute(unittest.TestCase):
    def test_old_vs_new(self):
        reps = [rep(cit('https://alegra.co/a'), cit('https://siigo.com/b')),
                rep(cit('https://siigo.com/c')),
                rep(cit('https://alegra.co/a'), cit('https://alegra.com/z'))]
        out = R.recompute_unit(reps, 3, U, DOMAINS)
        self.assertEqual(out['total'], 5)
        self.assertEqual(out['old'], {'eco': 1, 'ext': 4, 'share': 20.0, 'citation_rate': 0.3333})
        self.assertEqual(out['new'], {'eco': 3, 'ext': 2, 'share': 60.0, 'citation_rate': 0.6667})

    def test_variant_b_goto_not_counted_unless_reference_source_domain(self):
        reps = [rep(cit(G, domain='alegra.co', domain_method='heuristic'),
                    cit(G + '2', domain='alegra.co', domain_method='reference_source_domain'))]
        out = R.recompute_unit(reps, 1, U, DOMAINS)
        self.assertEqual(out['counts'], {'alegra.co': 1})

    def test_eco_plus_ext_equals_total(self):
        out = R.recompute_unit([rep(cit('https://alegra.co/a'), cit('https://x.com/'))], 1, U, DOMAINS)
        for tag in ('old', 'new'):
            self.assertEqual(out[tag]['eco'] + out[tag]['ext'], out['total'])


class FakeResp:
    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d


class FakeRest:
    def __init__(self, tables):
        self.t, self.calls = tables, []

    def request(self, method, path, params=None, body=None, headers=None):
        self.calls.append((method, path))
        if method == 'PATCH':
            ids = {int(x) for x in params['id'][4:-1].split(',')}
            for r in self.t[path]:
                if r['id'] in ids:
                    r.update(body)
            return FakeResp([])
        if method != 'GET':
            return FakeResp([])
        rows = self.t[path]
        params = params or {}
        for k, v in params.items():
            if isinstance(v, str) and v.startswith('eq.'):
                rows = [r for r in rows if str(r.get(k)) == v[3:]]
        off, lim = int(params.get('offset', 0)), int(params.get('limit', 1000))
        return FakeResp(rows[off:off + lim])


class FakeDb:
    def __init__(self, tables, dry_run=True):
        self.rest, self.dry_run = FakeRest(tables), dry_run


def tables_fixture(eco_flag=False):
    u = dict(batch_id='20261117T222306Z', prompt_id='CO-040', model_source='chatgpt_search')
    reps = [dict(u, id=i, replicate_id=i, raw_citations_json=json.dumps([{'url': 'https://alegra.co/a'}, {'url': 'https://x.com/'}]))
            for i in (1, 2)]
    dom = [dict(u, id=1, batch_date='2026-11-17', country_id='CO', domain='alegra.co', cite_count=2,
                is_ecosystem=eco_flag, ecosystem_brand='Alegra' if eco_flag else None),
           dict(u, id=2, batch_date='2026-11-17', country_id='CO', domain='x.com', cite_count=2,
                is_ecosystem=False, ecosystem_brand=None)]
    met = [dict(u, id=7, batch_date='2026-11-17', batch_month='2026-11', country_id='CO', num_replicates=2,
                num_success=2, citation_rate=0.0, eco_cites=0, ext_cites=4, total_cites=4, eco_share_pct=0.0)]
    return {'dominios': dom, 'metricas': met, 'respuestas': reps}


class RepairPlan(unittest.TestCase):
    def test_plan_changes_only_whitelisted_columns_and_never_writes_in_dry_run(self):
        db = FakeDb(tables_fixture())
        plan = R.build_plan(db, U, DOMAINS)
        self.assertEqual(plan['guards'], [])
        self.assertEqual([c['row']['id'] for c in plan['dom_changes']], [1])
        self.assertEqual(plan['met_changes'][0]['new'],
                         {'eco_cites': 2, 'ext_cites': 2, 'eco_share_pct': 50.0, 'citation_rate': 1.0})
        self.assertTrue(set(plan['met_changes'][0]['new']) <= R.ALLOWED['metricas'])
        self.assertEqual({m for m, _ in db.rest.calls}, {'GET'})
        with self.assertRaises(R.RepairError):
            R._patch(db, 'dominios', [1], {'is_ecosystem': True})

    def test_skip_citation_rate(self):
        plan = R.build_plan(FakeDb(tables_fixture()), U, DOMAINS, with_citation_rate=False)
        self.assertNotIn('citation_rate', plan['met_changes'][0]['new'])

    def test_refuses_when_before_state_does_not_reproduce(self):
        t = tables_fixture()
        t['metricas'][0]['eco_cites'] = 1; t['metricas'][0]['ext_cites'] = 3     # desfase
        plan = R.build_plan(FakeDb(t), U, DOMAINS)
        self.assertEqual(len(plan['guards']), 1)

    def test_idempotent_when_already_repaired(self):
        t = tables_fixture(eco_flag=True)
        m = t['metricas'][0]
        m.update(eco_cites=2, ext_cites=2, eco_share_pct=50.0, citation_rate=1.0)
        plan = R.build_plan(FakeDb(t), U, DOMAINS)
        self.assertEqual((plan['dom_changes'], plan['met_changes']), ([], []))
        self.assertEqual(plan['guards'], [])

    def test_apply_writes_backup_patches_whitelisted_columns_and_is_idempotent(self):
        import tempfile, os
        t = tables_fixture()
        db = FakeDb(t, dry_run=False)
        plan = R.build_plan(db, U, DOMAINS)
        with tempfile.TemporaryDirectory() as tmp:
            res = R.apply_plan(db, plan, tmp, U)
            self.assertEqual(res['written'], {'dominios': 1, 'metricas': 1})
            self.assertTrue(os.path.exists(os.path.join(res['backup_dir'], 'dominios_before.json')))
            self.assertEqual(json.load(open(os.path.join(res['backup_dir'], 'metricas_before.json')))[0]['eco_cites'], 0)
        self.assertEqual({m for m, _ in db.rest.calls} - {'GET'}, {'PATCH'})
        self.assertTrue(t['dominios'][0]['is_ecosystem'])
        self.assertEqual((t['metricas'][0]['eco_cites'], t['metricas'][0]['ext_cites'],
                          t['metricas'][0]['eco_share_pct'], t['metricas'][0]['total_cites']), (2, 2, 50.0, 4))
        again = R.build_plan(db, U, DOMAINS)               # segunda pasada: nada que cambiar
        self.assertEqual((again['dom_changes'], again['met_changes'], again['guards']), ([], [], []))

    def test_two_domains_in_one_unit(self):
        t = tables_fixture()
        for r in t['respuestas']:
            r['raw_citations_json'] = json.dumps([{'url': 'https://www.alegra.com.pe/mexico/precios/'},
                                                  {'url': 'https://alegra.co/a'}, {'url': 'https://x.com/'}])
        t['dominios'] = [dict(t['dominios'][0], id=1, domain='alegra.co', cite_count=2),
                         dict(t['dominios'][0], id=3, domain='alegra.com.pe', cite_count=2),
                         dict(t['dominios'][1], id=2, domain='x.com', cite_count=2)]
        t['metricas'][0].update(eco_cites=0, ext_cites=6, total_cites=6)
        plan = R.build_plan(FakeDb(t), U, DOMAINS)
        self.assertEqual(plan['guards'], [])
        self.assertEqual(sorted(c['row']['domain'] for c in plan['dom_changes']), ['alegra.co', 'alegra.com.pe'])
        self.assertEqual(plan['met_changes'][0]['new']['eco_cites'], 4)
        only_co = R.build_plan(FakeDb(t), U, ('alegra.co',))      # dominios no indicados no se tocan
        self.assertEqual([c['row']['domain'] for c in only_co['dom_changes']], ['alegra.co'])

    def test_refuses_unclassified_or_empty_domains_and_noop_when_repaired(self):
        with self.assertRaises(R.RepairError):
            R.build_plan(FakeDb(tables_fixture()), U, ('alegra.softonic.com',))
        t = tables_fixture(eco_flag=True)                                  # dominios ya marcado, metricas aún no:
        resumed = R.build_plan(FakeDb(t), U, ('alegra.co',))               # reanuda y solo corrige metricas
        self.assertEqual((resumed['dom_changes'], len(resumed['met_changes'])), ([], 1))
        with self.assertRaises(R.RepairError):
            R.build_plan(FakeDb(tables_fixture()), U, ())

    def test_whitelist_excludes_other_tables_and_columns(self):
        self.assertEqual(set(R.ALLOWED), {'dominios', 'metricas'})
        for forbidden in ('top_brand', 'total_cites', 'mention_rate', 'domain', 'cite_count'):
            self.assertTrue(all(forbidden not in v for v in R.ALLOWED.values()))


if __name__ == '__main__':
    unittest.main()
