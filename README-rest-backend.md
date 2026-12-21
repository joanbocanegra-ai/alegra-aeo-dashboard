# Golden Stack — backend HTTPS (Supabase PostgREST) para correr desde el box

Fecha: 2026-11-18 (hora Bogotá). Copia de trabajo: `/workspace/golden-stack/` (no se tocó Boreal ni el repo remoto).

## Qué es
El box no alcanza Postgres directo, así que se añadió un backend que carga por HTTPS a
`https://wuzsggiclxumrwuxmflw.supabase.co/rest/v1` (Data API / PostgREST). El backend psycopg2
original queda intacto y sigue siendo el valor por defecto.

| Variable | Valor | Notas |
|---|---|---|
| `GS_DB_BACKEND` | `rest` | `postgres` (defecto) = comportamiento original |
| `SUPABASE_SERVICE_KEY` | `sb_secret_...` | solo por entorno; se envía en `apikey` + `Authorization: Bearer`. Nunca se imprime (repr redactado, cuerpos de error redactados) |
| `SUPABASE_URL` | opcional | defecto `https://wuzsggiclxumrwuxmflw.supabase.co`; se rechaza http, localhost e IPs privadas |
| `GS_DB_DRY_RUN` | `1` | opcional: el cliente REST arma payloads pero no escribe |

Con `GS_DB_BACKEND=rest` ya **no** se exige `DATABASE_URL` en las credenciales; sí `DATAFORSEO_LOGIN/PASSWORD`.

## Archivos
- `gs_automation/db_rest.py` (nuevo): `RestTransport` (HTTPS, reintentos con backoff exponencial+jitter en 408/425/429/5xx y errores de red; 4xx no se reintenta) y `RestDbClient` (misma interfaz que `PostgresDbClient`: `_groups`, `expected_counts`, `upsert_batch`, `count_batch`, `batch_exists`, `verify_batch_content`, `readiness_precheck`, `close`).
- `gs_automation/db_factory.py` (nuevo): `make_db_client()` / `required_credential_keys()` según `GS_DB_BACKEND`.
- `gs_automation/sequential_cli.py`, `gs_automation/runner.py`, `gs_automation/finalize_country.py`: usan la fábrica (antes instanciaban `PostgresDbClient` directo). `finalize_country` además acepta `GS_CREDS_FILE`.
- `update_db.py`: `GS_DB_BACKEND=rest` + `--dry-run` en el CLI; `psycopg2` pasa a import opcional. Transformación (`process_group`) sin cambios.
- `tools/rest_dry_run.py` (nuevo): dry-run/comparación contra un batch ya cargado.
- `tests/test_db_rest.py` (nuevo): 12 pruebas offline.
- Originales previos al cambio: `.orig_pre_rest/`.

## Semántica de carga (diferencia con Postgres)
PostgREST no tiene transacción multi-tabla. `upsert_batch` hace **upsert-then-prune**:
1. Upsert por lotes de 500 con `POST /<tabla>?on_conflict=<clave>&columns=...` y
   `Prefer: resolution=merge-duplicates,return=minimal` (= `ON CONFLICT DO UPDATE` de `update_db.upsert_table`).
2. Borra solo filas del batch cuya clave natural ya no está en el conjunto esperado (marcas/dominios stale), por `id`.

Claves de conflicto: metricas (batch_id, prompt_id, model_source); marcas (+brand_name); dominios (+domain); respuestas (+replicate_id).
Nunca deja el batch vacío a mitad de camino; re-ejecutar tras un fallo converge al mismo estado. El gate de
`publish.py` (conteos esperados = cargados = actuales + `verify_batch_content`) impide marcar publicado un estado parcial.
El pre-check (`readiness_precheck`) es solo GET al OpenAPI: llave válida, 4 tablas expuestas, columnas requeridas.

## Verificación hecha (18/11/2026)
- `GET /rest/v1/` 200; expuestas: catalogo_prompts, dominios, marcas, metricas, raw_output, respuestas.
- Batch `20261117T222306Z` (CO nov): metricas 83, marcas 519, dominios 1245, respuestas 242.
- Dry-run (`tools/rest_dry_run.py`): entradas reconstruidas desde Supabase (no hay published JSON en el box) →
  transformación vigente → conteos y **contenido** idénticos en las 4 tablas, 0 stale.
- Upsert real idempotente del mismo batch: totales de tabla y `created_at` sin cambios, contenido idéntico tras escribir.

## Cómo correr desde el box
```bash
cd /workspace/golden-stack
export GS_DB_BACKEND=rest          # SUPABASE_SERVICE_KEY ya en el entorno
PY=/home/box/.venvs/golden-stack/bin/python
CFG=config/golden_stack.co_202611_box.json      # ajustar period/countries
CREDS=/home/box/.secrets/golden-stack-credenciales.txt
$PY -m gs_automation.sequential_cli --config $CFG --creds-file $CREDS --check-only   # gratis
$PY -m gs_automation.sequential_cli --config $CFG --creds-file $CREDS --prepare      # gratis (user_data DFS)
$PY -m gs_automation.sequential_cli --config $CFG --creds-file $CREDS --run --stop-after CO   # PAGADO
# dry-run de carga contra un batch existente (solo GET):
$PY tools/rest_dry_run.py <batch_id>
```

## Qué falta para una rutina semanal
1. **Estado de producción**: `state/production` del box está vacío. Ledger, checkpoint, error-protocol y published JSON viven en
   `state\production` de Boreal. Sin ellos el box cree que nov-CO está pendiente (prepare: CO 249 unidades) y **volvería a
   pagar y a generar otro batch**. Copiar una vez esa carpeta al box (CopyToBox) o arrancar desde un periodo nuevo.
2. ~~Periodo mensual~~ → resuelto: ver «Cadencia semanal (piloto CO)» abajo.
3. **Tope de gasto**: ver la sección semanal: con los precios de reserva actuales, el tope de US$2.5 bloquea la corrida.
4. **Credenciales en el box** (no impresas): `/home/box/.secrets/golden-stack-credenciales.txt` tiene DATAFORSEO_LOGIN,
   DATAFORSEO_PASSWORD, DATABASE_URL (no usable desde el box) y OPENAI_API_KEY (solo la usa `run_batch.py` legado, el runner no).
   `SUPABASE_SERVICE_KEY` está en el entorno del agente; para una rutina hay que dejarla en un secreto persistente.
   Notificaciones Google Chat: deshabilitadas en la config del box (falta webhook si se quieren).
5. Catálogo: se baja de Google Sheets (gviz CSV público) por periodo, ya funciona desde el box.
6. Verificación del dashboard (`alegra-aeo-dashboard.onrender.com`) es informativa y no bloquea.

## Costo estimado por corrida
- CO real (ledger nov, `confirmed_cost_usd`): ~US$0.97 por 249 unidades (~US$0.0039/unidad).
- Extrapolado a las mismas tarifas: MX 603 u ≈ US$2.35, DO 186 u ≈ US$0.73, CR 135 u ≈ US$0.53 → 4 países ≈ US$4.6/corrida.
- Semanal: solo CO ≈ US$4.2/mes; 4 países ≈ US$20/mes (supera el tope de US$9).
- Reserva preventiva (cota superior que usa el preflight): CO 8.53 (5.69 con max_attempts 2 en la config semanal), MX 20.78, DO 6.38, CR 4.64 USD; saldo DataForSEO hoy ≈ US$44.87.
- Supabase REST: sin costo adicional (unas ~40 llamadas HTTP por carga de un país).


---

# Cadencia semanal (piloto CO, 18/11–15/12/2026)

Decisión de Joan: **CO semanal** durante el piloto; MX/DO/CR siguen **mensuales**.

## Formato de periodo
- Mensual: `YYYY-MM` (sin cambios). Semanal: **semana ISO `YYYY-Www`** (lunes a domingo), p. ej. `2026-W48` = 23–29/11.
- Alias `current-week` (en config o `--period`): semana ISO actual en **hora Colombia (UTC-05)**.
- Se eligió ISO y no `YYYY-MM-DD`: varios módulos detectan estado con `period in filename`; `2026-11` es subcadena de
  `2026-11-23` pero nunca de `2026-W48`, así una semana **no se confunde con el mes 2026-11 ya publicado**.
- Una semana pertenece al **mes de su lunes** (catálogo y tope agregado). Ej.: 2026-W49 (lunes 30/11) → 2026-11.
- Semanas del piloto: W47 (16–22/11), W48 (23–29/11), W49 (30/11–6/12), W50 (7–13/12), W51 (14–20/12; el piloto termina el 15/12).

## Qué cambia por periodo semanal
| Pieza | Comportamiento |
|---|---|
| Config | `period` acepta `YYYY-MM`, `YYYY-Www` o `current-week`; nuevo `budget.weekly_spend_cap_usd`; nuevo `cadence.weekly_countries` (defecto `["CO"]`) y `cadence.allow_existing_week_batch` (defecto `false`) |
| Catálogo | reutiliza el snapshot **mensual** vigente (`catalog/monthly/<mes del lunes>`); sin fetch nuevo si existe |
| Ledger / checkpoint / error protocol / archivo de respuestas | archivos propios: `ledger-2026-W48.jsonl`, `checkpoint-2026-W48.*`, `error-protocol-2026-W48-CO.json`, `responses/…` |
| batch_id | `YYYYMMDDTHHMMSSZ` del instante real; asignado en `batches.json` con clave `2026-W48|CO` |
| Publicación | `published-2026-W48-CO.json`; misma cobertura (≥2 réplicas válidas por prompt y motor para CO) y mismo gate de carga |
| Países | en periodos semanales sólo se miden `weekly_countries`; `--stop-after` con otro país se rechaza |

## Topes
- **Semanal**: `weekly_spend_cap_usd` (ejemplo 2.5) sobre el gasto del periodo semanal.
- **Mensual agregado**: `monthly_spend_cap_usd` (9.0) sobre **mensual + todas las semanas cuyo lunes cae en el mes**
  (también lo ve una corrida mensual de MX/DO/CR). Restante = min(tope semanal − gasto semana, tope mensual − gasto agregado mes).
- Un periodo semanal sin `weekly_spend_cap_usd` no corre (fail-closed). Config CO semanal: semanal US$6.0, mensual US$9, `max_attempts` 2.
- **Reserva de peor caso y liquidación** (decisión de Joan, 18/11): antes de cada país se exige que quepa la cota completa
  (con 3 intentos CO ≈ US$8.53, que no cabía en el mes; con 2 intentos, ver abajo, ≈ **US$5.69** y tope semanal **US$6.0**). Después de publicar, las reservas se **liquidan** al costo confirmado (ver abajo), así que el agregado mensual =
  **confirmado de periodos liquidados + reservas abiertas** (intentos sin costo conocido, con error de archivo o desviación no
  revisada siguen contando su reserva completa).
- **Aprobado por Joan (18/11): `max_attempts: 2`** en la config semanal de CO ⇒ reserva de peor caso CO =
  129 × 0.0092 × 2 + 120 × 0.0138 × 2 = **US$5.6856**; tope semanal **US$6.0**; tope mensual agregado **US$9**.
- `--prepare` 2026-W48 (18/11, gratis): restante US$6.0 (mín. de semanal 6.0 y mensual 9 − 0.968), `budget_ok=true`,
  `collection_preflight_ok=true`, saldo DataForSEO US$44.87 ≥ US$10.69 requeridos. W47: `would_skip=true` (batch del 17/11).

### ¿Caben W48–W51? (cada semana cuenta para el mes de su lunes; supuesto: ~US$0.968 confirmados por corrida, liquidados)
| Semana | Lunes | Mes | Usado del mes antes | Libre (mín. semanal 6 / mensual 9) | Reserva CO | ¿Cabe? | Usado después de liquidar |
|---|---|---|---|---|---|---|---|
| W48 | 23/11 | nov | 0.968 (mensual CO nov) | 6.000 (mensual 8.032) | 5.686 | sí | 1.936 |
| W49 | 30/11 | nov | 1.936 | 6.000 (mensual 7.064) | 5.686 | sí | 2.904 |
| W50 | 07/12 | dic | 0.000 | 6.000 (mensual 9.000) | 5.686 | sí | 0.968 |
| W51 | 14/12 | dic | 0.968 | 6.000 (mensual 8.032) | 5.686 | sí | 1.936 |

Condiciones: la liquidación automática debe aplicarse tras cada semana (si una semana queda con la reserva abierta de 5.69,
la siguiente del mismo mes no cabe); cada corrida puede confirmar hasta ~US$2.35 sin bloquear la siguiente de noviembre.
Las corridas mensuales de MX/DO/CR comparten el mismo agregado de US$9 del mes (su cota ya no cabía antes de este cambio).

## Liquidación de reservas (closed_run_settlement)
Mecanismo existente (`gs_automation/closed_run_settlement.py`), ahora generalizado por `gs_automation/settlement_review.py`:
1. **Revisión SOLO LECTURA** (`build_review`): relee el journal, comprueba journal == índice y, por intento, que el recibo original
   archivado (`responses/`) tenga el mismo task id del proveedor y el mismo costo que el journal y el recibo. Escribe
   `review.json` + `attempts_audit.json` en `state/settlement_reviews/<periodo>-<país>-<ts>/` (fuera de `state/production`) y
   verifica por hashes que el estado no cambió.
2. **Aplicación** (`apply_settlement`): con el lock del colector, re-verifica toda la evidencia y agrega **un único evento**
   `reviewed_cost_settlement` al journal (append-only; el historial de intentos, reservas y costos reportados no se toca).
   Libera exactamente `reserva − costo confirmado`; es idempotente (repetir no libera dos veces).
- **Automática**: `budget.auto_settle_after_publish: true` liquida al terminar cada corrida **semanal publicada** (fuera del lock
  de la corrida). El resultado sale en `result.settlement.<país>` y queda `application.json` en la carpeta de revisión. Si falla,
  no rompe la corrida ya publicada: las reservas siguen abiertas (conservador).
- **Manual**:
```bash
cd /workspace/golden-stack; PY=/home/box/.venvs/golden-stack/bin/python
cp -a state/production state/production.bak-$(date +%Y%m%dT%H%M%S)          # backup previo
$PY -m gs_automation.settlement_review --period 2026-W48 --country CO --review-only   # solo lectura
$PY -m gs_automation.settlement_review --period 2026-W48 --country CO --apply \
    --reason "Liquidación aprobada por <quién> el <fecha>: reserva − costo confirmado"
```
- **Aplicada el 18/11/2026 (11:13 hora Bogotá)** sobre el estado real copiado de Boreal: 2026-11 CO (batch `20261117T222306Z`),
  300 intentos con evidencia verificada, 0 protegidos; uso de presupuesto 3.5328 → **0.968** (liberado 2.5648). Backup:
  `state/production.bak-20261118T111308`; evidencia: `state/settlement_reviews/2026-11-CO-20261118T161318Z/`. Solo cambiaron
  `ledger-2026-11.jsonl` (+1 evento) y su índice (además del archivo vacío `run.lock`, que crea el lock).

## Anti re-pago
1. Un periodo semanal ya publicado no se vuelve a medir (`already_published` / `skipped_published`).
2. **Guardia de semana**: antes de pagar CO en una semana se busca un batch existente del país con `batch_date` en esa semana:
   (a) publicación local del periodo mensual del mes; (b) en Supabase (`metricas`, GET por REST) cualquier batch que no sea
   el asignado a esta semana. Si existe ⇒ `skipped_already_measured_week`, sin GET de saldo ni llamadas pagadas.
   Verificado en vivo (solo lectura): **W47 → `20261117T222306Z` (el mensual de noviembre) ⇒ W47 se salta**; W48 libre.
   Para forzar una semana ya cubierta: `cadence.allow_existing_week_batch: true` (requiere autorización).
3. El periodo mensual `2026-11` sigue con su propio estado; una semana nunca lee/escribe esos archivos.

## Comando de la corrida semanal desde el box (rutina)
Script: `tools/weekly_co.sh` — hace `--prepare` (gratis) y **solo** lanza `--run --stop-after CO` (PAGADO) si
`collection_preflight_ok=true` y la semana no está ya medida (`would_skip=false`). Salidas JSON en `logs/weekly/`.
Códigos: 0 = corrió o semana ya medida; 10 = bloqueado por saldo/presupuesto/insumos; otro = error.
```bash
SUPABASE_SERVICE_KEY=<secreto persistente> /workspace/golden-stack/tools/weekly_co.sh            # semana ISO actual (hora Colombia)
/workspace/golden-stack/tools/weekly_co.sh 2026-W48                                            # semana explícita
```
Equivalente manual:
```bash
cd /workspace/golden-stack && export GS_DB_BACKEND=rest
PY=/home/box/.venvs/golden-stack/bin/python; CFG=config/golden_stack.co_weekly.json; CREDS=/home/box/.secrets/golden-stack-credenciales.txt
$PY -m gs_automation.sequential_cli --config $CFG --creds-file $CREDS --period current-week --prepare > /tmp/prep.json
$PY -c "import json,sys;c=json.load(open('/tmp/prep.json'))['countries']['CO'];sys.exit(0 if c['collection_preflight_ok'] and not c['would_skip'] else 1)" \
  && $PY -m gs_automation.sequential_cli --config $CFG --creds-file $CREDS --period current-week --run --stop-after CO
```
Rutina sugerida: martes 10:00 (hora Bogotá), W48–W51 (24/11, 1/12, 9/12, 15/12). La liquidación de reservas es automática.

## Pruebas
- `tests/test_weekly_settlement.py` (7, sin red): liquidación automática tras publicar una semana (cliente fake con cuerpos
  DataForSEO y costo), idempotencia, costo desconocido protegido, país no cerrado, revisión fuera del estado, y el gate de la semana
  siguiente con reservas abiertas vs liquidadas.
- `tests/test_reviewed_cost_settlement.py` (12): pruebas originales del mecanismo (copiadas de `/workspace/llm/ctx`).
- `tests/test_weekly_periods.py` (25, sin red): formatos/alias/zonas, config, error protocol, archivo, ledger agregado,
  reuso de catálogo mensual, corrida semanal sólo CO con estado propio, guardias anti re-pago (estado local y DB), topes semanal
  y mensual agregado, cobertura ≥2, check-only, corrida mensual sin cambios.
- `tests/test_db_rest.py` (13): incluye `batches_in_range` (sólo GET).
- Suite completa: 183 ok, 4 skipped, 6 fallos preexistentes (servidor HTTP local y un módulo de test ausente en la copia).
- Originales previos a este cambio: `.orig_pre_weekly/`.

## Estado para rutina (18/11/2026)
- Estado de Boreal copiado en `state/production` (1017 archivos) ✔; W47 se salta (estado local + Supabase) ✔.
- `SUPABASE_SERVICE_KEY`: está en el entorno del agente y `bash -lc` la hereda, pero un login shell limpio
  (`env -i … bash -lc`) **no** la tiene ⇒ no es persistente. La rutina necesita el secreto guardado de forma persistente.
- `max_attempts: 2` aplicado; W48 pasa el gate (`budget_ok=true`, `collection_preflight_ok=true`).
