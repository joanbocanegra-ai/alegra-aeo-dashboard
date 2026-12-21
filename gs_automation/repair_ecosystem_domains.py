"""Reparación de histórico: dominios que pasan a ser ecosistema Alegra (Joan, t377u/t381u, 22/11/2026).

Uso: python -m gs_automation.repair_ecosystem_domains --domains alegra.co alegra.com.pe [--apply]

Recalcula, para TODOS los batches con citas a los dominios indicados:
  * dominios.is_ecosystem / dominios.ecosystem_brand  (solo filas cuyo domain está en --domains)
  * metricas.eco_cites / ext_cites / eco_share_pct      (grupos batch × prompt × motor afectados)
  * metricas.citation_rate                             (por defecto; --skip-citation-rate lo omite)

Diseño (mismo patrón que repair_goto_sources.py / repair_brand_metrics.py):
  * Por defecto es ENSAYO: solo GET (order=id), cero escrituras, cero RPC.
  * `--apply` es explícito; antes de escribir guarda un respaldo JSON de las filas a tocar
    (<state>/backup_ecosystem_domains_<ts>/) y escribe SOLO columnas de la lista blanca.
  * Una sola llamada a refresh_analytics() al final (camino común; nunca lanza).
  * Variante B y regla de la envoltura de Google: los conteos se reconstruyen con
    update_db.counted_domain() sobre respuestas.raw_citations_json, igual que process_group.
  * Guardas: el estado ANTES debe reproducirse exacto (conteos de dominios, eco/ext/total,
    eco_share_pct y citation_rate) en cada grupo afectado; si no, se rechaza (RepairError).
  * No toca marcas, respuestas, top_brand ni ninguna otra columna.
"""
from __future__ import annotations
import argparse, csv, json, os, sys, time
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BRAND = 'Alegra'
SUPABASE_URL = 'https://wuzsggiclxumrwuxmflw.supabase.co'
ALLOWED = {
    'dominios': {'is_ecosystem', 'ecosystem_brand'},
    'metricas': {'eco_cites', 'ext_cites', 'eco_share_pct', 'citation_rate'},
}
DOM_COLS = ['id', 'batch_id', 'batch_date', 'prompt_id', 'country_id', 'model_source', 'domain',
            'cite_count', 'is_ecosystem', 'ecosystem_brand']
MET_COLS = ['id', 'batch_id', 'batch_date', 'batch_month', 'prompt_id', 'country_id', 'model_source',
            'num_replicates', 'num_success', 'citation_rate', 'eco_cites', 'ext_cites', 'total_cites',
            'eco_share_pct']


class RepairError(RuntimeError):
    pass


def require(cond, msg):
    if not cond:
        raise RepairError(msg)


def unit_key(r):
    return (r['batch_id'], r['prompt_id'], r['model_source'])


def old_is_eco(domain: str, udb, domains) -> bool:
    """Definición ANTERIOR: la de hoy sin los dominios a reparar (reproduce el estado publicado)."""
    return udb.is_ecosystem(domain)[0] and domain not in domains


def recompute_unit(replicas, num_success, udb, domains):
    """Reconstruye, con el código de producción, conteos y citation_rate de un grupo.

    `replicas`: filas de respuestas (raw_citations_json). Devuelve dict con
    counts (dominio→n), old/new (eco, ext, total, share, citation_rate).
    """
    counts = defaultdict(int)
    rep_old = rep_new = 0
    for r in replicas:
        has_o = has_n = False
        for cit in udb.parse_citations(r.get('raw_citations_json', '')):
            dom = udb.counted_domain(cit)          # variante B + envoltura de Google
            if not dom:
                continue
            counts[dom] += 1
            has_o = has_o or old_is_eco(dom, udb, domains)
            has_n = has_n or udb.is_ecosystem(dom)[0]
        rep_old += has_o
        rep_new += has_n
    total = sum(counts.values())
    out = {'counts': dict(counts), 'total': total}
    for tag, flag, reps in (('old', lambda d: old_is_eco(d, udb, domains), rep_old),
                            ('new', lambda d: udb.is_ecosystem(d)[0], rep_new)):
        eco = sum(n for d, n in counts.items() if flag(d))
        out[tag] = {'eco': eco, 'ext': total - eco,
                    'share': round(eco / total * 100, 2) if total else 0.0,
                    'citation_rate': round(reps / num_success, 4) if num_success else 0.0}
    return out


def _dec(x):
    return None if x is None else Decimal(str(x))


# ── lectura (solo GET, order=id) ─────────────────────────────────────────────
def fetch(db, table, cols, extra=None):
    out, off, page = [], 0, 1000
    while True:
        params = {'select': ','.join(cols), 'order': 'id.asc', 'limit': page, 'offset': off}
        params.update(extra or {})
        rows = db.rest.request('GET', table, params=params).json()
        out += rows
        if len(rows) < page:
            return out
        off += page


def build_plan(db, udb, domains, with_citation_rate=True):
    domains = tuple(sorted({d.lower().strip() for d in domains}))
    require(domains, 'falta --domains')
    dom = fetch(db, 'dominios', DOM_COLS)
    met = fetch(db, 'metricas', MET_COLS)
    require(len({r['id'] for r in dom}) == len(dom), 'dominios con ids duplicados (paginación inestable); rechazado')
    require(len({r['id'] for r in met}) == len(met), 'metricas con ids duplicados; rechazado')
    for d in domains:
        require(udb.is_ecosystem(d) == (True, BRAND),
                f'update_db.ECOSYSTEM_DOMAINS no clasifica {d} como ecosistema {BRAND} (aplica primero el parche de código)')
        require(not udb.is_ecosystem(d)[0] or d in udb.ECOSYSTEM_DOMAINS,
                f'{d} es ecosistema por regla de subdominio, no es un dominio a reparar')
    target = [r for r in dom if r['domain'] in domains]
    # Subdominios de los dominios indicados NO se tocan (hoy no existen); si aparecen se reportan.
    stray = sorted({r['domain'] for r in dom if any(r['domain'].endswith('.' + d) for d in domains)})
    # 1) Filas de dominios a cambiar: solo filas de --domains aún sin marcar.
    dom_changes = []
    for r in target:
        if r['is_ecosystem'] is not True or r.get('ecosystem_brand') != BRAND:
            dom_changes.append({'row': r, 'new': {'is_ecosystem': True, 'ecosystem_brand': BRAND}})
    require(all(c['row']['domain'] in domains for c in dom_changes), 'cambio fuera de --domains; rechazado')
    # 2) Grupos afectados.
    units = sorted({unit_key(r) for r in target})
    batches = sorted({u[0] for u in units})
    dom_by_unit = defaultdict(list)
    for r in dom:
        dom_by_unit[unit_key(r)].append(r)
    met_by_unit = {unit_key(r): r for r in met}
    resp_by_unit = defaultdict(list)
    for b in batches:
        for r in fetch(db, 'respuestas', ['id', 'batch_id', 'prompt_id', 'model_source', 'replicate_id',
                                          'raw_citations_json'], {'batch_id': f'eq.{b}'}):
            resp_by_unit[unit_key(r)].append(r)
    met_changes, guards = [], []
    for u in units:
        m = met_by_unit.get(u)
        if m is None:
            guards.append({'unit': u, 'error': 'sin fila en metricas'})
            continue
        rec = recompute_unit(resp_by_unit[u], m['num_success'], udb, domains)
        drows = dom_by_unit[u]
        errs = []
        if rec['counts'] != {d['domain']: d['cite_count'] for d in drows}:
            errs.append('conteos de dominios no reproducen dominios.cite_count')

        def matches(tag):
            return ((rec[tag]['eco'], rec[tag]['ext'], rec['total']) == (m['eco_cites'], m['ext_cites'], m['total_cites'])
                    and _dec(rec[tag]['share']) == _dec(m['eco_share_pct'])
                    and (not with_citation_rate or _dec(rec[tag]['citation_rate']) == _dec(m['citation_rate'])))
        # El estado guardado debe ser el ANTERIOR (a reparar) o el NUEVO (ya reparado: idempotente).
        if not (matches('old') or matches('new')):
            errs.append('metricas no reproduce ni el estado anterior ni el nuevo (eco/ext/total/share/citation_rate)')
        if errs:
            guards.append({'unit': u, 'error': '; '.join(errs)})
            continue
        new = {'eco_cites': rec['new']['eco'], 'ext_cites': rec['new']['ext'],
               'eco_share_pct': rec['new']['share']}
        if with_citation_rate:
            new['citation_rate'] = rec['new']['citation_rate']
        require(set(new) <= ALLOWED['metricas'], 'columna fuera de la lista blanca')
        require(rec['new']['eco'] + rec['new']['ext'] == m['total_cites'], 'eco+ext != total_cites tras recalcular')
        before = {k: m[k] for k in new}
        if any(_dec(before[k]) != _dec(new[k]) for k in new):
            met_changes.append({'row': m, 'before': before, 'new': new})
    # 3) Estado después (para tablas): aplicar los cambios en memoria.
    return {'domains': domains, 'dominios': dom, 'metricas': met, 'dom_changes': dom_changes, 'met_changes': met_changes,
            'guards': guards, 'units': units, 'batches': batches, 'stray_subdomains': stray}


def tables(plan):
    """Eco Share antes/después por país × mes × motor y agregado país-mes (tarjeta)."""
    after = {c['row']['id']: c['new'] for c in plan['met_changes']}
    agg = defaultdict(lambda: [0, 0, 0, 0, 0.0, 0.0, 0])
    for m in plan['metricas']:
        mon = str(m['batch_month'])[:7]
        a = after.get(m['id'], {})
        e0, e1 = m['eco_cites'], a.get('eco_cites', m['eco_cites'])
        cr0, cr1 = float(m['citation_rate']), float(a.get('citation_rate', m['citation_rate']))
        for eng in (m['model_source'], 'ambos'):
            g = agg[(m['country_id'], mon, eng)]
            g[0] += e0; g[1] += e1; g[2] += m['total_cites']; g[4] += cr0; g[5] += cr1; g[6] += 1
    rows = []
    for (c, mon, eng), g in sorted(agg.items()):
        t = g[2]
        rows.append({'country': c, 'month': mon, 'engine': eng, 'groups': g[6], 'total_cites': t,
                     'eco_before': g[0], 'eco_after': g[1],
                     'eco_share_before': round(g[0] / t * 100, 2) if t else 0.0,
                     'eco_share_after': round(g[1] / t * 100, 2) if t else 0.0,
                     'eco_share_after_exact': round(g[1] / t * 100, 4) if t else 0.0,
                     'citation_rate_mean_before': round(g[4] / g[6] * 100, 2),
                     'citation_rate_mean_after': round(g[5] / g[6] * 100, 2)})
    return rows


def write_csv(path, rows):
    if not rows:
        return
    with open(path, 'w', newline='', encoding='utf-8') as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def export(plan, out_dir):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    write_csv(out / 'dry_run_dominios_ids.csv', [
        {'id': c['row']['id'], 'batch_id': c['row']['batch_id'], 'country_id': c['row']['country_id'],
         'month': c['row']['batch_date'][:7], 'prompt_id': c['row']['prompt_id'],
         'model_source': c['row']['model_source'], 'domain': c['row']['domain'],
         'cite_count': c['row']['cite_count'], 'is_ecosystem_before': c['row']['is_ecosystem'],
         'is_ecosystem_after': True, 'ecosystem_brand_after': BRAND} for c in plan['dom_changes']])
    write_csv(out / 'dry_run_metricas_ids.csv', [
        {'id': c['row']['id'], 'batch_id': c['row']['batch_id'], 'country_id': c['row']['country_id'],
         'month': str(c['row']['batch_month'])[:7], 'prompt_id': c['row']['prompt_id'],
         'model_source': c['row']['model_source'], 'num_success': c['row']['num_success'],
         'total_cites': c['row']['total_cites'],
         **{f'{k}_before': c['before'][k] for k in c['new']}, **{f'{k}_after': c['new'][k] for k in c['new']}}
        for c in plan['met_changes']])
    t = tables(plan)
    write_csv(out / 'dry_run_eco_share_pais_mes_motor.csv', t)
    return t


# ── escritura (solo con --apply) ─────────────────────────────────────────────
def _patch(db, table, ids, body):
    require(not db.dry_run, 'intento de escritura en dry-run; rechazado')
    require(set(body) <= ALLOWED[table], f'{table}: columnas fuera de la lista blanca')
    db.rest.request('PATCH', table, params={'id': 'in.(' + ','.join(str(int(i)) for i in ids) + ')'},
                    body=body, headers={'Prefer': 'return=minimal'})


def apply_plan(db, plan, state_dir, udb):
    stamp = time.strftime('%Y%m%dT%H%M%S')
    bdir = Path(state_dir) / f'backup_ecosystem_domains_{stamp}'
    bdir.mkdir(parents=True, exist_ok=False)
    (bdir / 'dominios_before.json').write_text(json.dumps([c['row'] for c in plan['dom_changes']],
                                                           ensure_ascii=False, indent=1), encoding='utf-8')
    (bdir / 'metricas_before.json').write_text(json.dumps([c['row'] for c in plan['met_changes']],
                                                           ensure_ascii=False, indent=1, default=str), encoding='utf-8')
    written = {'dominios': 0, 'metricas': 0}
    try:
        ids = [c['row']['id'] for c in plan['dom_changes']]
        for i in range(0, len(ids), 100):
            _patch(db, 'dominios', ids[i:i + 100], {'is_ecosystem': True, 'ecosystem_brand': BRAND})
            written['dominios'] += len(ids[i:i + 100])
        for c in plan['met_changes']:
            _patch(db, 'metricas', [c['row']['id']], c['new'])
            written['metricas'] += 1
    finally:
        # Haya o no error, si se escribió algo se refresca una sola vez (camino común).
        refresh = None
        if written['dominios'] or written['metricas']:
            from gs_automation.publish import refresh_analytics
            refresh = refresh_analytics(db, state_dir, ','.join(plan['batches']))
    # Verificación posterior (GET): lo escrito debe leerse igual.
    dom_ids = {c['row']['id'] for c in plan['dom_changes']}
    chk = fetch(db, 'dominios', DOM_COLS, {'domain': 'in.(' + ','.join(plan['domains']) + ')'})
    require(all(r['is_ecosystem'] is True and r['ecosystem_brand'] == BRAND for r in chk if r['id'] in dom_ids),
            'verificación posterior: dominios no coincide')
    mnow = {r['id']: r for r in fetch(db, 'metricas', MET_COLS)}
    for c in plan['met_changes']:
        got = mnow[c['row']['id']]
        require(all(_dec(got[k]) == _dec(v) for k, v in c['new'].items()), 'verificación posterior: metricas no coincide')
    return {'written': written, 'backup_dir': str(bdir), 'analytics_refresh': refresh}


def main(argv=None):
    ap = argparse.ArgumentParser(description='Marca dominios como ecosistema Alegra en dominios/metricas (ensayo por defecto)')
    ap.add_argument('--domains', nargs='+', required=True, help='dominios a pasar a ecosistema (p. ej. alegra.co alegra.com.pe)')
    ap.add_argument('--apply', action='store_true', help='escribe (por defecto: ensayo, solo GET)')
    ap.add_argument('--skip-citation-rate', action='store_true',
                    help='no recalcular metricas.citation_rate (solo eco/ext/eco_share)')
    ap.add_argument('--out', default=str(ROOT / 'state' / 'repair_ecosystem_domains'),
                    help='carpeta de CSV/JSON del ensayo')
    ap.add_argument('--state-dir', default=str(ROOT / 'state' / 'production'))
    a = ap.parse_args(argv)
    import update_db as udb
    from gs_automation.db_rest import RestDbClient
    db = RestDbClient(os.environ.get('SUPABASE_URL', SUPABASE_URL), os.environ['SUPABASE_SERVICE_KEY'],
                      project_dir=str(ROOT), dry_run=not a.apply)
    plan = build_plan(db, udb, a.domains, with_citation_rate=not a.skip_citation_rate)
    tbl = export(plan, a.out)
    per_domain = {}
    for c in plan['dom_changes']:
        r = c['row']
        g = per_domain.setdefault(r['domain'], {'rows': 0, 'cites': 0, 'countries': {}, 'batches': set()})
        g['rows'] += 1; g['cites'] += r['cite_count']
        g['countries'][r['country_id']] = g['countries'].get(r['country_id'], 0) + r['cite_count']
        g['batches'].add(r['batch_id'])
    for g in per_domain.values():
        g['batches'] = sorted(g['batches'])
    summary = {'mode': 'APPLY' if a.apply else 'DRY-RUN', 'domains': list(plan['domains']), 'per_domain': per_domain,
               'batches': plan['batches'],
               'units': len(plan['units']), 'dominios_rows_to_change': len(plan['dom_changes']),
               'metricas_rows_to_change': len(plan['met_changes']), 'guard_failures': plan['guards'],
               'stray_subdomains': plan['stray_subdomains'], 'out': a.out}
    (Path(a.out) / 'dry_run_summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1, default=str),
                                                      encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
    if plan['guards']:
        print('GUARDAS FALLIDAS: no se aplica nada.', file=sys.stderr)
        return 2
    if a.apply:
        res = apply_plan(db, plan, a.state_dir, udb)
        print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == '__main__':
    sys.exit(main())
