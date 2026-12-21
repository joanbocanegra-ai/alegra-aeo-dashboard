# Golden Stack CO semanal — reintentos y reanudación automática (05/12/2026)

Aprobado por Vania: 3 corridas (22/12, 29/12, 05/01) sin intervención manual, mismos topes (semanal US$6, mensual-CO US$9).

* Disparo: `tools/weekly_co.sh [current-week|YYYY-Www] [etiqueta]` → `gs_automation/auto_run.py` (idempotente).
* Reintentos: `budget.max_attempts=4` = intentos TOTALES por consulta (entre relanzamientos); espera exponencial **entre rondas**
  (30·2^(n-1) s, máx 240 s, ±20 %). `gate_attempts=2` mantiene la cota de preflight; el tope real se aplica en CADA intento
  (`ledger.reserve(cap)`): un reintento que lo pasaría no se envía.
* Reanudación: checkpoint por réplica + ledger por intento + `batches.json` (mismo batch_id). Al relanzar: intentos reservados sin
  desenlace (proceso muerto) se cierran como `timeout_unknown` (sin reembolso), y solo se piden las réplicas no terminales.
* Bitácora: `logs/weekly/auto/<periodo>-CO.json` + `INDEX.jsonl` (`manual_intervention`, `resumes`, `retries_total`, …).
  `manual_intervention` se CALCULA (intentos en el ledger que el disparador no lanzó, pausas reanudadas fuera de él, marcador manual).
* Fallo final (`failed_*`): `registered_failure_for_v3=true`; no se relanza solo ni se rescata a mano.
* Prueba en seco (sin red, US$0): `python tools/auto_resume_dry_run.py`  (resultado guardado en `logs/weekly/auto-dry-run-20261205.txt`).
* Originales previos: `.orig_pre_autoresume/`.

## Exclusión de publicación CO semanal (desde 2026-W52 / 22/12/2026)

Aprobado por Vania el 15/12/2026: «Aplica en Colombia la regla de exclusión como en México desde el 22/12».

* Si el lote CO semanal queda incompleto **sin intentos disponibles** (lo que antes terminaba en `failed_no_progress`, código 20),
  `auto_run` evalúa `gs_automation/co_weekly_publish_exclusion.py`.
* Se excluyen los pares prompt×motor con menos de 2 réplicas válidas, solo si son **≤ 2 pares y ≤ 5 % de los pares** de CO
  y cada réplica faltante agotó `max_attempts` (4). Se quita el par completo, igual que `mx_publish_exclusion`.
* Si la compuerta de `publish_country` pasa sobre el resto, se publica y la bitácora queda en `status=complete_with_exclusion`
  (código 0) con `publish_exclusion` (pares excluidos, cobertura antes/después). El marcador `published-<periodo>-CO.json`
  guarda `publish_exclusion`. Si no aplica, se registra `failed_no_progress` como antes.
* Config: `publication.co_weekly_publish_exclusion` en `config/golden_stack.co_weekly.json`. No cambia `max_attempts` ni topes.
* Prueba en seco (sin red, sin DB): `python -m gs_automation.co_weekly_publish_exclusion --period YYYY-Www [--checkpoint-dir COPIA]`.
* La semana 51 (lote 20261215T130140Z) queda fuera: espera a que Claude complete CO-081 con DataForSEO.
