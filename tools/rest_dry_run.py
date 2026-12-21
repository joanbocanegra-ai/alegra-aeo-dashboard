#!/usr/bin/env python3
"""Dry-run del backend REST contra un batch YA cargado en Supabase (solo GET).

Si no hay JSON publicado local, reconstruye las filas de entrada del batch desde
Supabase (respuestas + metadatos de metricas), corre la transformación vigente
(update_db.process_group vía RestDbClient._groups), arma los payloads de upsert
y los compara por clave+contenido con lo que hay en la DB.

    GS_DB_BACKEND=rest python tools/rest_dry_run.py 20261117T222306Z [--write-idempotent]

--write-idempotent: SOLO si la comparación es exacta (0 diferencias, 0 faltantes,
0 sobrantes) ejecuta el upsert real del batch y verifica que los valores no cambian.
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gs_automation.db_factory import DEFAULT_SUPABASE_URL
from gs_automation.db_rest import RestDbClient, TABLES

META = ["prompt_id", "model_source", "country_id", "product_category", "funnel_stage",
        "source_producto_raw", "prompt_text", "modelo_detectado", "num_replicates", "num_success"]


def _status(m, r):
    """respuestas no persiste status: se infiere de metricas.num_success."""
    if m["num_success"] == m["num_replicates"]:
        return "success"
    if m["num_success"] == 0:
        return "no_result"
    return "success" if (r["raw_response_text"] or "").strip() else "no_result"


def reconstruct_rows(c: RestDbClient, batch_id: str):
    met = {(m["prompt_id"], m["model_source"]): m for m in c.fetch_rows("metricas", META, batch_id)}
    resp = c.fetch_rows("respuestas", ["prompt_id", "model_source", "replicate_id",
                                       "raw_response_text", "raw_citations_json"], batch_id)
    rows, partial = [], []
    for r in sorted(resp, key=lambda x: (x["prompt_id"], x["model_source"], x["replicate_id"])):
        m = met[(r["prompt_id"], r["model_source"])]
        rows.append({"batch_id": batch_id, "prompt_id": r["prompt_id"],
                     "model_source": r["model_source"], "replicate_id": r["replicate_id"],
                     "country_id": m["country_id"], "product_category": m["product_category"],
                     "funnel_stage": m["funnel_stage"],
                     "source_producto_raw": m["source_producto_raw"] or "",
                     "prompt_text": m["prompt_text"], "modelo_detectado": m["modelo_detectado"] or "",
                     "status": _status(m, r), "raw_response_text": r["raw_response_text"] or "",
                     "raw_citations_json": r["raw_citations_json"] or ""})
    for m in met.values():
        if m["num_success"] != m["num_replicates"]:
            partial.append((m["prompt_id"], m["model_source"], m["num_success"], m["num_replicates"]))
    # Orden de grupos = orden de metricas por id (como el publicador)
    return rows, partial


def main():
    batch_id = sys.argv[1]
    write = "--write-idempotent" in sys.argv
    c = RestDbClient(os.environ.get("SUPABASE_URL") or DEFAULT_SUPABASE_URL,
                     os.environ["SUPABASE_SERVICE_KEY"], dry_run=True)
    out = {"batch_id": batch_id}
    out["readiness_precheck"] = {k: v for k, v in c.readiness_precheck([]).items()}
    out["count_batch_db"] = c.count_batch(batch_id)
    rows, partial = reconstruct_rows(c, batch_id)
    out["input_rows"] = len(rows)
    out["groups_with_failed_replicas"] = partial
    out["expected_counts_from_transform"] = c.expected_counts(batch_id, rows)
    plan = c.plan_batch(batch_id, rows)
    out["dry_run_plan"] = {t: {"payload_rows": len(plan[t]["payload"]),
                               "stale_to_delete": len(plan[t]["stale_ids"]),
                               "db_rows": plan[t]["db_rows"]} for t in TABLES}
    v = c.verify_batch_content(batch_id, rows)
    out["verify_batch_content"] = v
    exact = (v["keys_match"] and v["content_match"] and
             all(plan[t]["stale_ids"] == [] for t in TABLES) and
             out["count_batch_db"] == out["expected_counts_from_transform"])
    out["exact_match"] = exact
    calls_before = c.rest.calls
    if write:
        if not exact:
            out["write"] = "OMITIDO: la comparación no es exacta; no se escribe nada"
        else:
            c.dry_run = False
            loaded = c.upsert_batch(batch_id, rows)
            after = c.verify_batch_content(batch_id, rows)
            out["write"] = {"upserted": loaded, "last_plan": c.last_plan,
                            "count_after": c.count_batch(batch_id),
                            "verify_after": {"keys_match": after["keys_match"],
                                             "content_match": after["content_match"]}}
    out["http_calls"] = c.rest.calls
    c.close()
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
