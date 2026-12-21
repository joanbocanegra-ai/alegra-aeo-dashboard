"""Transform-level tests for deterministic co-leadership in ``update_db.process_group``.

Two flavours of fixture:
  * SYNTHETIC groups built in-memory (invented text) for the tie / no-tie / no-brand
    scenarios — clearly labelled, never presented as real data.
  * REAL historical CSV output produced by the Golden Stack pipeline (offline,
    read-only) for determinism across hash seeds, row preservation and numeric
    drift against the pre-patch baseline stored in validation/local_backups/.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pandas as pd  # noqa: E402
import update_db as U  # noqa: E402
import gs_leadership as GS  # noqa: E402

REAL_CSV_BIG = os.path.join(ROOT, "golden-stack-output-20260918T213121Z.csv")
REAL_CSV_SMALL = os.path.join(ROOT, "golden-stack-output-20260318T174544Z.csv")
BASELINE = os.path.join(ROOT, "validation", "local_backups", "baseline_update_db_pre_patch.json")

COLS = ["batch_id", "prompt_id", "model_source", "country_id", "product_category",
        "funnel_stage", "prompt_text", "source_producto_raw", "modelo_detectado",
        "status", "replicate_id", "raw_response_text", "raw_citations_json"]


def _group(rows, batch_id="20260101T000000Z", prompt_id="SYN-001", model="chatgpt_search"):
    """Build a synthetic group DataFrame (SYNTHETIC fixture, not real data)."""
    recs = []
    for i, (status, text) in enumerate(rows, start=1):
        recs.append({
            "batch_id": batch_id, "prompt_id": prompt_id, "model_source": model,
            "country_id": "CO", "product_category": "Genérico", "funnel_stage": "BOFU",
            "prompt_text": "SYNTHETIC prompt for tie tests", "source_producto_raw": "Sintético",
            "modelo_detectado": None, "status": status, "replicate_id": i,
            "raw_response_text": text, "raw_citations_json": "",
        })
    return pd.DataFrame(recs, columns=COLS)


# SYNTHETIC fixtures (invented text; not real product data).
# NOTE: update_db.process_group normalizes each replicate's detected ranks to
# ordinal positions (1..n by first-appearance order), so the raw "1,2,3" of the
# illustrative scenario equals ordinal 1,2,3 whenever three tracked brands appear.

# Illustrative scenario: 3 replicates where Alegra averages #2 and Siigo averages
# #2. A third brand (Xero) is also present in all three, so all three tie at #2.
SYN_3WAY_TIE = [
    ("success", "1. Alegra encabeza la lista\n2. Siigo aparece luego\n3. Xero al final"),
    ("success", "1. Xero encabeza la lista\n2. Alegra aparece luego\n3. Siigo al final"),
    ("success", "1. Siigo encabeza la lista\n2. Xero aparece luego\n3. Alegra al final"),
]

# A strict 2-way exact tie at 5/3, with a third brand strictly worse.
#   rep1: Alegra #1, Siigo #2, Xero #3
#   rep2: Siigo #1, Xero #2, Alegra #3
#   rep3: Alegra #1, Siigo #2  (Xero absent)
#   -> Alegra [1,3,1] avg 5/3 ; Siigo [2,1,2] avg 5/3 ; Xero [3,2] avg 5/2
SYN_2WAY_TIE = [
    ("success", "1. Alegra primero\n2. Siigo segundo\n3. Xero tercero"),
    ("success", "1. Siigo primero\n2. Xero segundo\n3. Alegra tercero"),
    ("success", "1. Alegra primero\n2. Siigo segundo"),
]


class TestSyntheticTie(unittest.TestCase):
    def test_illustrative_three_replicate_scenario(self):
        # Alegra [1,2,3] and Siigo [2,3,1], both avg #2 -> co-leadership (Xero ties too).
        res = U.process_group(_group(SYN_3WAY_TIE))
        m = res["metrica"]
        self.assertEqual(m["top_brand"], "Empate: Alegra, Siigo y Xero")
        self.assertEqual(m["top_brand_rank"], 2.0)
        by = {x["brand_name"]: x for x in res["marcas"]}
        self.assertEqual(json.loads(by["Alegra"]["brand_ranks_by_rep"]), [1, 2, 3])
        self.assertEqual(json.loads(by["Siigo"]["brand_ranks_by_rep"]), [2, 3, 1])
        self.assertEqual(by["Alegra"]["brand_rank_avg"], 2.0)
        self.assertEqual(by["Siigo"]["brand_rank_avg"], 2.0)
        flagged = sorted(x["brand_name"] for x in res["marcas"] if x["is_top_brand"])
        self.assertEqual(flagged, ["Alegra", "Siigo", "Xero"])

    def test_two_way_exact_tie_is_co_leadership(self):
        res = U.process_group(_group(SYN_2WAY_TIE))
        m = res["metrica"]
        self.assertEqual(m["top_brand"], "Empate: Alegra y Siigo")
        self.assertEqual(m["top_brand_rank"], 1.67)  # round(5/3, 2)
        by = {x["brand_name"]: x for x in res["marcas"]}
        self.assertEqual(json.loads(by["Alegra"]["brand_ranks_by_rep"]), [1, 3, 1])
        self.assertEqual(json.loads(by["Siigo"]["brand_ranks_by_rep"]), [2, 1, 2])
        self.assertEqual(by["Alegra"]["brand_rank_avg"], 1.67)
        self.assertEqual(by["Siigo"]["brand_rank_avg"], 1.67)
        # only the two exact co-leaders are flagged; the worse brand is not
        flagged = sorted(x["brand_name"] for x in res["marcas"] if x["is_top_brand"])
        self.assertEqual(flagged, ["Alegra", "Siigo"])
        self.assertFalse(by["Xero"]["is_top_brand"])

    def test_single_leader_when_no_tie(self):
        rows = [
            ("success", "1. Alegra primero\n2. Siigo después"),
            ("success", "1. Alegra de nuevo\n2. Siigo lejos"),
            ("success", "1. Alegra siempre\n2. Siigo al final"),
        ]
        res = U.process_group(_group(rows))
        self.assertEqual(res["metrica"]["top_brand"], "Alegra")
        self.assertEqual(res["metrica"]["top_brand_rank"], 1.0)
        flags = sorted(x["brand_name"] for x in res["marcas"] if x["is_top_brand"])
        self.assertEqual(flags, ["Alegra"])

    def test_no_brands_group_has_no_leader(self):
        rows = [("success", "Una respuesta sin ninguna marca registrada.")] * 3
        res = U.process_group(_group(rows))
        self.assertIsNone(res["metrica"]["top_brand"])
        self.assertIsNone(res["metrica"]["top_brand_rank"])
        self.assertEqual(res["marcas"], [])


def _probe_source(csv_path, out_path=None):
    return (
        "import sys, os, json, hashlib\n"
        f"sys.path.insert(0, {ROOT!r})\n"
        "import update_db as U\n"
        f"df = U.load_csv({csv_path!r})\n"
        "groups = df.groupby(['batch_id','prompt_id','model_source'], sort=False)\n"
        "sigs = {}; nmar = 0; ng = 0; ntok = 0\n"
        "for (bid,pid,ms), g in groups:\n"
        "    ng += 1\n"
        "    res = U.process_group(g)\n"
        "    m = res['metrica']\n"
        "    sigs['%s|%s|%s' % (bid,pid,ms)] = [m['top_brand'], sorted(x['brand_name'] for x in res['marcas'] if x['is_top_brand'])]\n"
        "    nmar += len(res['marcas'])\n"
        "    ntok += len(m['ranks_alegra'])\n"
        "blob = json.dumps({'g':ng,'m':nmar,'t':ntok,'s':sigs}, ensure_ascii=False, sort_keys=True)\n"
        "print(hashlib.sha256(blob.encode('utf-8')).hexdigest())\n"
        "print(ng, nmar, ntok)\n"
        + (f"json.dump({{'groups':ng,'marcas':nmar,'alegra_tokens':ntok,'sigs':sigs}}, open({out_path!r},'w',encoding='utf-8'), ensure_ascii=False)\n" if out_path else "")
    )


@unittest.skipUnless(os.path.exists(REAL_CSV_BIG), "real historical CSV not present")
class TestRealDeterminism(unittest.TestCase):
    def _run_seed(self, seed):
        src = _probe_source(REAL_CSV_BIG)
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write(src)
            path = f.name
        try:
            env = dict(os.environ, PYTHONHASHSEED=str(seed))
            r = subprocess.run([sys.executable, path], capture_output=True, text=True,
                               env=env, cwd=ROOT)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip().splitlines()
        finally:
            os.unlink(path)

    def test_labels_and_flags_identical_across_seeds(self):
        digests, tails = set(), set()
        for seed in (1, 2, 3):
            out = self._run_seed(seed)
            digests.add(out[0])
            tails.add(out[1])
        self.assertEqual(len(digests), 1, f"transform not deterministic: {digests}")
        self.assertEqual(len(tails), 1)
        ng, nmar, ntok = (int(x) for x in tails.pop().split())
        self.assertEqual(ng, 201, "group count changed")
        self.assertGreater(nmar, 0)

    def test_tie_groups_now_render_empate_label(self):
        # The pre-patch baseline had these groups resolved to a single (hash-dependent)
        # winner. After the fix every group with 2+ brands at the minimum avg carries
        # an 'Empate:' label and flags all of them.
        src = _probe_source(REAL_CSV_BIG)
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write(src)
            path = f.name
        try:
            out = subprocess.run([sys.executable, path], capture_output=True, text=True,
                                 env=dict(os.environ, PYTHONHASHSEED="1"), cwd=ROOT)
        finally:
            os.unlink(path)
        # recompute in-process for the assertion (deterministic anyway)
        df = U.load_csv(REAL_CSV_BIG)
        labels = {}
        for (bid, pid, ms), g in df.groupby(["batch_id", "prompt_id", "model_source"], sort=False):
            res = U.process_group(g)
            labels[(bid, pid, ms)] = res["metrica"]["top_brand"]
        tie_labels = [v for v in labels.values() if GS.is_tie_label(v)]
        self.assertGreaterEqual(len(tie_labels), 1)
        self.assertTrue(all(v.startswith("Empate: ") for v in tie_labels))


@unittest.skipUnless(os.path.exists(BASELINE), "pre-patch baseline snapshot not present")
@unittest.skipUnless(os.path.exists(REAL_CSV_BIG), "real historical CSV not present")
class TestNumericDriftVsBaseline(unittest.TestCase):
    """Drift guard vs the pre-co-leadership baseline.

    Since the brand hotfix (brand_extractor_v1.1: escaped Markdown, G-Estión alias,
    mentions independent of rank) brand-derived fields change by design; every
    other metric (citas, longitudes…) must not move. The approved visible-mention
    correction may change mention_rate/consistency only to the exact presence
    already calculated in marcas. This is offline; no historical DB is rewritten.
    """

    BRAND_FIELDS = {"top_brand", "top_brand_rank", "avg_brand_mentions",
                    "avg_rank_alegra", "avg_pos_pct_alegra", "ranks_alegra"}

    @classmethod
    def setUpClass(cls):
        with open(BASELINE, encoding="utf-8") as fh:
            cls.base = json.load(fh)
        df = U.load_csv(REAL_CSV_BIG)
        cls.new = {}
        for (bid, pid, ms), g in df.groupby(["batch_id", "prompt_id", "model_source"], sort=False):
            cls.new["%s|%s|%s" % (bid, pid, ms)] = U.process_group(g)

    def test_group_set_preserved(self):
        self.assertEqual(set(self.base.keys()), set(self.new.keys()))

    def test_metric_numeric_fields_unchanged(self):
        changed = []
        for k, newres in self.new.items():
            new_m = newres["metrica"]
            base_m = self.base[k]["metrica"]
            for field, bval in base_m.items():
                if field in self.BRAND_FIELDS:
                    continue
                if field in {'mention_rate','consistency_score'}:
                    count = sum(m['brand_mentions_total'] for m in newres['marcas']
                                if m.get('is_alegra'))
                    n = new_m['num_success']
                    expected = (round(count/n,4) if field=='mention_rate'
                                else round(count/n*100,2)) if n else 0.0
                    self.assertEqual(new_m[field],expected,(k,field))
                    continue
                nval = new_m.get(field)
                # batch_date serialised as isoformat in the snapshot
                if hasattr(nval, "isoformat"):
                    nval = nval.isoformat()
                if nval != bval:
                    changed.append((k, field, bval, nval))
        self.assertEqual(changed, [], f"numeric metrics drifted: {changed[:5]}")

    def test_flags_only_on_minimum(self):
        for k, newres in self.new.items():
            by_name = {m["brand_name"]: m for m in newres["marcas"]}
            flagged = sorted(n for n, m in by_name.items() if m["is_top_brand"])
            # solo compiten marcas con posición en la mayoría de réplicas exitosas
            need = GS.min_support(newres["metrica"]["num_success"])
            avgs = [(m["brand_name"], m["brand_rank_avg"]) for m in newres["marcas"]
                    if m["brand_rank_avg"] is not None
                    and len(json.loads(m["brand_ranks_by_rep"])) >= need]
            if avgs:
                mn = min(v for _, v in avgs)
                expect = sorted(n for n, v in avgs if v == mn)
                self.assertEqual(flagged, expect, f"{k}: flags must equal all exact-minimum brands")
            else:
                self.assertEqual(flagged, [])


@unittest.skipUnless(os.path.exists(REAL_CSV_SMALL), "small historical CSV not present")
class TestRowPreservation(unittest.TestCase):
    def test_rows_preserved_on_real_small_csv(self):
        df = U.load_csv(REAL_CSV_SMALL)
        groups = df.groupby(["batch_id", "prompt_id", "model_source"], sort=False)
        n_groups = 0
        for (bid, pid, ms), g in groups:
            n_groups += 1
            res = U.process_group(g)
            self.assertEqual(len(res["respuestas"]), len(g))
            success = g[g["status"] == "success"]
            n_success = len(success)
            self.assertEqual(res["metrica"]["num_replicates"], len(g))
            self.assertEqual(res["metrica"]["num_success"], n_success)
            # exactly one metrica row per group; marcas count == distinct brands detected
            if res["marcas"]:
                self.assertEqual(len({m["brand_name"] for m in res["marcas"]}), len(res["marcas"]))
                self.assertTrue(any(m["is_top_brand"] for m in res["marcas"]))
        self.assertGreater(n_groups, 0)


if __name__ == "__main__":
    unittest.main()
