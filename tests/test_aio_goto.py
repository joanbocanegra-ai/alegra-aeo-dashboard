import unittest
from gs_automation.aio_citations import extract_aio_citations, resolve_goto_domains, UNRESOLVED_GOTO, ALEGRA_UNSPECIFIED
G='https://google.com/goto?url=CAESabc'
class TestGoto(unittest.TestCase):
    def test_goto_reference_never_google(self):
        ov={'items':[{'markdown':'x [[1]](https://google.com/goto?url=OTHER) y','references':[
            {'url':G,'source':'programascontabilidad.com','title':'T'},
            {'url':G+'2','source':'Siigo Colombia','title':'Top 5 - Siigo.com'},
            {'url':G+'3','source':'YouTube','title':'v'},
            {'url':G+'4','source':'Alegra','title':'Blog'},
            {'url':G+'5','source':'Foo','title':'Igual que organico'}]}]}
        org=[{'type':'organic','title':'Igual que organico','breadcrumb':'https://escuela.alegra.com › x','url':G+'9'}]
        c=extract_aio_citations(ov,organic_items=org)
        # Variante B (ruta c, 19/11/2026): un goto cuenta solo con el dominio que informa
        # el proveedor en `source` (reference_source_domain); toda recuperación heurística
        # (sufijo de título, nombre de plataforma, breadcrumb orgánico) va solo a domain_c.
        self.assertEqual(len(c),5)  # goto footnote not double counted
        self.assertEqual([x['domain'] for x in c],
                         ['programascontabilidad.com',UNRESOLVED_GOTO,UNRESOLVED_GOTO,UNRESOLVED_GOTO,UNRESOLVED_GOTO])
        self.assertEqual([x['domain_method'] for x in c],
                         ['reference_source_domain','unresolved','unresolved','unresolved','unresolved'])
        self.assertEqual([(x.get('domain_c'),x.get('domain_c_method')) for x in c],
                         [(None,None),('siigo.com','title_suffix'),('youtube.com','source_name_map'),
                          (None,None),('escuela.alegra.com','organic_breadcrumb_same_serp')])
        resolve_goto_domains(c,{},{'alegra':{'blog.alegra.com':3,'alegra.com':3}})
        self.assertEqual((c[3]['domain'],c[3]['domain_c'],c[3]['domain_c_method']),
                         (UNRESOLVED_GOTO,ALEGRA_UNSPECIFIED,'alegra_source_name'))
        # Intención original: un goto nunca se atribuye a google (ni contado ni en sensibilidad).
        for x in c:
            for d in (x['domain'],x.get('domain_c') or ''):
                self.assertFalse(d=='google.com' or d.startswith('google.') or '.google.' in d,(x['url'],d))
    def test_real_urls_unchanged(self):
        ov={'markdown':'a [[1]](https://a.com/x)','references':[{'url':'https://www.a.com/x','title':'t'}]}
        self.assertEqual([x['domain'] for x in extract_aio_citations(ov)],['a.com','a.com'])

    def test_google_provider_source_is_unresolved(self):
        # La exclusión de envolturas solo rige con periodo medido >= 2026-12.
        DEC = '2026-12'
        excluded_src = [
            ('google.com', 'google.com'),
            ('www.google.com.co', 'google.com.co'),
            ('google.co.cr', 'google.co.cr'),
        ]
        counted_src = [
            ('maps.google.com', 'maps.google.com'),
            ('play.google.com', 'play.google.com'),
            ('support.google.com', 'support.google.com'),
            ('developers.google.com', 'developers.google.com'),
            ('programascontabilidad.com', 'programascontabilidad.com'),
        ]
        refs = [{'url': G + str(i), 'source': src, 'title': 'T'}
                for i, (src, _) in enumerate(excluded_src + counted_src)]
        c = extract_aio_citations({'items': [{'markdown': 'x', 'references': refs}]}, period=DEC)
        self.assertEqual(len(c), len(excluded_src) + len(counted_src))
        from gs_automation.aio_citations import (
            is_google_provider_host, EXCLUDED_GOOGLE, PROVIDER_SOURCE_GOOGLE, DIRECT_URL_GOOGLE,
        )
        for i, (src, host) in enumerate(excluded_src):
            self.assertEqual(c[i]['domain'], UNRESOLVED_GOTO, src)
            self.assertEqual(c[i]['domain_method'], 'unresolved', src)
            self.assertEqual(c[i]['domain_c'], host, src)
            self.assertEqual(c[i]['domain_c_method'], PROVIDER_SOURCE_GOOGLE, src)
            self.assertTrue(is_google_provider_host(src), src)
        for i, (src, host) in enumerate(counted_src, start=len(excluded_src)):
            self.assertEqual((c[i]['domain'], c[i]['domain_method']),
                             (host, 'reference_source_domain'), src)
            self.assertIsNone(c[i].get('domain_c'), src)
            if src != 'programascontabilidad.com':
                self.assertFalse(is_google_provider_host(src), src)

        # URL directa (dic-2026): searchviewer no cuenta; Play Store sí (siempre contó;
        # la prueba lo fija).
        direct = extract_aio_citations({'references': [
            {'url': 'https://www.google.com/searchviewer/10?svid=x', 'title': 'GOM Solutions'},
            {'url': 'https://play.google.com/store/apps/details?id=co.alegra.app', 'title': 'Alegra'},
        ]}, period=DEC)
        self.assertEqual(len(direct), 2)
        self.assertEqual(direct[0]['domain'], EXCLUDED_GOOGLE)
        self.assertEqual(direct[0]['domain_method'], DIRECT_URL_GOOGLE)
        self.assertEqual((direct[0]['domain_c'], direct[0]['domain_c_method']),
                         ('google.com', DIRECT_URL_GOOGLE))
        self.assertEqual((direct[1]['domain'], direct[1].get('domain_method')),
                         ('play.google.com', None))
        self.assertIsNone(direct[1].get('domain_c'))

        # Bordes: no son envolturas (mygoogle.com y google.com.evil.com siempre contaron;
        # ahora hay prueba que lo fija).
        for h in ('youtube.com', 'youtu.be', 'notgoogle.com', 'mygoogle.com',
                  'google.com.evil.com', 'gmail.com', 'google.abc.com', 'google.net.mx',
                  'google.org', 'google.dev'):
            self.assertFalse(is_google_provider_host(h), h)
        # Infraestructura (con o sin subdominio) sí es envoltura.
        for h in ('gstatic.com', 'www.gstatic.com', 'googleapis.com',
                  'lh3.googleusercontent.com', 'g.co', 'goo.gl'):
            self.assertTrue(is_google_provider_host(h), h)

    def test_wrapper_rule_uses_measured_period(self):
        """Noviembre (y la ausencia de periodo) no excluyen; diciembre sí."""
        from gs_automation.aio_citations import (
            EXCLUDED_GOOGLE, google_wrapper_rule_applies, DIRECT_URL_GOOGLE,
        )
        refs = {'references': [
            {'url': 'https://www.google.com/searchviewer/10?svid=x', 'title': 'GOM'},
            {'url': G, 'source': 'google.com', 'title': 'T'},
        ]}
        for period in (None, '2026-11', '2026-11-30', 'no-es-periodo', '20261119T155506Z'):
            self.assertFalse(google_wrapper_rule_applies(period), period)
            c = extract_aio_citations(refs, period=period)
            self.assertEqual(c[0]['domain'], 'google.com', period)
            self.assertIsNone(c[0].get('domain_method'), period)
            self.assertEqual((c[1]['domain'], c[1]['domain_method']),
                             ('google.com', 'reference_source_domain'), period)

        for period in ('2026-12', '2026-12-01', '2027-01'):
            self.assertTrue(google_wrapper_rule_applies(period), period)
            c = extract_aio_citations(refs, period=period)
            self.assertEqual(c[0]['domain'], EXCLUDED_GOOGLE, period)
            self.assertEqual(c[0]['domain_method'], DIRECT_URL_GOOGLE, period)
            self.assertEqual(c[1]['domain'], UNRESOLVED_GOTO, period)

    def test_counted_domain_excludes_tagged_google_but_keeps_november_rows(self):
        from update_db import counted_domain
        from gs_automation.aio_citations import EXCLUDED_GOOGLE, DIRECT_URL_GOOGLE
        # Extracción de diciembre: searchviewer no cuenta; Play Store sí.
        extracted = extract_aio_citations({'references': [
            {'url': 'https://www.google.com/searchviewer/10?svid=x', 'title': 'GOM'},
            {'url': 'https://play.google.com/store/apps/details?id=x', 'title': 'App'},
        ]}, period='2026-12')
        self.assertEqual(counted_domain(extracted[0]), '')
        self.assertEqual(counted_domain(extracted[1]), 'play.google.com')
        # Re-extraer noviembre: searchviewer sigue contando.
        nov_ex = extract_aio_citations({'references': [
            {'url': 'https://www.google.com/searchviewer/10?svid=x', 'title': 'GOM'},
        ]}, period='2026-11')
        self.assertEqual(counted_domain(nov_ex[0]), 'google.com')
        # Fila ya publicada en noviembre (DOM-030, sin domain_method): sigue contando
        # si se rematerializa desde el JSON guardado.
        nov = {'url': 'https://www.google.com/searchviewer/10?svid=CCYSESoPCg0vZy8xMXl3bl82YndyGAo',
               'domain': 'google.com', 'title': 'GOM Solutions'}
        self.assertEqual(counted_domain(nov), 'google.com')
        self.assertEqual(counted_domain({'url': G, 'domain': UNRESOLVED_GOTO,
                                         'domain_method': 'unresolved'}), '')
        self.assertEqual(counted_domain({'url': 'https://www.google.com/x',
                                         'domain': EXCLUDED_GOOGLE,
                                         'domain_method': DIRECT_URL_GOOGLE}), '')
        # provider_source_google vive en domain_c_method, no filtra por domain_method.
        self.assertEqual(counted_domain({'url': 'https://a.com/x', 'domain': 'a.com',
                                         'domain_method': 'reference_source_domain',
                                         'domain_c_method': 'provider_source_google'}), 'a.com')
