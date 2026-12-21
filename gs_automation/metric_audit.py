"""Independent KPI arithmetic, not a second brand extractor.

Inputs are terminal observation rows plus the canonical brand-presence counts.
This deliberately does not call process_group or any dashboard expression to
calculate rates. Brand aliases, extraction and leader methodology stay unchanged.
Mention Rate averages group rates; Consistency counts groups meeting 2/3.
The existing denominator is successful nonempty answers, not planned replicas;
no_aio remains a legitimate observation but is not a successful answer.
"""
from collections import defaultdict
from decimal import Decimal,InvalidOperation
from fractions import Fraction


def _key(row):
    return tuple(row.get(k) for k in ('batch_id','country_id','prompt_id','model_source'))

def _flag(value):
    return str(value).strip().lower() in ('true','1','t','yes')

def _number(value):
    if isinstance(value,bool): raise ValueError('boolean is not a numeric metric')
    try: number=Decimal(str(value))
    except (ValueError,TypeError,InvalidOperation) as exc:
        raise ValueError('missing or invalid numeric metric') from exc
    if not number.is_finite(): raise ValueError('non-finite numeric metric')
    return number

def _summary(records):
    n=len(records)
    consistent=sum(r['successful_replicas']>0 and
                   3*r['mention_replicas']>=2*r['successful_replicas'] for r in records)
    rate=sum((r['fraction'] for r in records),Fraction(0)) / n if n else Fraction(0)
    # The deployed contract stores each group's rate at 4 decimals BEFORE the
    # dashboard averages it. Preserve that presentation contract independently.
    stored_rate=sum((Fraction(Decimal(str(round(float(r['fraction']),4)))) for r in records),
                    Fraction(0)) / n if n else Fraction(0)
    return {'groups':n,'successful_replicas':sum(r['successful_replicas'] for r in records),
            'valid_observations':sum(r['valid_observations'] for r in records),
            'mention_replicas':sum(r['mention_replicas'] for r in records),
            'consistent_groups':consistent,'mention_rate_percent':float(stored_rate*100),
            'unrounded_mention_rate_percent':float(rate*100),
            'consistency_percent':float(Fraction(100*consistent,n)) if n else 0.0}

def audit_metrics(rows,groups):
    """Compare transformed per-group metrics against independent integer math."""
    rows=list(rows); groups=list(groups)
    by_key=defaultdict(list)
    for row in rows: by_key[_key(row)].append(row)
    errors=[]; records=[]; seen=set()
    for group in groups:
        metric=group.get('metrica') or {}
        key=_key(metric); where=f'{key[1]}/{key[2]}/{key[3]}'
        if key in seen:
            errors.append(f'{where}: duplicate metric group'); continue
        seen.add(key)
        if key not in by_key:
            errors.append(f'{where}: metric group without observations'); continue
        observations=by_key[key]
        successes=sum(r.get('status')=='success' for r in observations)
        try:
            if len({r.get('replicate_id') for r in observations})!=len(observations):
                raise ValueError('duplicate observation replica identity')
            brands=[b for b in group.get('marcas',[]) if _flag(b.get('is_alegra'))]
            if len(brands)>1: raise ValueError('duplicate canonical Alegra presence row')
            mentions=_number(brands[0]['brand_mentions_total']) if brands else Decimal(0)
            if mentions!=mentions.to_integral_value() or not 0<=mentions<=successes:
                raise ValueError('brand presence must be an integer bounded by successful replicas')
            mentions=int(mentions)
            fraction=Fraction(mentions,successes) if successes else Fraction(0)
            expected={'num_success':successes,'num_replicates':len(observations),
                      'mention_rate':round(float(fraction),4),
                      'consistency_score':round(float(fraction*100),2)}
            for name,value in expected.items():
                if _number(metric.get(name))!=Decimal(str(value)):
                    errors.append(f'{where}: independent {name} expected {value}, got {metric.get(name)}')
            if brands and 'brand_presence_pct' in brands[0]:
                if _number(brands[0]['brand_presence_pct'])!=Decimal(str(expected['consistency_score'])):
                    errors.append(f'{where}: independent brand_presence_pct mismatch')
            records.append({'key':key,'engine':key[3],'successful_replicas':successes,
                            'mention_replicas':mentions,'valid_observations':len(observations),
                            'fraction':fraction})
        except (ValueError,TypeError,KeyError) as exc:
            errors.append(f'{where}: independent metrics invalid: {exc}')
    for key in by_key.keys()-seen:
        errors.append(f'{key[1]}/{key[2]}/{key[3]}: observations missing a metric group')
    engines=sorted({r['engine'] for r in records})
    def scoped(selected):
        out={'all':_summary(selected),
             'by_engine':{engine:_summary([r for r in selected if r['engine']==engine])
                          for engine in engines if any(r['engine']==engine for r in selected)}}
        out['group_expectations']=[{'prompt_id':r['key'][2],'model_source':r['engine'],
            'successful_replicas':r['successful_replicas'],'mention_replicas':r['mention_replicas'],
            'consistent':r['successful_replicas']>0 and 3*r['mention_replicas']>=2*r['successful_replicas']}
            for r in selected]
        return out
    summary=scoped(records)
    summary['by_country']={country:scoped([r for r in records if r['key'][1]==country])
                           for country in sorted({r['key'][1] for r in records})}
    return {'ok':not errors,'errors':errors,'status':'checked','summary':summary,
            'definition':'mean group Mention Rate; fraction of groups with 3*mentions >= 2*successful answers',
            'canonical_presence_source':'marcas.brand_mentions_total (no extractor or alias migration)'}


def compare_display(summary,mention_rate,consistency):
    """Compare the two whole-percent dashboard cards with the independent oracle."""
    expected={'mention_rate':f"{summary['mention_rate_percent']:.0f}%",
              'consistency':f"{summary['consistency_percent']:.0f}%"}
    actual={'mention_rate':mention_rate,'consistency':consistency}
    return {'ok':expected==actual,'expected':expected,'actual':actual}
