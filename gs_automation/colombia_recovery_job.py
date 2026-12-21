"""Authorized one-off CO-081 revision + CO-042 targeted recovery."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
from .sequential import SequentialOrchestrator
from .error_protocol import ErrorProtocol
from .planner import unit_key
from .ledger import _atomic_write
from .publish import rows_for_country


class ColombiaRecoveryOrchestrator(SequentialOrchestrator):

    def _modelo_detection_enabled(self) -> bool:
        # Job de recuperación: solo las unidades ya autorizadas; sin centinela extra.
        return False

    def _authorization(self):
        if (self.config.period!='2026-10' or self.config.budget.monthly_spend_cap_usd!=12
                or tuple(self.config.order)!=('MX','CO','DO','CR')
                or self.config.minimum_valid_replicates_by_country.get('CO')!=2
                or self.config.error_protocol_by_country.get('CO')!=
                   {'consecutive_limit':20,'window_failure_limit':None}):
            raise RuntimeError('Recovery scope differs from approved CO constraints')
        manifest=self._build_manifest()
        doc=getattr(manifest,'prompt_correction',None)
        if not doc:
            raise RuntimeError('Explicit approved prompt correction required')
        from update_db import BRAND_EXTRACTOR_VERSION
        if BRAND_EXTRACTOR_VERSION!='brand_extractor_v1.2':
            raise RuntimeError('Recovery requires the approved extractor v1.2')
        selected=[u for u in manifest.units if u['country_iso']=='CO' and
                  (u['prompt_id']=='CO-081' or
                   (u['prompt_id']=='CO-042' and u['model_source']=='google_aio' and u['replicate_id']==1))]
        keys={unit_key(u) for u in selected}
        if (len(keys)!=7 or set(doc.get('retry_unit_keys',[]))!=keys
                or doc.get('max_additional_attempts_per_unit')!=3):
            raise RuntimeError('Only six revised CO-081 units and one CO-042 unit authorized')
        return manifest,doc,keys

    def _run_locked(self,**kwargs):
        if kwargs.get('stop_after_country')!='CO' or kwargs.get('resume_error_pause') is not None:
            raise RuntimeError('Recovery cannot run other countries or bypass an error pause')
        manifest,doc,self.recovery_keys=self._authorization()
        period=self.config.period
        if not self.checkpoint.is_country_published(period,'MX'):
            raise RuntimeError('Mexico must already be published')
        if self.checkpoint.is_country_published(period,'CO'):
            return {'already_published':True,'halted':False,'calls':0}
        self._verify_catalog_hash(manifest)
        self.checkpoint.assert_manifest(period,manifest.catalog_hash)
        if self.ledger.cost_deviations(period) or self.ledger.evidence_failures(period):
            raise RuntimeError('Unresolved cost/evidence guard; no new requests')
        protocol=ErrorProtocol(self.config.checkpoint_dir,period,'CO',
                              **self.config.error_protocol_by_country['CO'])
        if protocol.pause:
            raise RuntimeError('New error pause requires its own authorization')
        prepared=self.prepare()
        co=prepared['countries']['CO']
        if not co['budget_ok'] or not co['balance_ok']:
            raise RuntimeError('Insufficient budget or balance for recovery')
        batch=self.allocator.get(period,'CO')
        if not batch or self.allocator.owner_of(batch)!=(period,'CO'):
            raise RuntimeError('Existing owned CO batch required')
        preview,_=rows_for_country(manifest,self.checkpoint,period,'CO',batch)
        if self.db is None or not self.db.readiness_precheck(preview).get('ready'):
            raise RuntimeError('Read-only database readiness failed')
        if self.config.budget.max_attempts!=3:
            raise RuntimeError('Recovery authorizes at most three new attempts per selected unit')
        grants=protocol.state.setdefault('targeted_retry_authorizations',{})
        revision=doc['revision_id']
        if revision not in grants:
            limits={key:self.ledger.attempts(period,key)+3 for key in sorted(self.recovery_keys)}
            protocol.state.setdefault('attempt_limits',{}).update(limits)
            grants[revision]={'authorized_at':self._clock().isoformat(),'unit_limits':limits,
                              'reason':'User approved revised CO-081 and targeted CO-042 recovery'}
            protocol._save()
        marker=Path(self.config.checkpoint_dir)/('notified-recovery-'+revision.split(':')[1]+'.json')
        if not marker.exists():
            result=self._alerts().dispatch('inicio_programado',period=period,country='CO',cap=12,
                detail='Recuperación puntual: nueva versión de CO-081 en ambos motores y una réplica pendiente de CO-042. Se conservan los demás resultados y el historial; no se repite Colombia completa.')
            if result.get('sent') or result.get('queued'):
                _atomic_write(str(marker),json.dumps(result,ensure_ascii=False))
        print('Colombia | recuperación puntual autorizada: 7 unidades, hasta 3 intentos nuevos por unidad; mismos controles y gasto acumulado.',flush=True)
        return super()._run_locked(**kwargs)

    def _execute_country(self,country,pending,*args,**kwargs):
        if country!='CO':
            raise RuntimeError('Recovery must never measure another country')
        selected=[u for u in pending if unit_key(u) in self.recovery_keys]
        return super()._execute_country(country,selected,*args,**kwargs)


def load_recovery_config(path):
    from .monthly_catalog import resolve_document
    from .config import load_config_dict
    document=json.loads(Path(path).read_text(encoding='utf-8-sig'))
    document,_=resolve_document(document,allow_fetch=False)
    return load_config_dict(document)


def main():
    from contextlib import redirect_stdout,redirect_stderr
    import sys
    from .config import load_config
    from .creds import load_credentials
    from .api import DfsClient
    from .db import PostgresDbClient
    from .notify import GoogleChatNotifier
    from .outbox import Outbox
    from .progress import DualOutput
    parser=argparse.ArgumentParser()
    parser.add_argument('--config',required=True)
    args=parser.parse_args()
    root=Path(__file__).resolve().parents[1]
    os.chdir(root)
    cfg=load_recovery_config(args.config)
    credentials=load_credentials(env_file=str(root/'set-credenciales.txt'))
    client=DfsClient(credentials['DATAFORSEO_LOGIN'],credentials['DATAFORSEO_PASSWORD'],
                     cfg.base_url,timeout=(10,180),max_attempts=1)
    from .dashboard_metrics import verify_live_dashboard
    db=PostgresDbClient(credentials['DATABASE_URL'],project_dir=str(root),
                        dashboard_verifier=verify_live_dashboard)
    notifier=GoogleChatNotifier(cfg.resolve_webhook_url(),timeout=cfg.notify_timeout) if cfg.notifications_enabled else None
    orq=ColombiaRecoveryOrchestrator(cfg,client=client,db=db,notifier=notifier,
                                     outbox=Outbox(str(Path(cfg.checkpoint_dir)/'outbox')))
    with (root/'logs/golden_stack_CO_2026-10.log').open('a',encoding='utf-8',buffering=1) as log:
        with redirect_stdout(DualOutput(sys.stdout,log)),redirect_stderr(DualOutput(sys.stderr,log)):
            try:
                result=orq.run(stop_after_country='CO')
                _atomic_write(str(root/'validation/production_co_202610_catchup/prompt_correction/recovery_result.json'),
                              json.dumps(result,ensure_ascii=False,indent=2))
                print(json.dumps(result,ensure_ascii=False,indent=2),flush=True)
                return 6 if result.get('halted') else 0
            except Exception as exc:
                from .sanitize import sanitize_text
                print('Colombia | recuperación detenida: '+sanitize_text(str(exc)),flush=True)
                return 6
            finally:
                db.close()

if __name__=='__main__':
    raise SystemExit(main())
