"""Publication coverage per exact planned prompt/country/engine, not averages."""
from collections import defaultdict
from .checkpoint import TERMINAL_OK
from .planner import unit_key


def replica_coverage(units, state, minimum=None):
    if minimum is not None and (type(minimum) is not int or minimum < 1):
        raise ValueError('Minimum valid replicas must be a positive integer')
    groups = defaultdict(list)
    seen = set()
    for unit in units:
        key = unit_key(unit)
        if key in seen:
            raise ValueError('Duplicate planned replica; coverage rejected')
        seen.add(key)
        groups[(unit['country_iso'],unit['prompt_id'],unit['model_source'])].append(key)
    missing = []
    details = []
    for (country,prompt,engine),keys in groups.items():
        absent = [k for k in keys if (state.get(k) or {}).get('status') not in TERMINAL_OK]
        missing.extend(absent)
        required = len(keys) if minimum is None else minimum
        details.append({'country':country,'prompt_id':prompt,'engine':engine,
                        'expected':len(keys),'valid':len(keys)-len(absent),'required':required})
    return {'policy':'all_planned_replicas' if minimum is None else 'minimum_per_prompt_engine',
            'minimum_valid_replicates':minimum,
            'accepted':bool(details) and all(g['valid'] >= g['required'] for g in details),
            'expected_units':len(seen),'valid_units':len(seen)-len(missing),
            'missing_unit_keys':missing,'groups':details}
