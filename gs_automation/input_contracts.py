"""Pure input validation before reservations; never rewrites/truncates prompts."""
from collections import Counter
from .preflight import PreflightError

KEYWORD_LIMITS={'google_aio':700,'chatgpt_search':2000}
LOCATION_BY_COUNTRY={'CO':'2170','MX':'2484','DO':'2214','CR':'2188'}
SOURCES={
 'google_aio':'https://docs.dataforseo.com/v3/serp/google/organic/live/advanced/',
 'chatgpt_search':'https://docs.dataforseo.com/v3/ai_optimization/chat_gpt/llm_scraper/live/advanced/'}

class InputContractError(PreflightError,ValueError):
    pass

def validate_keyword(engine,unit):
    text=unit.get('prompt_text')
    if engine not in KEYWORD_LIMITS:
        raise InputContractError('Unknown engine in input contract')
    limit=KEYWORD_LIMITS[engine]
    identity=f"{unit.get('prompt_id','?')}/{engine}"
    if not isinstance(text,str) or not text.strip():
        raise InputContractError(identity+': keyword must be a nonempty string')
    if '\x00' in text:
        raise InputContractError(identity+': NUL is not a valid keyword character')
    if len(text)>limit:
        raise InputContractError(f'{identity}: keyword length {len(text)} exceeds {limit} characters')

def validate_units(units):
    from .api import build_payload
    units=list(units)
    errors=[]
    counts=Counter()
    maxima={}
    for unit in units:
        engine=unit.get('model_source')
        text=unit.get('prompt_text')
        length=len(text) if isinstance(text,str) else None
        counts[engine]+=1
        if length is not None: maxima[engine]=max(maxima.get(engine,0),length)
        try:
            validate_keyword(engine,unit)
            build_payload(engine,unit)  # real serializer's location and endpoint shape
            country=unit.get('country_iso')
            if country and str(unit.get('location_code','')).strip()!=LOCATION_BY_COUNTRY.get(country):
                raise InputContractError('Country and location_code differ')
            if engine=='google_aio' and (unit.get('device') or 'desktop')!='desktop':
                raise InputContractError('This collector sends os=windows and supports desktop only')
        except (ValueError,PreflightError) as exc:
            errors.append({'prompt_id':unit.get('prompt_id'),'country':unit.get('country_iso'),
                'engine':engine,'replicate_id':unit.get('replicate_id'),'characters':length,
                'limit':KEYWORD_LIMITS.get(engine),'reason':str(exc)})
    return {'ok':not errors,'checked_units':len(units),'invalid_units':len(errors),
            'units_by_engine':dict(counts),'max_characters_by_engine':maxima,
            'keyword_limits':dict(KEYWORD_LIMITS),'errors':errors}

def require_valid_units(units):
    report=validate_units(units)
    if not report['ok']:
        reasons=list(dict.fromkeys(e['reason'] for e in report['errors']))
        raise InputContractError('Input preflight blocked before paid calls: '+'; '.join(reasons[:8]))
    return report
