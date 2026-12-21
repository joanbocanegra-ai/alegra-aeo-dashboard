"""Metodología v2.7: resolución de enlaces google.com/goto de AI Overviews.

Desde nov-2026 DataForSEO entrega muchas referencias de AIO como
``https://google.com/goto?url=<token>``. Un GET a ``www.google.com/goto?url=<token>``
SIN seguir redirecciones devuelve ``302`` con el destino real en ``Location``.

Paso del flujo normal, entre la recolección y ``update_db.py``:

    python -m gs_automation.goto_resolution salida.csv [otra.csv ...] [--cache goto_cache.jsonl]

Reescribe ``raw_citations_json`` de las filas ``google_aio`` del TSV (en el mismo
archivo, con copia ``.pre-v27.bak``) y aplica la regla de calidad por lote.
``update_db.py`` se niega a publicar AIO con goto sin este paso.

Cadena v2.7 por referencia goto (aprobada por Joan el 21/12/2026):
  2 goto_http        Location del 302, sin envolturas de Google -> url/domain reales
  3 reference_source_domain  respaldo: host que informó el proveedor en ``source``
  4 own_brand_source ``source`` exactamente "Alegra" -> ecosistema-alegra-sin-host
                     (solo cuenta en el numerador de la citación; no en el Eco Share)
  5 unresolved       fuera de numerador y denominador
(El paso 1 es la URL directa, que no es goto y no pasa por aquí.)

Calidad: un lote AIO se publica solo si >= 95 % de sus goto se resuelven por HTTP.
Cada cita goto conserva la evidencia: ``goto_url`` (enlace original),
``domain_v26`` / ``domain_method_v26`` (valores previos) y ``resolution_step``.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from collections import Counter, defaultdict
from urllib.parse import parse_qs, urlsplit

from .aio_citations import (
    ALEGRA_UNSPECIFIED, UNRESOLVED_GOTO, is_google_goto, is_google_provider_host,
)

GOTO_ENDPOINT = 'https://www.google.com/goto?url='
OWN_BRAND_SOURCES = frozenset({'Alegra'})      # lista cerrada, coincidencia exacta
OWN_BRAND_METHOD = 'own_brand_source'
GOTO_HTTP_METHOD = 'goto_http'
QUALITY_MIN_PCT = 95.0
DEFAULT_PACE_S = float(os.environ.get('GS_GOTO_PACE_S', '1.2'))
_REDIRECT_CODES = (301, 302, 303, 307, 308)


class GotoBlocked(RuntimeError):
    """Google respondió 429 o /sorry/: se detiene todo, sin reintentar."""


def goto_token(url):
    return (parse_qs(urlsplit(url).query).get('url') or [''])[0]


def _norm_host(host):
    host = (host or '').lower().strip().rstrip('.')
    return host[4:] if host.startswith('www.') else host


def unwrap_google(url, depth=0):
    """Quita envolturas de Google: translate ``u=``, ``/url?q=``, ``*.translate.goog``."""
    if not url or depth > 3:
        return url
    p = urlsplit(url)
    h = (p.hostname or '').lower()
    q = parse_qs(p.query)
    if h in ('translate.google.com', 'translate.googleusercontent.com') and q.get('u'):
        return unwrap_google(q['u'][0], depth + 1)
    if (h == 'google.com' or h.endswith('.google.com')) and p.path == '/url' and (q.get('q') or q.get('url')):
        return unwrap_google((q.get('q') or q.get('url'))[0], depth + 1)
    if h.endswith('.translate.goog'):
        orig = h[:-len('.translate.goog')].replace('--', '\x00').replace('-', '.').replace('\x00', '-')
        return unwrap_google(f'{p.scheme}://{orig}{p.path}', depth + 1)
    return url


class GotoResolver:
    """Resuelve tokens goto por HTTP con caché JSONL reanudable y ritmo fijo.

    ``cache_path``: archivo JSONL (una línea por token). Si existe se reutiliza:
    los tokens ya resueltos no generan peticiones. Lanza GotoBlocked ante un 429
    o una página /sorry/ (no reintenta para no empeorar el bloqueo).
    """

    def __init__(self, cache_path=None, pace_s=DEFAULT_PACE_S, timeout=15, session=None):
        self.cache_path = cache_path
        self.pace_s = pace_s
        self.timeout = timeout
        self._session = session
        self.cache = {}
        self.requests = 0
        self._last = 0.0
        if cache_path and os.path.isfile(cache_path):
            with open(cache_path, encoding='utf-8') as f:
                for line in f:
                    if line.strip():
                        rec = json.loads(line)
                        self.cache[rec['token']] = rec

    @property
    def session(self):
        if self._session is None:
            import requests
            self._session = requests.Session()
        return self._session

    @staticmethod
    def ok(rec):
        return bool(rec) and rec.get('code') in _REDIRECT_CODES and bool(rec.get('host')) \
            and not is_google_provider_host(rec['host']) and not rec.get('blocked')

    def _get(self, url):
        wait = self.pace_s - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()
        self.requests += 1
        r = self.session.get(url, allow_redirects=False, timeout=self.timeout,
                             headers={'User-Agent': 'Mozilla/5.0'})
        return r.status_code, r.headers.get('Location')

    def _fetch(self, token):
        rec = {'token': token, 'ts': time.strftime('%Y-%m-%dT%H:%M:%S')}
        for attempt in range(3):
            try:
                code, loc = self._get(GOTO_ENDPOINT + token)
                if code == 301 and loc and '/goto?' in loc:
                    code, loc = self._get(loc)
                rec.update(code=code, location=loc, attempt=attempt + 1)
                if code >= 500:
                    time.sleep(3 * (attempt + 1) ** 2)
                    continue
                break
            except Exception as e:  # red / timeout
                rec.update(code='ERR', location=None, err=str(e)[:120], attempt=attempt + 1)
                time.sleep(3 * (attempt + 1) ** 2)
        loc = rec.get('location') or ''
        if rec.get('code') == 429 or '/sorry/' in loc:
            rec['blocked'] = True
        final = unwrap_google(loc) if loc else None
        rec['final_url'] = final
        try:
            rec['host'] = _norm_host(urlsplit(final).hostname) if final else None
        except ValueError:
            rec['host'] = None
        return rec

    def resolve(self, goto_url):
        """Devuelve {'final_url', 'host'} o None si no se pudo resolver."""
        token = goto_token(goto_url)
        if not token:
            return None
        rec = self.cache.get(token)
        if not self.ok(rec):
            rec = self._fetch(token)
            self.cache[token] = rec
            if self.cache_path:
                with open(self.cache_path, 'a', encoding='utf-8') as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + '\n')
            if rec.get('blocked'):
                raise GotoBlocked(f"Google bloqueó la resolución (code={rec.get('code')}); se detiene la corrida")
        return {'final_url': rec['final_url'], 'host': rec['host']} if self.ok(rec) else None


def apply_v27(citations, resolver):
    """Aplica la cadena v2.7 a las citas goto (muta y devuelve un Counter por paso).

    Idempotente: una cita que ya tiene ``resolution_step`` no se toca.
    """
    steps = Counter()
    for c in citations:
        if not isinstance(c, dict) or 'resolution_step' in c:
            continue
        url = c.get('url')
        if not is_google_goto(url):
            continue
        c['goto_url'] = url
        c['domain_v26'] = c.get('domain')
        c['domain_method_v26'] = c.get('domain_method')
        res = resolver.resolve(url)
        if res:
            c['url'], c['domain'], c['domain_method'] = res['final_url'], res['host'], GOTO_HTTP_METHOD
            step = 2
        elif c.get('domain_method') == 'reference_source_domain' and c.get('domain') \
                and c.get('domain') != UNRESOLVED_GOTO:
            step = 3
        elif (c.get('source') or '').strip() in OWN_BRAND_SOURCES:
            c['domain'], c['domain_method'] = ALEGRA_UNSPECIFIED, OWN_BRAND_METHOD
            step = 4
        else:
            c['domain'], c['domain_method'] = UNRESOLVED_GOTO, 'unresolved'
            step = 5
        c['resolution_step'] = step
        steps[step] += 1
    return steps


def is_own_brand_no_host(cit):
    """Paso 4: cuenta para la citación del ecosistema, nunca para el Eco Share."""
    return isinstance(cit, dict) and cit.get('domain_method') == OWN_BRAND_METHOD


def pending_gotos(citations):
    """Citas goto que todavía no pasaron por la cadena v2.7."""
    return [c for c in citations if isinstance(c, dict) and is_google_goto(c.get('url'))
            and 'resolution_step' not in c]


def quality_by_batch(rows):
    """rows: iterable de (batch_id, citations). -> {batch: {'goto', 'http', 'pct', 'ok'}}."""
    acc = defaultdict(Counter)
    for batch_id, cits in rows:
        for c in cits:
            if isinstance(c, dict) and c.get('goto_url'):
                acc[batch_id]['goto'] += 1
                acc[batch_id]['http'] += c.get('resolution_step') == 2
    out = {}
    for b, n in acc.items():
        pct = round(100.0 * n['http'] / n['goto'], 2) if n['goto'] else 100.0
        out[b] = {'goto': n['goto'], 'http': n['http'], 'pct': pct, 'ok': pct >= QUALITY_MIN_PCT}
    return out


def _parse(raw):
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return v if isinstance(v, list) else []
    except Exception:
        return None


def resolve_tsv(path, resolver, in_place=True):
    """Resuelve las goto de las filas google_aio de un TSV de salida del pipeline."""
    import pandas as pd
    df = pd.read_csv(path, sep='\t', dtype=str, keep_default_na=False)
    df.columns = [c.strip() for c in df.columns]
    steps = Counter()
    rows_q = []
    bad_json = 0
    for i, r in df.iterrows():
        if r.get('model_source') != 'google_aio':
            continue
        cits = _parse(r.get('raw_citations_json'))
        if cits is None:
            bad_json += 1
            continue
        s = apply_v27(cits, resolver)
        if s:
            steps.update(s)
            df.at[i, 'raw_citations_json'] = json.dumps(cits, ensure_ascii=False)
        rows_q.append((r.get('batch_id'), cits))
    if in_place and steps:
        bak = path + '.pre-v27.bak'
        if not os.path.exists(bak):
            shutil.copy2(path, bak)
        df.to_csv(path, sep='\t', index=False)
    return {'archivo': path, 'pasos': dict(steps), 'json_invalido': bad_json,
            'calidad': quality_by_batch(rows_q), 'peticiones_http': resolver.requests}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('paths', nargs='+', help='TSV de salida del pipeline (los que lee update_db.py)')
    ap.add_argument('--cache', default=os.environ.get('GS_GOTO_CACHE', 'goto_cache.jsonl'))
    ap.add_argument('--pace', type=float, default=DEFAULT_PACE_S)
    a = ap.parse_args(argv)
    resolver = GotoResolver(cache_path=a.cache, pace_s=a.pace)
    ok = True
    for p in a.paths:
        try:
            rep = resolve_tsv(p, resolver)
        except GotoBlocked as e:
            print(f'BLOQUEO: {e}. El TSV {p} no se modificó; reintentar más tarde.')
            return 2
        print(json.dumps(rep, ensure_ascii=False))
        for b, q in rep['calidad'].items():
            if not q['ok']:
                ok = False
                print(f"CALIDAD: lote {b} resolvió por HTTP {q['http']}/{q['goto']} goto "
                      f"({q['pct']} % < {QUALITY_MIN_PCT} %): no publicar ese lote.")
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
