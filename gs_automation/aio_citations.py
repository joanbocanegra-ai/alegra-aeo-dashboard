"""Extract actual AIO sources, not overview paragraphs or ordinary product links."""
from __future__ import annotations
import re
from urllib.parse import urlsplit

_NUMBERED_CITATION = re.compile(r'\[\[\d+\]\]\(')
# Since 2026-11 DataForSEO returns many AIO/organic links as opaque Google
# redirects (https://google.com/goto?url=<encrypted>). Their hostname is NOT
# the cited site, so it must never be counted as the domain "google.com".
_GOTO = re.compile(r'^https?://(?:www\.)?google\.[a-z.]+/goto\?', re.I)
_DOMAIN_SHAPED = re.compile(r'^[a-z0-9-]+(?:\.[a-z0-9-]+)+$')
_TITLE_SUFFIX = re.compile(r'[-|–]\s*([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[a-z]{2,6})\s*$')
UNRESOLVED_GOTO = 'goto-unresolved'
# Display names Google shows as reference ``source`` -> canonical host.
# Only unambiguous platforms; brand names with several hosts (e.g. "Alegra")
# are resolved by the corpus pass (resolve_goto_domains) or stay flagged.
SOURCE_NAME_HOSTS = {
    'youtube': 'youtube.com', 'facebook': 'facebook.com', 'instagram': 'instagram.com',
    'tiktok': 'tiktok.com', 'linkedin': 'linkedin.com', 'reddit': 'reddit.com',
    'x': 'x.com', 'wikipedia': 'es.wikipedia.org', 'dian': 'dian.gov.co',
    'dgii': 'dgii.gov.do', 'capterra': 'capterra.com',
}


def is_google_goto(url):
    return isinstance(url, str) and bool(_GOTO.match(url))


# Envolturas e infraestructura de Google que no se cuentan como el sitio citado
# (goto con source en uno de estos hosts, o URL directa al mismo host).
# La exclusión SOLO se aplica si extract_aio_citations recibe un periodo MEDIDO
# >= 2026-12 (GOOGLE_WRAPPER_RULE_FROM_PERIOD). Se usa el periodo del manifiesto
# / de la corrida (YYYY-MM), no la fecha del batch_id ni de la corrida, para que
# re-extraer noviembre nunca cambie lo publicado. Sin periodo, o con un valor
# no interpretable, la exclusión NO se aplica (protege datos históricos; las
# corridas nuevas deben pasar period explícitamente).
# Familias (tras quitar www.):
#   * Solo la raíz: google.<tld> EXCEPTO los gTLD de contenido en
#     _GOOGLE_CONTENT_TLDS (hoy: org, dev — sitios propios, como support. /
#     developers.); google.com.<cc> y google.co.<cc> con cc de exactamente
#     2 letras (google.com, www.google.com, google.com.co, google.co.cr).
#     SIN otros subdominios: play., support., developers., maps. cuentan.
#     google.abc.com y google.net.mx NO son envolturas (no son com/co + cc).
#   * Infraestructura, CON subdominios: googleusercontent.com, gstatic.com,
#     googleapis.com, g.co, goo.gl.
# No se incluyen youtube.com, youtu.be, gmail.com, blogger.com, mygoogle.com
# ni google.com.evil.com.
GOOGLE_WRAPPER_RULE_FROM_PERIOD = '2026-12'
_GOOGLE_PROVIDER_EXACT = frozenset({
    'g.co', 'goo.gl', 'googleusercontent.com', 'gstatic.com', 'googleapis.com',
})
_GOOGLE_PROVIDER_SUFFIX = tuple('.' + h for h in _GOOGLE_PROVIDER_EXACT)
# google.<tld> de contenido propio: cuentan, no se excluyen.
_GOOGLE_CONTENT_TLDS = frozenset({'org', 'dev'})
PROVIDER_SOURCE_GOOGLE = 'provider_source_google'
DIRECT_URL_GOOGLE = 'direct_url_google'
# Centinela en `domain` para una URL directa excluida (análogo a goto-unresolved).
EXCLUDED_GOOGLE = 'google-unresolved'


def measured_period_month(period):
    """Normaliza un periodo medido a 'YYYY-MM', o None si falta o no sirve.

    Acepta '2026-12' y '2026-12-01'. No acepta un batch_id (20261119T…).
    """
    if not period or not isinstance(period, str):
        return None
    m = re.match(r'^(\d{4})-(\d{2})(?:-\d{2})?$', period.strip())
    if not m:
        return None
    year, month = int(m.group(1)), int(m.group(2))
    if month < 1 or month > 12:
        return None
    return f'{year:04d}-{month:02d}'


def google_wrapper_rule_applies(period):
    """True solo cuando el periodo MEDIDO es >= diciembre de 2026.

    Sin periodo o con un valor no interpretable: False (no se excluye).
    """
    month = measured_period_month(period)
    return bool(month) and month >= GOOGLE_WRAPPER_RULE_FROM_PERIOD


def require_measured_period_month(period):
    """Para corridas nuevas: devuelve el mes medido 'YYYY-MM' o lanza ValueError.

    Acepta YYYY-MM y YYYY-MM-DD (igual que measured_period_month) y el
    formato semanal del pipeline, YYYY-Www, tomando el mes del lunes ISO
    (periods.month_of). No se usa en extract_aio_citations ni en
    re-extracciones históricas: ahí, sin mes, la exclusión no se aplica.
    """
    month = measured_period_month(period)
    if month:
        return month
    from .periods import is_weekly, month_of
    if isinstance(period, str) and is_weekly(period):
        return month_of(period)
    raise ValueError(
        "periodo medido ilegible (%r): la corrida no puede aplicar "
        "la regla de envolturas de Google; no se continúa." % (period,)
    )


def is_google_provider_host(host):
    """True si *host* es envoltura o infraestructura de Google (no un sitio de contenido)."""
    h = _norm_host(host if isinstance(host, str) else '')
    if not h:
        return False
    if h in _GOOGLE_PROVIDER_EXACT or h.endswith(_GOOGLE_PROVIDER_SUFFIX):
        return True
    labels = h.split('.')
    if labels[0] != 'google':
        return False
    rest = labels[1:]
    if len(rest) == 1 and rest[0].isalpha() and 2 <= len(rest[0]) <= 6:
        return rest[0] not in _GOOGLE_CONTENT_TLDS
    if (len(rest) == 2 and rest[0] in ('com', 'co')
            and rest[1].isalpha() and len(rest[1]) == 2):
        return True
    return False


def _norm_host(host):
    host = (host or '').lower().strip().rstrip('.')
    return host[4:] if host.startswith('www.') else host


def _norm_title(title):
    return re.sub(r'\s+', ' ', (title or '').strip().lower().rstrip('.… '))


def breadcrumb_host(breadcrumb):
    m = re.match(r'(https?://[^ ›]+)', breadcrumb or '')
    if not m:
        return ''
    try:
        return _norm_host(urlsplit(m.group(1)).hostname)
    except ValueError:
        return ''


def resolve_goto_domain(source='', title='', organic_title_hosts=None):
    """Recover the cited host of a goto link from data already in the response.

    Returns (domain, method). Never returns google.com for a goto link.
    """
    # Variante B v2 (ruta c, 19/11/2026, aprobada por Joan): el host que informa el
    # proveedor en `source` se evalúa ANTES que cualquier coincidencia por título o
    # heurística. Así una goto con `source` en forma de dominio siempre cuenta
    # (reference_source_domain), aunque su título coincida con un orgánico del SERP.
    s = _norm_host(source if isinstance(source, str) else '')
    if s and _DOMAIN_SHAPED.match(s):
        return s, 'reference_source_domain'
    t = _norm_title(title)
    if organic_title_hosts and t in organic_title_hosts:
        return organic_title_hosts[t], 'organic_breadcrumb_same_serp'
    m = _TITLE_SUFFIX.search(title or '')
    if m:
        return _norm_host(m.group(1)), 'title_suffix'
    if s in SOURCE_NAME_HOSTS:
        return SOURCE_NAME_HOSTS[s], 'source_name_map'
    return UNRESOLVED_GOTO, 'unresolved'


def organic_title_index(items):
    """title -> host from organic breadcrumbs of the same SERP (unique titles only)."""
    seen = {}
    for it in items or []:
        if isinstance(it, dict) and it.get('type') == 'organic':
            host = breadcrumb_host(it.get('breadcrumb'))
            if not host and isinstance(it.get('url'), str) and not is_google_goto(it['url']):
                host = _norm_host(urlsplit(it['url']).hostname)
            t = _norm_title(it.get('title'))
            if host and t:
                seen.setdefault(t, set()).add(host)
    return {t: next(iter(h)) for t, h in seen.items() if len(h) == 1}


def extract_aio_citations(overview, organic_items=None, period=None):
    """Use structured references at every overview level plus explicit [[n]] links.

    Numbered links also permit recovery from the provider markdown retained in
    old checkpoints. No source is inferred from a brand mention or another motor.
    Goto references keep their url as evidence but get the recovered domain;
    goto [[n]] footnotes are skipped: they duplicate a structured reference
    (Oct-2026 archives: 99.7% of footnotes equal a reference of the element)
    but Google re-encrypts each instance, so URL dedup no longer catches them.
    ``period`` is the measured month (YYYY-MM or YYYY-MM-DD). The Google-wrapper
    exclusion applies only when that month is >= 2026-12; if period is missing
    or unparseable the exclusion is not applied.
    """
    citations = []
    seen = {}
    nodes = []
    title_hosts = organic_title_index(organic_items)
    apply_wrapper = google_wrapper_rule_applies(period)

    def add(url, title='', source=''):
        if not isinstance(url,str) or any(c.isspace() for c in url):
            return
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in ('https','http') or not parsed.hostname or parsed.username or parsed.password:
                return
            domain = parsed.hostname.lower()
        except ValueError:
            return
        if domain.startswith('www.'):
            domain = domain[4:]
        title = title if isinstance(title,str) else ''
        if url in seen:
            if not seen[url]['title'] and title:
                seen[url]['title'] = title
            return
        item = {'title':title,'url':url,'domain':domain}
        if is_google_goto(url):
            # Variante B (ruta c, 19/11/2026): solo cuenta el host que informa el
            # proveedor en `source`; cualquier otra recuperación queda como
            # sensibilidad (domain_c) y el domain contado es goto-unresolved.
            # Desde dic-2026: un source que es envoltura/infra de Google tampoco cuenta.
            host, method = resolve_goto_domain(source, title, title_hosts)
            if method == 'reference_source_domain' and not (
                    apply_wrapper and is_google_provider_host(host)):
                item['domain'], item['domain_method'] = host, method
            elif method == 'reference_source_domain':
                item['domain'], item['domain_method'] = UNRESOLVED_GOTO, 'unresolved'
                item['domain_c'], item['domain_c_method'] = host, PROVIDER_SOURCE_GOOGLE
            else:
                item['domain'], item['domain_method'] = UNRESOLVED_GOTO, 'unresolved'
                if host != UNRESOLVED_GOTO:
                    item['domain_c'], item['domain_c_method'] = host, method
            if isinstance(source, str) and source:
                item['source'] = source
        elif apply_wrapper and is_google_provider_host(domain):
            # URL directa al dominio raíz o a infraestructura de Google: no cuenta
            # (misma función; rige desde dic-2026). Pista en domain_c.
            item['domain'] = EXCLUDED_GOOGLE
            item['domain_method'] = DIRECT_URL_GOOGLE
            item['domain_c'] = domain
            item['domain_c_method'] = DIRECT_URL_GOOGLE
        seen[url] = item
        citations.append(item)

    def walk(node):
        if not isinstance(node,dict):
            return
        nodes.append(node)
        references = node.get('references')
        if isinstance(references,list):
            for ref in references:
                if isinstance(ref,dict):
                    url = ref.get('url') or ref.get('source')
                    add(url, ref.get('title'), ref.get('source') if ref.get('url') else '')
        children = node.get('items')
        if isinstance(children,list):
            for child in children:
                walk(child)

    walk(overview)
    for node in nodes:
        markdown = node.get('markdown')
        if not isinstance(markdown,str):
            continue
        for match in _NUMBERED_CITATION.finditer(markdown):
            start = match.end()
            depth = 1
            end = start
            while end < len(markdown) and depth:
                char = markdown[end]
                if char in '\r\n':
                    break
                if char == '(':
                    depth += 1
                elif char == ')':
                    depth -= 1
                if depth:
                    end += 1
            if depth == 0 and not is_google_goto(markdown[start:end]):
                add(markdown[start:end])
    return citations


ALEGRA_UNSPECIFIED = 'ecosistema-alegra-sin-host'
_ALEGRA_SOURCE_NAMES = {'alegra', 'alegra colombia', 'alegra república dominicana',
                        'alegra republica dominicana', 'alegra costa rica', 'alegra méxico'}


def _dominant(counts, share=0.8):
    total = sum((counts or {}).values())
    if not total:
        return None
    host, n = max(counts.items(), key=lambda kv: kv[1])
    return host if n / total >= share else None


def resolve_goto_domains(citations, title_index, source_index=None):
    """Corpus pass for goto links the per-response pass could not resolve.

    title_index / source_index: normalized title or reference ``source`` name ->
    {host: count}, built only from REAL urls / organic breadcrumbs in archived
    responses already paid for. Only unambiguous keys (>=80% one host) are used.
    A goto whose source name is just "Alegra" is marked as ecosystem without a
    specific host. Mutates and returns.

    Variante B (ruta c, 19/11/2026): este pase es SOLO de sensibilidad. Escribe
    domain_c / domain_c_method y nunca cambia `domain` (sigue goto-unresolved,
    que update_db excluye del numerador y del denominador)."""
    for c in citations:
        if not (is_google_goto(c.get('url')) and c.get('domain') == UNRESOLVED_GOTO
                and not c.get('domain_c')):
            continue
        host = _dominant(title_index.get(_norm_title(c.get('title'))))
        if host:
            c['domain_c'], c['domain_c_method'] = host, 'corpus_title_index'
            continue
        src = _norm_title(c.get('source'))
        host = _dominant((source_index or {}).get(src))
        if host:
            c['domain_c'], c['domain_c_method'] = host, 'corpus_source_index'
        elif src in _ALEGRA_SOURCE_NAMES:
            c['domain_c'], c['domain_c_method'] = ALEGRA_UNSPECIFIED, 'alegra_source_name'
    return citations
