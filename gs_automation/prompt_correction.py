"""Explicit approved CO-081 amendment; never edits the frozen catalog/history."""
from __future__ import annotations
import copy
import hashlib
import json
from .checkpoint import CheckpointStore
from .planner import unit_key


def apply_correction(manifest, document):
    d=document
    text=d.get('replacement_prompt_text','')
    revision='sha256:'+hashlib.sha256(text.encode('utf-8')).hexdigest() if isinstance(text,str) else None
    if (d.get('version')!=1 or d.get('period')!=manifest.period
            or d.get('country')!='CO' or d.get('prompt_id')!='CO-081'
            or d.get('base_catalog_hash')!=manifest.catalog_hash
            or not isinstance(text,str) or not 1<=len(text)<=700
            or d.get('revision_id')!=revision or not d.get('approved_by') or not d.get('authorization')):
        raise ValueError('Invalid or unauthorized CO-081 correction')
    result=copy.deepcopy(manifest)
    units=[u for u in result.units if u['country_iso']=='CO' and u['prompt_id']=='CO-081']
    if (len(units)!=6 or {u['model_source'] for u in units}!={'chatgpt_search','google_aio'}
            or any(u['prompt_text']!=d.get('original_prompt_text') for u in units)):
        raise ValueError('Correction differs from original six CO-081 units')
    for u in units:
        u['prompt_text']=text
        u['prompt_revision']=revision
    # catalog_hash still identifies the immutable base, not the amended effective inputs.
    result.prompt_correction=dict(d)
    return result


class CorrectionCheckpoint(CheckpointStore):
    """A filtered view; all writes retain the base journal and original evidence."""
    def __init__(self, base, document):
        self.base=base
        self.dir=base.dir
        self.document=document

    def _corrected_key(self, key):
        return key.startswith(self.document['period']+'|CO-081|CO|')

    def load(self,period):
        state=self.base.load(period)
        return {k:v for k,v in state.items() if not self._corrected_key(k)
                or (v.get('payload') or {}).get('prompt_revision')==self.document['revision_id']}

    def record(self,period,key,status,payload,**kwargs):
        payload=dict(payload or {})
        if self._corrected_key(key):
            payload.update(prompt_revision=self.document['revision_id'],
                           effective_prompt_text=self.document['replacement_prompt_text'])
        self.base.record(period,key,status,payload,**kwargs)

    def mark_country_published(self,period,country,batch_id,verification,run_ts=None):
        verification=dict(verification)
        if country=='CO':
            verification['prompt_correction']=dict(self.document)
        return self.base.mark_country_published(period,country,batch_id,verification,run_ts=run_ts)


def configured_correction(config,manifest,checkpoint):
    path=getattr(config,'prompt_corrections_file',None)
    if not path:
        return manifest,checkpoint
    with open(path,encoding='utf-8') as stream:
        document=json.load(stream)
    if isinstance(checkpoint,CorrectionCheckpoint):
        if checkpoint.document != document:
            raise ValueError('Correction changed during this process')
        checkpoint=checkpoint.base
    return apply_correction(manifest,document),CorrectionCheckpoint(checkpoint,document)
