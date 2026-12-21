"""Vista previa LOCAL (sin red, sin escribir DB) de las métricas de un país medido pero no publicado."""
import json, os, sys
from pathlib import Path
sys.path.insert(0, '/workspace/golden-stack'); os.chdir('/workspace/golden-stack')
from gs_automation.config import load_config_dict, REQUIRED_ENGINES
from gs_automation.monthly_catalog import resolve_document
from gs_automation.catalog import load_frozen, build_manifest
from gs_automation.checkpoint import CheckpointStore
from gs_automation.prompt_correction import configured_correction
from gs_automation.publish import rows_for_country
from gs_automation.batchid import BatchIdAllocator
import pandas as pd, update_db as udb
cfgp, country, outdir = sys.argv[1], sys.argv[2], sys.argv[3]
doc, _ = resolve_document(json.loads(Path(cfgp).read_text()), allow_fetch=False)
cfg = load_config_dict(doc)
cp = CheckpointStore(cfg.checkpoint_dir)
rows, _ = load_frozen(cfg.catalog_path)
man = build_manifest(rows, countries=cfg.countries, priority=cfg.priority, engines=REQUIRED_ENGINES, period=cfg.period)
man, cp = configured_correction(cfg, man, cp)
batch = BatchIdAllocator(os.path.join(cfg.checkpoint_dir, 'batches.json')).get(cfg.period, country)
rws, _ = rows_for_country(man, cp, cfg.period, country, batch)
df = pd.DataFrame(rws)
out = {"metricas": [], "marcas": [], "dominios": []}
for _, g in df.groupby(["batch_id", "prompt_id", "model_source"], sort=False):
    r = udb.process_group(g)
    out["metricas"].append(r["metrica"])
    out["marcas"] += r.get("marcas", []); out["dominios"] += r.get("dominios", [])
os.makedirs(outdir, exist_ok=True)
for t, v in out.items():
    json.dump(v, open(os.path.join(outdir, f"{batch}_{t}.json"), "w"), ensure_ascii=False, default=str)
print(batch, {t: len(v) for t, v in out.items()})
