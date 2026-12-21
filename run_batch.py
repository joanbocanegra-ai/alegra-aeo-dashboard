#!/usr/bin/env python3
"""
run_batch.py — Golden Stack Orchestrator
Lee prompts desde Google Sheets, ejecuta ChatGPT y Google AI Overview,
guarda CSV de respaldo y sube métricas a Supabase.

Uso:
    python run_batch.py                          # todos los prompts activos
    python run_batch.py --country MX             # solo un país
    python run_batch.py --priority P1            # solo prioridad P1
    python run_batch.py --dry-run                # muestra prompts sin ejecutar APIs
    python run_batch.py --country MX --priority P1 --dry-run

Variables de entorno requeridas:
    DATAFORSEO_LOGIN            — Login DataForSEO (ej: growth@alegra.com)
    DATAFORSEO_PASSWORD         — Password DataForSEO
    DATABASE_URL                — Connection string Supabase (puerto 6543)
    GOOGLE_SERVICE_ACCOUNT_JSON — Ruta al JSON de la cuenta de servicio de Google
                                  (opcional: si no se define, se omite la actualización del Sheet)

Nota: ChatGPT se llama a través de DataForSEO ChatGPT LLM Scraper (migrado 2026-07-22).
      Ya no se requiere OPENAI_API_KEY.
"""

import os, re, sys, csv, json, time, random, argparse
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
from requests.auth import HTTPBasicAuth

# Consola de Windows: sin esto, un simple caracter no-ASCII en un print aborta
# el batch completo con UnicodeEncodeError (cp1252) y se pierden todas las
# respuestas acumuladas en memoria. errors="replace" degrada, no mata.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ── Configuración ─────────────────────────────────────────────────────────────

SHEET_ID   = "1nkxU-gHNJbY7SKbBrv4huxePlAT4CZ5KJX4Z3F7pUSE"
SHEET_URL  = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq?tqx=out:csv"

DATAFORSEO_BASE             = "https://api.dataforseo.com"
DATAFORSEO_ENDPOINT         = "/v3/serp/google/organic/live/advanced"
DATAFORSEO_CHATGPT_ENDPOINT = "/v3/ai_optimization/chat_gpt/llm_scraper/live/advanced"

# Delay entre llamadas API (segundos) para evitar rate limits
DELAY_DATAFORSEO  = 2

# ── Resiliencia de red: timeouts y reintentos ────────────────────────────────
# Tuplas (connect, read). El read timeout de ChatGPT LLM Scraper era el cuello
# de botella: con 90 s se perdieron 15/303 réplicas en el batch MX 2026-09-18.
TIMEOUT_CHATGPT = (10, 180)
TIMEOUT_AIO     = (10, 120)

# Intentos totales por réplica (1 inicial + reintentos). Espera entre intentos:
# RETRY_BACKOFF_BASE * 2**(intento-1) + jitter → 5s, 10s, 20s...
MAX_ATTEMPTS       = 3
RETRY_BACKOFF_BASE = 5

# HTTP y errores de tarea de DataForSEO que vale la pena reintentar.
# "Internal SE Server Error" causó 25/300 réplicas perdidas de AIO en MX.
RETRYABLE_HTTP      = {429, 500, 502, 503, 504}
RETRYABLE_TASK_MSGS = ("internal se server error", "internal error", "timeout",
                       "service unavailable", "try again", "too many requests")

_SESSION = None


def _get_session():
    """Session reutilizada: keep-alive evita rehacer el TLS handshake en cada réplica."""
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
        _SESSION.mount("https://", requests.adapters.HTTPAdapter(
            pool_connections=4, pool_maxsize=8))
    return _SESSION


def _dfs_post(url, payload, login, password, timeout, label):
    """
    POST a DataForSEO con reintentos y backoff exponencial.

    Reintenta timeouts, cortes de conexión, HTTP 429/5xx y errores de servidor a
    nivel de tarea (status_code >= 50000). NO reintenta errores de cliente
    (credenciales inválidas, payload mal formado, saldo agotado): reintentarlos
    solo quema tiempo y créditos.

    Retorna (task, None) con la tarea ya validada en 20000,
    o (None, mensaje_de_error) si se agotaron los intentos.
    """
    last_err = "desconocido"

    for attempt in range(1, MAX_ATTEMPTS + 1):
        retryable = False
        try:
            resp = _get_session().post(
                url, auth=HTTPBasicAuth(login, password),
                json=payload, timeout=timeout
            )
            if resp.status_code in RETRYABLE_HTTP:
                last_err, retryable = f"HTTP {resp.status_code}", True
            else:
                resp.raise_for_status()
                tasks = (resp.json() or {}).get("tasks", [])
                if not tasks:
                    last_err, retryable = "no tasks", True
                else:
                    task = tasks[0]
                    code = task.get("status_code")
                    if code == 20000:
                        if attempt > 1:
                            print(f"     recuperado en el intento {attempt}/{MAX_ATTEMPTS}")
                        return task, None
                    msg       = str(task.get("status_message", "unknown"))
                    last_err  = msg
                    retryable = (
                        (isinstance(code, int) and code >= 50000)
                        or any(k in msg.lower() for k in RETRYABLE_TASK_MSGS)
                    )
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError) as e:
            last_err, retryable = f"{type(e).__name__}: {e}", True
        except Exception as e:
            last_err, retryable = str(e), False

        if not retryable or attempt == MAX_ATTEMPTS:
            break

        wait = RETRY_BACKOFF_BASE * (2 ** (attempt - 1)) + random.uniform(0, 2)
        print(f"     {label}: {str(last_err)[:90]} — reintento "
              f"{attempt + 1}/{MAX_ATTEMPTS} en {wait:.1f}s")
        time.sleep(wait)

    return None, last_err

# Mapeo location_code → location_name para ChatGPT LLM Scraper
LOCATION_CODE_TO_NAME = {
    "2170": "Colombia",
    "2484": "Mexico",
    "2214": "Dominican Republic",
    "2188": "Costa Rica",
}

# Columnas del CSV de output (16 columnas estándar Golden Stack)
OUTPUT_COLS = [
    "batch_id", "run_ts", "run_id", "replicate_id",
    "prompt_id", "country_id", "location_code", "product_category",
    "funnel_stage", "source_producto_raw", "prompt_text",
    "model_source", "status", "raw_response_text",
    "raw_citations_json", "outputFileId", "modelo_detectado"
]


# ── Lectura del Golden Stack desde Google Sheets ──────────────────────────────

def load_golden_stack(country=None, priority=None) -> pd.DataFrame:
    """Lee el catálogo de prompts desde Google Sheets y aplica filtros."""
    print(f"Cargando Golden Stack desde Google Sheets...")
    try:
        df = pd.read_csv(SHEET_URL, dtype=str)
        df.columns = [c.strip() for c in df.columns]
    except Exception as e:
        print(f"ERROR cargando el Sheet: {e}")
        sys.exit(1)

    total = len(df)

    # Filtrar activos
    if 'is_active' in df.columns:
        df = df[df['is_active'].str.upper().isin(['TRUE', '1', 'YES', 'SI', 'SÍ'])]

    # Filtros opcionales
    if country:
        df = df[df['country_iso'].str.upper() == country.upper()]
    if priority:
        df = df[df['priority'].str.upper() == priority.upper()]

    print(f"  {total} prompts en el catálogo → {len(df)} activos con los filtros aplicados")
    return df.reset_index(drop=True)


# ── API DataForSEO (ChatGPT LLM Scraper con web search) ──────────────────────

def call_dataforseo_chatgpt(prompt_text: str, location_code: str,
                            language_code: str,
                            login: str, password: str) -> dict:
    """
    Llama a DataForSEO ChatGPT LLM Scraper con force_web_search=True.
    Retorna {'status': 'success'|'error', 'text': str, 'citations': list}
    Migrado 2026-07-22 desde OpenAI directo (gpt-4o-search-preview deprecado).
    """
    from urllib.parse import urlparse

    location_name = LOCATION_CODE_TO_NAME.get(str(location_code), "Colombia")
    url = DATAFORSEO_BASE + DATAFORSEO_CHATGPT_ENDPOINT
    payload = [{
        "keyword":          prompt_text,
        "location_name":    location_name,
        "language_code":    language_code or "es",
        "force_web_search": True,
    }]

    try:
        task, err = _dfs_post(url, payload, login, password,
                              TIMEOUT_CHATGPT, "ChatGPT")
        if err:
            return {"status": "error",
                    "text": f"DataForSEO ChatGPT error: {err}", "citations": []}

        results = task.get("result", [])
        if not results:
            return {"status": "error", "text": "no results", "citations": []}

        items = results[0].get("items", []) if results else []

        # Reconstruir texto completo concatenando todos los items.markdown
        text_parts = [item.get("markdown", "") for item in items if item.get("markdown")]
        full_text = "\n\n".join(text_parts)

        # Extraer citaciones de items[*].sources
        citations = []
        seen_urls = set()
        for item in items:
            for src in item.get("sources", []) or []:
                src_url = src.get("url", "")
                if src_url and src_url not in seen_urls:
                    seen_urls.add(src_url)
                    domain = ""
                    try:
                        domain = urlparse(src_url).netloc.lower()
                        if domain.startswith("www."):
                            domain = domain[4:]
                    except Exception:
                        pass
                    citations.append({
                        "title":            src.get("title", ""),
                        "url":              src_url,
                        "domain":           domain,
                        "publication_date": src.get("publication_date", ""),
                    })

        if not full_text:
            return {"status": "error", "text": "respuesta vacía de ChatGPT", "citations": []}

        return {"status": "success", "text": full_text, "citations": citations}

    except Exception as e:
        return {"status": "error", "text": str(e), "citations": []}


# ── Prompt centinela: con que modelo se midio este batch ─────────────────────
# El free tier de ChatGPT cambia de modelo sin aviso (6-ago-2026: GPT-5.5 Instant
# -> GPT-5.6 Luna) y el scraper de DataForSEO devuelve el campo "model" vacio.
# Sin este registro, una caida de mention_rate por cambio de modelo es
# indistinguible de una caida por perdida de contenido.
SENTINEL_PROMPT = "¿Qué modelo de lenguaje eres exactamente? Dime el nombre y versión."
RE_MODELO = re.compile(
    r"(gpt[-\s]?[0-9]+(?:\.[0-9]+)?o?(?:[-\s](?:luna|sol|terra|astra|instant|turbo|mini|nano))?|o[0-9](?:[-\s]mini)?)", re.I)


def detectar_modelo(location_code: str, language_code: str,
                    login: str, password: str) -> str:
    """
    Pregunta al motor que modelo es. Devuelve el identificador normalizado
    (ej. 'gpt-5.6-luna'), o 'desconocido' si no se pudo determinar.

    Un modelo puede equivocarse sobre su propia identidad, asi que esto es un
    indicio fechado, no una certificacion del proveedor.
    """
    res = call_dataforseo_chatgpt(SENTINEL_PROMPT, location_code, language_code,
                                  login, password)
    if res["status"] != "success":
        return "desconocido"
    m = RE_MODELO.search(res["text"] or "")
    if not m:
        return "desconocido"
    return m.group(1).lower().replace(" ", "-")


# ── API DataForSEO (Google AI Overview) ──────────────────────────────────────

def call_dataforseo(prompt_text: str, location_code: str,
                    language_code: str, device: str,
                    login: str, password: str) -> dict:
    """
    Llama a DataForSEO /v3/serp/google/ai_mode/live/advanced.
    Retorna {'status': 'success'|'error', 'text': str, 'citations': list}
    """
    url  = DATAFORSEO_BASE + DATAFORSEO_ENDPOINT
    payload = [{
        "keyword":                  prompt_text,
        "location_code":            int(location_code),
        "language_code":            language_code or "es",
        "device":                   device or "desktop",
        "os":                       "windows",
        "load_async_ai_overview":   True,
    }]

    try:
        task, err = _dfs_post(url, payload, login, password,
                              TIMEOUT_AIO, "Google AIO")
        if err:
            return {"status": "error",
                    "text": f"DataForSEO error: {err}", "citations": []}

        results = task.get("result", [])
        if not results:
            return {"status": "error", "text": "no results", "citations": []}

        items = results[0].get("items", [])
        ai_text    = ""
        citations  = []

        # DEBUG: mostrar tipos de items encontrados
        if os.environ.get("DEBUG_DFS"):
            item_types = [i.get("type") for i in items]
            print(f"     [DEBUG] item types: {item_types}")
            for item in items:
                if item.get("type") == "ai_overview":
                    print(f"     [DEBUG] ai_overview keys: {list(item.keys())}")
                    print(f"     [DEBUG] ai_overview snippet: {str(item)[:600]}")
                    break

        for item in items:
            if item.get("type") == "ai_overview":
                # Texto del AI Overview — puede estar en markdown, text o description
                ai_text = (item.get("markdown", "") or
                           item.get("text", "") or
                           item.get("description", "") or
                           item.get("featured_title", "") or "")

                # Citaciones — pueden estar en references, items o asistant_message
                refs = (item.get("references") or
                        item.get("items") or
                        item.get("asistant_message", {}).get("references", []) or [])

                for ref in refs:
                    domain = ""
                    source_url = ref.get("url", ref.get("source", ""))
                    if source_url:
                        try:
                            from urllib.parse import urlparse
                            domain = urlparse(source_url).netloc.lower()
                            if domain.startswith("www."):
                                domain = domain[4:]
                        except Exception:
                            pass
                    citations.append({
                        "title":  ref.get("title", ""),
                        "url":    source_url,
                        "domain": domain,
                    })

                # Si no hay texto pero hay items anidados, intentar extraer de ahí
                if not ai_text and item.get("items"):
                    for sub in item.get("items", []):
                        ai_text += sub.get("text", "") or sub.get("description", "") or ""

                break  # solo el primer ai_overview

        if not ai_text:
            return {"status": "no_aio", "text": "", "citations": []}

        return {"status": "success", "text": ai_text, "citations": citations}

    except Exception as e:
        return {"status": "error", "text": str(e), "citations": []}


# ── Ejecución de batch ────────────────────────────────────────────────────────

def run_batch(df: pd.DataFrame, dry_run: bool = False, engines_filter: list = None, batch_id_override: str = None) -> tuple[str, list]:
    """
    Ejecuta el batch completo.
    Retorna (batch_id, lista de filas de output)
    """
    # Credenciales
    dfs_login    = os.environ.get("DATAFORSEO_LOGIN")
    dfs_password = os.environ.get("DATAFORSEO_PASSWORD")

    if not dry_run:
        missing = []
        if not dfs_login:    missing.append("DATAFORSEO_LOGIN")
        if not dfs_password: missing.append("DATAFORSEO_PASSWORD")
        if missing:
            print(f"ERROR: Faltan variables de entorno: {', '.join(missing)}")
            sys.exit(1)

    batch_id = batch_id_override if batch_id_override else datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rows     = []

    total_prompts = len(df)
    total_calls   = sum(
        (int(row.get('run_chatgpt', '0').upper() in ['TRUE','1','YES']) +
         int(row.get('run_ai_overview', '0').upper() in ['TRUE','1','YES'])) *
        int(row.get('n_replicates', '3'))
        for _, row in df.iterrows()
    )

    print(f"\nbatch_id: {batch_id}")
    print(f"Prompts a ejecutar: {total_prompts}")
    print(f"Llamadas API estimadas: {total_calls}")

    if dry_run:
        print("\n[DRY RUN] Prompts que se ejecutarían:\n")
        for _, row in df.iterrows():
            motors = []
            if row.get('run_chatgpt', '').upper() in ['TRUE', '1', 'YES']:
                motors.append('chatgpt_search')
            if row.get('run_ai_overview', '').upper() in ['TRUE', '1', 'YES']:
                motors.append('google_aio')
            print(f"  {row['prompt_id']} [{row.get('country_iso','')}] {row.get('funnel_stage','')} "
                  f"× {row.get('n_replicates','3')} réplicas × {motors}")
        return batch_id, []

    call_count = 0
    modelo_por_pais = {}   # country_id -> modelo reportado por el prompt centinela

    for idx, row in df.iterrows():
        prompt_id        = row['prompt_id']
        country_id       = row.get('country_iso', row.get('country_id', ''))
        location_code    = row.get('location_code', '2484')
        language_code    = row.get('language_code', 'es')
        device           = row.get('device', 'desktop')
        funnel_stage     = row.get('funnel_stage', '')
        product_category = row.get('product_category', '')
        source_raw       = row.get('source_producto_raw', '')
        prompt_text      = row.get('prompt_text', '')
        n_rep            = int(row.get('n_replicates', '3'))

        # Una sola deteccion por pais: el modelo no cambia dentro de un batch
        if country_id not in modelo_por_pais:
            modelo_por_pais[country_id] = detectar_modelo(
                location_code, language_code, dfs_login, dfs_password)
            print(f"  modelo detectado en {country_id}: {modelo_por_pais[country_id]}")
        modelo_detectado = modelo_por_pais[country_id]

        run_chatgpt     = row.get('run_chatgpt', 'TRUE').upper() in ['TRUE', '1', 'YES']
        run_ai_overview = row.get('run_ai_overview', 'TRUE').upper() in ['TRUE', '1', 'YES']

        # Aplicar filtro de engines si se especificó
        if engines_filter:
            run_chatgpt     = run_chatgpt     and ('chatgpt_search' in engines_filter)
            run_ai_overview = run_ai_overview and ('google_aio'     in engines_filter)

        print(f"\n[{idx+1}/{total_prompts}] {prompt_id} — {prompt_text[:70]}...")

        # ── ChatGPT ──────────────────────────────────────────────────────────
        if run_chatgpt:
            for rep in range(1, n_rep + 1):
                run_id  = f"{prompt_id}-chatgpt_search-{batch_id}-r{rep:02d}"
                run_ts  = datetime.now(timezone.utc).isoformat()
                call_count += 1
                print(f"  → ChatGPT réplica {rep}/{n_rep}  (llamada #{call_count})")

                result = call_dataforseo_chatgpt(
                    prompt_text, location_code, language_code,
                    dfs_login, dfs_password
                )

                rows.append({
                    "batch_id":            batch_id,
                    "run_ts":              run_ts,
                    "run_id":              run_id,
                    "replicate_id":        rep,
                    "prompt_id":           prompt_id,
                    "country_id":          country_id,
                    "location_code":       location_code,
                    "product_category":    product_category,
                    "funnel_stage":        funnel_stage,
                    "source_producto_raw": source_raw,
                    "prompt_text":         prompt_text,
                    "model_source":        "chatgpt_search",
                    "status":              result["status"],
                    "raw_response_text":   result["text"],
                    "raw_citations_json":  json.dumps(result["citations"], ensure_ascii=False),
                    "outputFileId":        "",
                    "modelo_detectado":    modelo_detectado,
                })

                if result["status"] == "error":
                    print(f"     ERROR: {result['text'][:100]}")
                else:
                    print(f"     OK — {len(result['text'])} chars, {len(result['citations'])} citas")

                if rep < n_rep:
                    time.sleep(DELAY_DATAFORSEO)

        # ── Google AI Overview ────────────────────────────────────────────────
        if run_ai_overview:
            for rep in range(1, n_rep + 1):
                run_id  = f"{prompt_id}-google_aio-{batch_id}-r{rep:02d}"
                run_ts  = datetime.now(timezone.utc).isoformat()
                call_count += 1
                print(f"  → Google AIO réplica {rep}/{n_rep}  (llamada #{call_count})")

                result = call_dataforseo(
                    prompt_text, location_code, language_code, device,
                    dfs_login, dfs_password
                )

                rows.append({
                    "batch_id":            batch_id,
                    "run_ts":              run_ts,
                    "run_id":              run_id,
                    "replicate_id":        rep,
                    "prompt_id":           prompt_id,
                    "country_id":          country_id,
                    "location_code":       location_code,
                    "product_category":    product_category,
                    "funnel_stage":        funnel_stage,
                    "source_producto_raw": source_raw,
                    "prompt_text":         prompt_text,
                    "model_source":        "google_aio",
                    "status":              result["status"],
                    "raw_response_text":   result["text"],
                    "raw_citations_json":  json.dumps(result["citations"], ensure_ascii=False),
                    "outputFileId":        "",
                    "modelo_detectado":    "",
                })

                if result["status"] == "error":
                    print(f"     ERROR: {result['text'][:100]}")
                elif result["status"] == "no_aio":
                    print(f"     Sin AI Overview para este prompt/país")
                else:
                    print(f"     OK — {len(result['text'])} chars, {len(result['citations'])} citas")

                if rep < n_rep:
                    time.sleep(DELAY_DATAFORSEO)

    print_coverage(rows)
    return batch_id, rows


def print_coverage(rows: list) -> dict:
    """
    Resumen de cobertura por motor al cerrar el batch. 'no_aio' se reporta
    aparte: es un resultado legítimo (ese prompt no dispara AI Overview),
    no un fallo de red.
    """
    stats = {}
    for r in rows:
        m = stats.setdefault(r["model_source"],
                             {"total": 0, "ok": 0, "no_aio": 0, "error": 0})
        m["total"] += 1
        m[r["status"] if r["status"] in ("no_aio", "error") else "ok"] += 1

    print("\n" + "=" * 62)
    print("COBERTURA DEL BATCH")
    print("=" * 62)
    for motor, m in sorted(stats.items()):
        pct = 100.0 * m["ok"] / m["total"] if m["total"] else 0.0
        extra = f", {m['no_aio']} sin AIO" if m["no_aio"] else ""
        print(f"  {motor:<16} {m['ok']:>4}/{m['total']:<4} réplicas OK "
              f"({pct:5.1f}%) — {m['error']} con error{extra}")

    fallidos = sorted({
        (r["prompt_id"], r["model_source"]) for r in rows if r["status"] == "error"
    })
    if fallidos:
        print(f"\n  {len(fallidos)} prompt×motor con al menos una réplica fallida:")
        for pid, motor in fallidos[:25]:
            print(f"    - {pid} / {motor}")
        if len(fallidos) > 25:
            print(f"    ... y {len(fallidos) - 25} más")
        print("\n  Para recuperarlos reusando el mismo batch_id:")
        print("    python run_batch.py --country XX --batch-id <batch_id> "
              "--engines <motor> --from-prompt <primer prompt fallido>")
    print("=" * 62)
    return stats


# ── Detectar y deshabilitar AIO en Sheet ─────────────────────────────────────

def find_no_aio_prompts(rows: list) -> list:
    """
    Retorna lista de prompt_ids donde TODAS las réplicas de google_aio
    devolvieron status 'no_aio'.
    """
    from collections import defaultdict
    aio_rows = [r for r in rows if r["model_source"] == "google_aio"]
    by_prompt = defaultdict(list)
    for r in aio_rows:
        by_prompt[r["prompt_id"]].append(r["status"])

    to_disable = []
    for prompt_id, statuses in by_prompt.items():
        if statuses and all(s == "no_aio" for s in statuses):
            to_disable.append(prompt_id)
    return to_disable


def disable_aio_in_sheet(prompt_ids: list):
    """
    Actualiza run_ai_overview = FALSE en el Google Sheet para los prompt_ids dados.
    Requiere la variable de entorno GOOGLE_SERVICE_ACCOUNT_JSON con la ruta al JSON.
    """
    if not prompt_ids:
        return

    sa_path = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not sa_path:
        print("\nAVISO: GOOGLE_SERVICE_ACCOUNT_JSON no definida.")
        print(f"  Marca manualmente run_ai_overview=FALSE para: {prompt_ids}")
        return

    try:
        import gspread
        from google.oauth2.service_account import Credentials

        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds  = Credentials.from_service_account_file(sa_path, scopes=scopes)
        gc     = gspread.authorize(creds)
        ws     = gc.open_by_key(SHEET_ID).sheet1

        # Leer encabezados para encontrar las columnas correctas
        headers = ws.row_values(1)
        try:
            col_prompt_id = headers.index("prompt_id") + 1
            col_run_aio   = headers.index("run_ai_overview") + 1
        except ValueError as e:
            print(f"  ERROR: columna no encontrada en el Sheet: {e}")
            return

        # Leer todos los prompt_ids del sheet
        all_prompt_ids = ws.col_values(col_prompt_id)

        updated = []
        for prompt_id in prompt_ids:
            try:
                row_num = all_prompt_ids.index(prompt_id) + 1  # 1-indexed
                ws.update_cell(row_num, col_run_aio, "FALSE")
                updated.append(prompt_id)
            except ValueError:
                print(f"  AVISO: prompt_id '{prompt_id}' no encontrado en el Sheet")

        if updated:
            print(f"\n  Sheet actualizado — run_ai_overview=FALSE para: {updated}")

    except ImportError:
        print("\nAVISO: gspread no instalado. Ejecuta: pip install gspread google-auth")
        print(f"  Marca manualmente run_ai_overview=FALSE para: {prompt_ids}")
    except Exception as e:
        print(f"\nERROR actualizando el Sheet: {e}")
        print(f"  Marca manualmente run_ai_overview=FALSE para: {prompt_ids}")


# ── Guardar CSV de respaldo ───────────────────────────────────────────────────

def save_csv(batch_id: str, rows: list) -> str:
    """Guarda el output crudo como CSV de respaldo."""
    filename = f"golden-stack-output-{batch_id}.csv"
    with open(filename, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_COLS, delimiter='\t')
        writer.writeheader()
        writer.writerows(rows)
    print(f"\nCSV guardado: {filename}")
    return filename


# ── Procesar y subir a Supabase ───────────────────────────────────────────────

def upload_to_supabase(csv_path: str):
    """Reutiliza la lógica de update_db.py para subir a Supabase."""
    script_dir = Path(__file__).parent
    update_db_path = script_dir / "update_db.py"

    if not update_db_path.exists():
        print("ERROR: update_db.py no encontrado. Sube el CSV manualmente con:")
        print(f"  python update_db.py {csv_path}")
        return

    # v2.7: resolver goto de AIO justo antes de update_db.py. Si devuelve != 0
    # (1 = lote < 95 % resuelto por HTTP; 2 = Google bloqueó) no se sube nada.
    import os as _os, subprocess
    root = Path(__file__).parent
    cache = _os.environ.get("GS_GOTO_CACHE") or str(root / "state" / "production" / "goto_cache.jsonl")
    Path(cache).parent.mkdir(parents=True, exist_ok=True)
    rc = subprocess.run([sys.executable, "-m", "gs_automation.goto_resolution", csv_path,
                         "--cache", cache], cwd=str(root)).returncode
    if rc != 0:
        print(f"ERROR v2.7: goto_resolution devolvió {rc}; no se sube a Supabase.")
        print(f"  Reintentar: python -m gs_automation.goto_resolution {csv_path} --cache {cache}")
        return

    import importlib.util
    spec = importlib.util.spec_from_file_location("update_db", update_db_path)
    update_db = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(update_db)
    update_db.main([csv_path])


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    global MAX_ATTEMPTS, TIMEOUT_CHATGPT, TIMEOUT_AIO

    parser = argparse.ArgumentParser(description="Golden Stack Orchestrator")
    parser.add_argument("--country",  help="Filtrar por país (ej: MX, CO, DO, CR)")
    parser.add_argument("--priority", help="Filtrar por prioridad (ej: P1, P2, P3)")
    parser.add_argument("--dry-run",  action="store_true",
                        help="Muestra los prompts sin ejecutar las APIs")
    parser.add_argument("--no-upload", action="store_true",
                        help="Guarda CSV pero no sube a Supabase")
    parser.add_argument("--limit", type=int, default=0,
                        help="Limitar a los primeros N prompts (para pruebas)")
    parser.add_argument("--engines", default="",
                        help="Motores a ejecutar: chatgpt_search, google_aio, o ambos separados por coma (defecto: ambos)")
    parser.add_argument("--from-prompt", default="",
                        help="Empezar desde este prompt_id (ej: MX-057)")
    parser.add_argument("--batch-id", default="",
                        help="Reutilizar un batch_id existente (ej: 20260319T171934Z) para complementar datos")
    parser.add_argument("--max-attempts", type=int, default=MAX_ATTEMPTS,
                        help=f"Intentos por réplica ante fallos de red o 5xx (defecto: {MAX_ATTEMPTS})")
    parser.add_argument("--timeout-chatgpt", type=int, default=TIMEOUT_CHATGPT[1],
                        help=f"Read timeout de ChatGPT LLM Scraper en segundos (defecto: {TIMEOUT_CHATGPT[1]})")
    parser.add_argument("--timeout-aio", type=int, default=TIMEOUT_AIO[1],
                        help=f"Read timeout de Google AI Overview en segundos (defecto: {TIMEOUT_AIO[1]})")
    args = parser.parse_args()

    # Aplicar overrides de resiliencia
    MAX_ATTEMPTS    = max(1, args.max_attempts)
    TIMEOUT_CHATGPT = (TIMEOUT_CHATGPT[0], args.timeout_chatgpt)
    TIMEOUT_AIO     = (TIMEOUT_AIO[0],     args.timeout_aio)
    print(f"  Resiliencia: {MAX_ATTEMPTS} intentos/réplica · "
          f"read timeout ChatGPT {TIMEOUT_CHATGPT[1]}s · AIO {TIMEOUT_AIO[1]}s")

    # 1. Cargar prompts
    df = load_golden_stack(country=args.country, priority=args.priority)

    if args.limit and args.limit > 0:
        df = df.head(args.limit)
        print(f"  (limitado a {args.limit} prompts por --limit)")

    # Filtro --from-prompt
    if args.from_prompt:
        ids = list(df["prompt_id"])
        if args.from_prompt in ids:
            start_idx = ids.index(args.from_prompt)
            df = df.iloc[start_idx:]
            print(f"  (iniciando desde {args.from_prompt}, prompt {start_idx+1} del conjunto original)")
        else:
            print(f"AVISO: prompt_id '{args.from_prompt}' no encontrado. Se ejecutan todos.")

    # Filtro --engines
    engines_filter = [e.strip() for e in args.engines.split(",") if e.strip()] if args.engines else []

    if len(df) == 0:
        print("No hay prompts que procesar con los filtros indicados.")
        sys.exit(0)

    # 2. Ejecutar batch
    batch_id, rows = run_batch(df, dry_run=args.dry_run, engines_filter=engines_filter, batch_id_override=args.batch_id or None)

    if args.dry_run or not rows:
        return

    # 3. Guardar CSV de respaldo
    csv_path = save_csv(batch_id, rows)

    # 4. Subir a Supabase
    if not args.no_upload:
        db_url = os.environ.get("DATABASE_URL")
        if not db_url:
            print("\nAVISO: DATABASE_URL no definida. Sube el CSV manualmente:")
            print(f"  python update_db.py {csv_path}")
        else:
            print("\nSubiendo a Supabase...")
            upload_to_supabase(csv_path)
    else:
        print(f"\nCSV listo. Para subir a Supabase:")
        print(f"  python update_db.py {csv_path}")

    # 5. Deshabilitar AIO en Sheet para prompts que nunca generaron AI Overview
    no_aio_prompts = find_no_aio_prompts(rows)
    if no_aio_prompts:
        print(f"\nPrompts con 0/3 réplicas AIO: {no_aio_prompts}")
        print("Actualizando run_ai_overview=FALSE en el Sheet...")
        disable_aio_in_sheet(no_aio_prompts)
    else:
        print("\nTodos los prompts generaron al menos 1 AI Overview. No hay cambios en el Sheet.")

    print(f"\n✓ Batch {batch_id} completado. {len(rows)} filas procesadas.")


if __name__ == "__main__":
    main()
