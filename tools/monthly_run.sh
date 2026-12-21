#!/usr/bin/env bash
# Corrida MENSUAL de Golden Stack (DO, CR, MX) con reanudación automática.
# Delega en gs_automation.auto_run_monthly: --prepare (gratis) → --run (PAGADO) solo si
# collection_preflight_ok=true; REANUDA el lote incompleto con el mismo batch_id; relanza si el
# proceso hijo muere (máx. 4 lanzamientos, 8 h). Bitácora: logs/monthly/auto/<periodo>-<PAÍS>.json
# (+ INDEX.jsonl). Lock propio por país: state/production/auto-run-<PAÍS>.lock.
# NO toca la corrida semanal de CO (tools/weekly_co.sh / gs_automation.auto_run).
#
# Uso: tools/monthly_run.sh <DO|CR|MX> <YYYY-MM> [etiqueta] [flags extra...]
#   flags extra se pasan tal cual a auto_run_monthly, p. ej.:
#     --runner-cmd "python3 tools/dry_run_worker.py" --dry-run   (prueba sin costo)
#     --config <ruta>  --max-launches N  --max-hours H  --log-dir <ruta>
#
# Configs por defecto (ambas con "period" FIJO "2026-12" en el archivo; el wrapper pasa
# --period <YYYY-MM>, que sequential_cli usa para SOBRESCRIBIR el periodo de la config):
#   DO, CR → config/golden_stack.do_cr_202612_box.json   (scope.order = DO, CR, MX, CO)
#   MX     → config/golden_stack.mx_only_202612_box.json (scope.order = MX, CO, DO, CR)
#
# Códigos: 0 = publicado / ya publicado / otra corrida o disparo en curso;
#          2 = argumentos inválidos; 10 = bloqueado (prepare, saldo/presupuesto, países previos);
#          20 = incompleto o fallo final registrado (no se relanza solo).
set -uo pipefail
cd /workspace/golden-stack

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; }

if [ $# -lt 2 ]; then usage; exit 2; fi
COUNTRY="$1"; PERIOD="$2"; shift 2
case "$COUNTRY" in
  DO|CR|MX) ;;
  *) echo "país inválido: '$COUNTRY' (solo DO, CR, MX; CO semanal usa tools/weekly_co.sh)" >&2; exit 2 ;;
esac
if ! [[ "$PERIOD" =~ ^[0-9]{4}-(0[1-9]|1[0-2])$ ]]; then
  echo "periodo inválido: '$PERIOD' (se exige YYYY-MM)" >&2; exit 2
fi
LABEL="manual"
if [ $# -gt 0 ] && [[ "$1" != --* ]]; then LABEL="$1"; shift; fi

case "$COUNTRY" in
  DO|CR) CFG="config/golden_stack.do_cr_202612_box.json" ;;
  MX)    CFG="config/golden_stack.mx_only_202612_box.json" ;;
esac

# ¿Prueba? (--runner-cmd o --dry-run entre los extras) → no exige la llave de Supabase.
TEST_MODE=0
for a in "$@"; do
  case "$a" in --runner-cmd|--runner-cmd=*|--dry-run) TEST_MODE=1 ;; esac
done

export GS_DB_BACKEND=rest
if [ "$TEST_MODE" -eq 0 ]; then
  : "${SUPABASE_SERVICE_KEY:?falta SUPABASE_SERVICE_KEY en el entorno}"
fi
PY=/home/box/.venvs/golden-stack/bin/python
[ -x "$PY" ] || PY=python3

CFG_ARGS=(--config "$CFG")
for a in "$@"; do
  case "$a" in --config|--config=*) CFG_ARGS=() ;; esac
done

mkdir -p logs/monthly/auto
exec "$PY" -m gs_automation.auto_run_monthly \
  --country "$COUNTRY" --period "$PERIOD" "${CFG_ARGS[@]}" \
  --creds-file /home/box/.secrets/golden-stack-credenciales.txt \
  --label "$LABEL" "$@"
