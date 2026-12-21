"""Pruebas de gs_automation.goto_resolution (sin red: sesión HTTP simulada).

Correr desde la raíz de golden-stack:  python -m pytest tests/test_goto_resolution.py -q
"""
import json

import pytest

from gs_automation.goto_resolution import (
    GotoBlocked, GotoResolver, apply_v27, is_own_brand_no_host, pending_gotos,
    quality_by_batch, unwrap_google,
)

GOTO = 'https://google.com/goto?url=TOKEN'


class FakeResp:
    def __init__(self, code, loc=None):
        self.status_code = code
        self.headers = {'Location': loc} if loc else {}


class FakeSession:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def get(self, url, **kw):
        assert kw.get('allow_redirects') is False
        self.calls.append(url)
        tok = url.split('url=', 1)[1]
        return self.answers[tok]


def resolver(answers, **kw):
    return GotoResolver(session=FakeSession(answers), pace_s=0, **kw)


def goto(tok, **extra):
    c = {'title': 't', 'url': f'https://google.com/goto?url={tok}', 'domain': 'goto-unresolved',
         'domain_method': 'unresolved'}
    c.update(extra)
    return c


def test_paso2_http():
    r = resolver({'A': FakeResp(302, 'https://www.alegra.com/colombia/x')})
    cits = [goto('A'), {'url': 'https://siigo.com/', 'domain': 'siigo.com'}]
    steps = apply_v27(cits, r)
    assert steps == {2: 1}
    c = cits[0]
    assert (c['url'], c['domain'], c['domain_method'], c['resolution_step']) == \
        ('https://www.alegra.com/colombia/x', 'alegra.com', 'goto_http', 2)
    assert c['goto_url'] == 'https://google.com/goto?url=A'
    assert c['domain_v26'] == 'goto-unresolved' and c['domain_method_v26'] == 'unresolved'
    assert 'resolution_step' not in cits[1]


def test_envolturas_google():
    assert unwrap_google('https://translate.google.com/translate?u=https://x.com/a') == 'https://x.com/a'
    assert unwrap_google('https://www.google.com/url?q=https://y.org/b') == 'https://y.org/b'
    assert unwrap_google('https://blog-alegra-com.translate.goog/p') == 'https://blog.alegra.com/p'
    r = resolver({'A': FakeResp(302, 'https://www.google.com/url?q=https://blog.alegra.com/z')})
    cits = [goto('A')]
    apply_v27(cits, r)
    assert cits[0]['domain'] == 'blog.alegra.com'


def test_destino_google_no_cuenta_y_cae_a_paso3():
    r = resolver({'A': FakeResp(302, 'https://www.google.com/')})
    cits = [goto('A', domain='siigo.com', domain_method='reference_source_domain')]
    assert apply_v27(cits, r) == {3: 1}
    assert cits[0]['domain'] == 'siigo.com'


def test_paso4_y_paso5():
    r = resolver({'A': FakeResp(404), 'B': FakeResp(404), 'C': FakeResp(404)})
    cits = [goto('A', source='Alegra'), goto('B', source='Alegra Colombia'), goto('C', source='Facebook')]
    assert apply_v27(cits, r) == {4: 1, 5: 2}
    assert is_own_brand_no_host(cits[0]) and cits[0]['domain'] == 'ecosistema-alegra-sin-host'
    assert cits[1]['domain'] == 'goto-unresolved' and cits[2]['domain'] == 'goto-unresolved'


def test_bloqueo_detiene():
    r = resolver({'A': FakeResp(429)})
    with pytest.raises(GotoBlocked):
        apply_v27([goto('A')], r)
    r = resolver({'A': FakeResp(302, 'https://www.google.com/sorry/index?continue=x')})
    with pytest.raises(GotoBlocked):
        apply_v27([goto('A')], r)


def test_idempotente_y_cache(tmp_path):
    cache = tmp_path / 'c.jsonl'
    s = FakeSession({'A': FakeResp(302, 'https://alegra.com/')})
    r = GotoResolver(cache_path=str(cache), session=s, pace_s=0)
    cits = [goto('A')]
    apply_v27(cits, r)
    assert apply_v27(cits, r) == {}          # ya tiene resolution_step
    r2 = GotoResolver(cache_path=str(cache), session=FakeSession({}), pace_s=0)
    cits2 = [goto('A')]
    apply_v27(cits2, r2)                     # sale de la caché, sin red
    assert cits2[0]['domain'] == 'alegra.com' and r2.requests == 0
    assert len(s.calls) == 1


def test_calidad_y_pendientes():
    ok = [{'goto_url': 'g', 'resolution_step': 2}] * 19 + [{'goto_url': 'g', 'resolution_step': 5}]
    bad = [{'goto_url': 'g', 'resolution_step': 2}] * 18 + [{'goto_url': 'g', 'resolution_step': 5}] * 2
    q = quality_by_batch([('L1', ok), ('L2', bad)])
    assert q['L1']['ok'] and q['L1']['pct'] == 95.0
    assert not q['L2']['ok']
    assert len(pending_gotos([goto('A'), {'url': 'https://x.com'}])) == 1
