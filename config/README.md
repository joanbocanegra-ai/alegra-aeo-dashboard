# Configuración del runner seguro

`golden_stack.monitor.example.json` es una plantilla **sin secretos**.

## Pasos
1. Copia la plantilla:
   `copy config\golden_stack.monitor.example.json config\golden_stack.monitor.json`
2. Descarga **una vez** el catálogo del Google Sheet a CSV (gviz) y congélalo:
   `python -m gs_automation.freeze_cli --from-csv catalogo.csv --out catalog\frozen.csv`
3. Copia el hash impreso en `catalog.hash`.
4. Verifica los precios por llamada en la página de precios / panel de
   DataForSEO y escríbelos en `budget.price_per_call_usd`. Luego pon
   `budget.prices_verified = true`.
   - Mientras esté en `false`, el runner se niega a cargar la config (fail-closed).
5. Las credenciales NO van aquí. Se leen de `set-credenciales.txt` (parseo seguro)
   o, preferible, de un JSON privado pasado con `--private-config`.

## Notas de seguridad
- El runner **no** escribe el Sheet ni desactiva AIO; no modifica el esquema.
- El saldo se comprueba con el endpoint **gratuito** `/v3/appendix/user_data`
  antes de gastar créditos. Ese endpoint devuelve `money.{balance,total,limits,
  statistics}` y `result[].price`; el runner **no** afirma que los límites estén
  verificados sólo porque el saldo alcance (ver `strict_limits` en preflight).
- La cota superior cuenta reintentos (`max_attempts`) y `retry_cost_modifier`.

## Alertas (webhook opcional)
```json
"notifications": {
  "enabled": true,
  "webhook_url_file": "..\\Link-webhook-Golden Stack Monitor.txt",
  "timeout": 15
}
```
- `notifications.enabled=true` exige `webhook_url` **o** `webhook_url_file`
  (el runner se niega a cargar si falta).
- El destino se valida de forma **estricta** (https + host + path + exactamente
  `key`/`token`). El secreto **nunca** se imprime ni se incluye en mensajes.
- Si el webhook falla al publicar, la alerta se encola en `checkpoint.dir\outbox`
  y se reintenta con `--flush-outbox` **sin** recargar la DB.

## Intérprete (Task Scheduler)
`schedule\run_monitor.bat` no usa el `python` del PATH. Define `GS_PYTHON` con la
ruta absoluta o crea un `.venv` (basta `python -m venv .venv`).

## Orquestación SECUENCIAL (nuevo)
- `scope.order`: orden de ejecución por país. Debe ser una **permutación exacta**
  de `["CO","MX","DO","CR"]`; por defecto `["MX","CO","DO","CR"]`.
- `budget.monthly_spend_cap_usd`: **tope de gasto ACUMULADO** (mensual), durable
  entre reanudaciones. La plantilla trae `20.0` como **propuesta** (no activada);
  el orquestador secuencial **lo exige** para una corrida real (fail-closed).
- `budget.base_price_usd`: base **documentada** por motor, para reconciliar con
  `user_data.price`.
- `budget.price_paths`: ruta de claves dentro de `user_data.price` para localizar
  el costo de cada motor. Verifícala contra la respuesta real; si el precio
  cambia o la forma es desconocida, se **rechaza**.
- La **reserva** (`reserve_usd`) es un piso de saldo **por país**, NO un cargo
  repetido: no se suma por cada país del orden.

CLI secuencial (check-only por defecto):
```
python -m gs_automation.sequential_cli --config config\golden_stack.monitor.json
python -m gs_automation.sequential_cli --config ... --prepare   # GET gratuito
python -m gs_automation.sequential_cli --config ... --run       # PAGADO
```
Detalle completo en `docs/SEQUENTIAL_AUTOMATION.md`.
