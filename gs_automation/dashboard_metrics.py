"""Read-only Dash callbacks vs independent KPI definitions; no local app import."""
from datetime import datetime,timezone
from .metric_audit import compare_display
from .notify import DASHBOARD_URL

FILTERS={'f-pais','f-funnel','f-cat','f-motor','f-period','f-run'}

def _texts(node):
    if isinstance(node,str): return [node]
    if isinstance(node,list): return [text for item in node for text in _texts(item)]
    if isinstance(node,dict): return _texts(node.get('props',{}).get('children',[]))
    return []

def _callback(session,dep,values,changed='f-run.value'):
    identifiers={item['id'] for item in dep.get('inputs',[])+dep.get('state',[])}
    if not identifiers<=FILTERS|{'prompt-table','prompt-table-keys'}:
        raise ValueError('Unexpected callback inputs; read-only contract changed')
    parts=dep['output'][2:-2].split('...')
    outputs=[dict(zip(('id','property'),part.rsplit('.',1))) for part in parts]
    payload={'output':dep['output'],'outputs':outputs,
             'inputs':[dict(item,value=values.get(item['id'])) for item in dep.get('inputs',[])],
             'state':[dict(item,value=values.get(item['id'])) for item in dep.get('state',[])],
             'changedPropIds':[changed]}
    response=session.post(DASHBOARD_URL+'_dash-update-component',json=payload,timeout=(10,45))
    response.raise_for_status()
    return response.json()['response']

def verify_live_dashboard(period,country,batch_id,summary,*,session=None):
    """Never raises: DB publication is independent of UI reachability/cache freshness."""
    import requests
    owned=session is None
    session=session or requests.Session()
    report={'checked_at':datetime.now(timezone.utc).isoformat(),'period':period,
            'country':country,'batch_id':batch_id,'verified':False,'status':'stale_or_unavailable',
            'method':'public read-only callbacks vs independent integer-count oracle','cases':[]}
    try:
        response=session.get(DASHBOARD_URL+'_dash-dependencies',timeout=(10,45))
        response.raise_for_status(); deps=response.json()
        main=next(d for d in deps if 'header-sub.children' in d['output'])
        runs=next(d for d in deps if 'f-run.options' in d['output'])
        values={'f-pais':country,'f-funnel':'','f-cat':'','f-motor':'','f-period':period,'f-run':batch_id}
        available=_callback(session,runs,values)['f-run']['options']
        report['run_available']=any(option.get('value')==batch_id for option in available)
        for engine in ['',*summary['by_engine']]:
            expected=summary['all'] if not engine else summary['by_engine'][engine]
            actual=_callback(session,main,dict(values,**{'f-motor':engine}))
            cards={}
            for card in actual.get('kpi-row',{}).get('children',[]):
                flat=_texts(card)
                if len(flat)>=2: cards[flat[0]]=flat[1]
            check=compare_display(expected,cards.get('Mention Rate'),cards.get('Consistency'))
            count=len(actual.get('prompt-table',{}).get('data',[]))
            check.update(engine=engine or 'all',groups_actual=count,groups_expected=expected['groups'])
            check['ok']=check['ok'] and count==expected['groups']
            report['cases'].append(check)
            if not engine:
                qualifying=next((g for g in summary.get('group_expectations',[])
                    if g['successful_replicas']==3 and g['mention_replicas']==2),None)
                if qualifying:
                    drill=next(d for d in deps if 'drill-panel-content.children' in d['output'])
                    keys=actual['prompt-table-keys']['data']
                    index=next(i for i,k in enumerate(keys) if k['prompt_id']==qualifying['prompt_id']
                        and k['model_source']==qualifying['model_source'])
                    detail_values=dict(values,**{'prompt-table':{'row':index,'column':0,'column_id':'prompt_id'},
                                                'prompt-table-keys':keys})
                    detail=_callback(session,drill,detail_values,'prompt-table.active_cell')
                    flat=_texts(detail['drill-panel-content']['children'])
                    label=flat[flat.index('Consistency Score')+1]
                    report['two_thirds_detail']={'prompt_id':qualifying['prompt_id'],
                        'engine':qualifying['model_source'],'actual':label,'verified':label=='Consistente'}
        report['verified']=report['run_available'] and all(c['ok'] for c in report['cases'])
        if 'two_thirds_detail' in report:
            report['verified']=report['verified'] and report['two_thirds_detail']['verified']
        if report['verified']: report['status']='verified'
    except Exception as exc:
        report['error_type']=type(exc).__name__  # no server body, credentials or arbitrary error text
    finally:
        if owned: session.close()
    return report
