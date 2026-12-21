import pytest

from gs_automation.catalog import Manifest
from gs_automation.coverage import replica_coverage
from gs_automation.planner import unit_key
from gs_automation.publish import rows_for_country
from gs_automation import mx_publish_exclusion as M


def _units():
    out = []
    for c, prompts in (('MX', ('MX-021', 'MX-022')), ('CO', ('CO-021',))):
        for p in prompts:
            for eng in ('chatgpt_search', 'google_aio'):
                for rep in (1, 2, 3):
                    out.append({'period': '2026-11', 'prompt_id': p, 'country_iso': c, 'model_source': eng, 'replicate_id': rep,
                                'location_code': '', 'prompt_text': p, 'product_category': '',
                                'funnel_stage': 'BOFU', 'source_producto_raw': ''})
    return out


def _manifest(period='2026-11'):
    return Manifest(period=period, catalog_hash='h', countries=('MX', 'CO'),
                    engines=('chatgpt_search', 'google_aio'), units=_units())


class _CP:
    def __init__(self, state):
        self.state = state

    def load(self, period):
        return self.state


def _state(manifest):
    st = {}
    for u in manifest.units:
        k = unit_key(u)
        bad = u['prompt_id'] == 'MX-021' and u['model_source'] == 'google_aio' and u['replicate_id'] != 1
        if not bad:
            st[k] = {'status': 'success', 'payload': {'text': 't', 'citations': []}}
    return st


def test_excludes_only_the_approved_pair_and_gate_passes_without_force():
    m = _manifest(); st = _state(m)
    mx = lambda man: [u for u in man.units if u['country_iso'] == 'MX']
    assert not replica_coverage(mx(m), st, 2)['accepted']
    f, removed = M.exclude_pairs(m, '2026-11', 'MX')
    assert len(removed) == 3 and all('|MX-021|MX|google_aio|' in k for k in removed)
    assert len(f.units) == len(m.units) - 3
    assert [u for u in f.units if u['country_iso'] == 'CO'] == [u for u in m.units if u['country_iso'] == 'CO']
    assert replica_coverage(mx(f), st, 2)['accepted']
    rows, missing = rows_for_country(f, _CP(st), '2026-11', 'MX', M.BATCH_ID)
    assert missing == []
    assert not any(r['prompt_id'] == 'MX-021' and r['model_source'] == 'google_aio' for r in rows)
    assert sum(r['prompt_id'] == 'MX-021' and r['model_source'] == 'chatgpt_search' for r in rows) == 3
    assert len(m.units) == 18  # el manifest original no se muta


@pytest.mark.parametrize('period,country', [('2026-10', 'MX'), ('2026-11', 'CO'), ('2026-12', 'MX')])
def test_rejects_other_period_or_country(period, country):
    with pytest.raises(M.ExclusionScopeError):
        M.exclude_pairs(_manifest(period), period, country)


def test_rejects_other_pairs():
    with pytest.raises(M.ExclusionScopeError):
        M.exclude_pairs(_manifest(), '2026-11', 'MX', pairs=(('MX-022', 'google_aio'),))
    with pytest.raises(M.ExclusionScopeError):
        M.exclude_pairs(_manifest(), '2026-11', 'MX', pairs=(('MX-021', 'google_aio'), ('MX-022', 'google_aio')))


def test_rejects_when_pair_not_fully_planned():
    m = _manifest(); m.units = [u for u in m.units if not (u['prompt_id'] == 'MX-021' and u['model_source'] == 'google_aio' and u['replicate_id'] == 3)]
    with pytest.raises(M.ExclusionScopeError):
        M.exclude_pairs(m, '2026-11', 'MX')
