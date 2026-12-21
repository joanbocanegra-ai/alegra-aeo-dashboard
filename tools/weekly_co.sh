#!/usr/bin/env bash
# Corrida SEMANAL de Golden Stack CO desde la caja — AUTOMÁTICA, sin intervención manual.
# Delega en gs_automation.auto_run: --prepare (gratis) → --run (PAGADO) solo si collection_preflight_ok=true;
# REANUDA el lote incompleto de la semana con el mismo batch_id (no empieza otro), reintenta con espera
# exponencial y relanza si el proceso muere. Bitácora: logs/weekly/auto/<periodo>-CO.json (+ INDEX.jsonl)
# con manual_intervention, reintentos y reanudaciones. Un fallo final se REGISTRA (v3) y no se rescata a mano.
# Es IDEMPOTENTE: se puede disparar varias veces el mismo día (disparo de respaldo); si ya está publicado, 0 llamadas.
# Requiere SUPABASE_SERVICE_KEY en el entorno (nunca se imprime).
# Uso: tools/weekly_co.sh [current-week|YYYY-Www] [etiqueta_disparo]
# Códigos: 0 = publicado / ya completo / otro disparo en curso; 10 = bloqueado por saldo/presupuesto/insumos;
#          20 = incompleto o detenido: fallo registrado (no se rescata).
#          Desde 2026-W52: si solo faltan pocos pares prompt×motor (≤2 y ≤5 %), se publican excluidos
#          (status complete_with_exclusion, código 0); ver AUTO_RESUME.md.
set -uo pipefail
cd /workspace/golden-stack
export GS_DB_BACKEND=rest
: "${SUPABASE_SERVICE_KEY:?falta SUPABASE_SERVICE_KEY en el entorno}"
PY=/home/box/.venvs/golden-stack/bin/python
mkdir -p logs/weekly/auto
exec $PY -m gs_automation.auto_run \
  --config config/golden_stack.co_weekly.json \
  --creds-file /home/box/.secrets/golden-stack-credenciales.txt \
  --period "${1:-current-week}" --trigger "${2:-scheduled}"
