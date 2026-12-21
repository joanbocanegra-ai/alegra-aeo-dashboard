#!/usr/bin/env python3
"""gs_status.py — estado determinista de un lote Golden Stack (SOLO LECTURA).

Sin LLM, sin red, sin escrituras: solo lee archivos locales de estado, bitácoras,
/proc (procesos y locks) y calcula. Pensado para la vigilancia barata de corridas.

Uso:
  tools/gs_status.py --period 2026-12 --country MX
  tools/gs_status.py --period 2026-12 --all
  tools/gs_status.py --period 2026-W51 --country CO --stale-minutes 45 [--pretty]

Salida: JSON compacto por stdout (lista si se usa --all o no se indica --country).
Estados:
  published  existe published-<periodo>-<PAÍS>.json
  running    proceso sequential_cli/auto_run vivo para ese país y actividad reciente
  stalled    proceso vivo pero ledger/checkpoint sin escritura > --stale-minutes
  stopped    lote en batches.json, sin published, sin proceso vivo y run.lock libre
  failed     bitácora de auto_run con status failed_* (sin publicar), o la corrida
             cerró (exit registrado en .times) sin publicar
  not_found  no hay lote para ese periodo/país
Códigos de salida: 0 ok, 2 argumentos inválidos.
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_STATE = os.path.join(ROOT, "state", "production")
DEFAULT_LOGS = os.path.join(ROOT, "logs")
DEFAULT_CATALOG = os.path.join(ROOT, "catalog", "monthly")
DEFAULT_AVISOS = "/workspace/seo/georgina/avisos"
BOGOTA = timezone(timedelta(hours=-5))
COUNTRIES = ("CO", "MX", "DO", "CR")
TERMINAL_OK = {"success", "no_aio"}
FINAL_FAIL_PREFIX = "failed_"
MONTHLY_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
WEEKLY_RE = re.compile(r"^(\d{4})-W(0[1-9]|[1-4]\d|5[0-3])$")


def _read_json(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _parse_ts(s):
    if not s or not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _mtime(path):
    try:
        return datetime.fromtimestamp(os.path.getmtime(path), timezone.utc)
    except OSError:
        return None


def valid_period(p):
    if MONTHLY_RE.match(p or ""):
        return True
    m = WEEKLY_RE.match(p or "")
    if not m:
        return False
    try:
        date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
        return True
    except ValueError:
        return False


def catalog_month(period):
    """Mes del catálogo: el mismo si es mensual; el del lunes si es semana ISO."""
    if MONTHLY_RE.match(period):
        return period
    m = WEEKLY_RE.match(period)
    return date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1).strftime("%Y-%m")


def expected_replicas(catalog_root, period, country):
    meta = _read_json(os.path.join(catalog_root, catalog_month(period), "catalog.meta.json"))
    try:
        by = meta["counts"]["units_by_country_engine"][country]
        return int(sum(int(v) for v in by.values()))
    except (TypeError, KeyError, ValueError):
        pass
    path = os.path.join(catalog_root, catalog_month(period), "catalog.csv")
    try:
        total = 0
        with open(path, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if row.get("country_iso") != country or (row.get("is_active") or "").upper() != "TRUE":
                    continue
                n = int(row.get("n_replicates") or 0)
                for col in ("run_chatgpt", "run_ai_overview"):
                    if (row.get(col) or "").upper() == "TRUE":
                        total += n
        return total or None
    except (OSError, ValueError):
        return None


def checkpoint_stats(state, period, country):
    """(réplicas válidas, último ts) del país según checkpoint-<periodo>.jsonl."""
    path = os.path.join(state, f"checkpoint-{period}.jsonl")
    valid, last = 0, None
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                parts = str(d.get("unit_key", "")).split("|")
                c = d.get("country") or (parts[2] if len(parts) > 2 else None)
                if c != country:
                    continue
                if d.get("status") in TERMINAL_OK:
                    valid += 1
                ts = _parse_ts(d.get("ts"))
                if ts and (last is None or ts > last):
                    last = ts
    except OSError:
        return None, None
    return valid, last


def ledger_stats(state, period, country):
    """Costo confirmado (reportado por el proveedor), reservas abiertas y último ts del país."""
    path = os.path.join(state, f"ledger-{period}.jsonl")
    country_of, open_res = {}, {}
    confirmed, last, seen = 0.0, None, False
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                key = str(d.get("unit_key", ""))
                parts = key.split("|")
                if d.get("kind") == "reserve":
                    country_of[key] = d.get("country") or (parts[2] if len(parts) > 2 else None)
                c = d.get("country") or country_of.get(key) or (parts[2] if len(parts) > 2 else None)
                if c != country:
                    continue
                seen = True
                ts = _parse_ts(d.get("ts"))
                if ts and (last is None or ts > last):
                    last = ts
                ident = (key, d.get("attempt"))
                if d.get("kind") == "reserve":
                    open_res[ident] = float(d.get("amount") or 0)
                elif d.get("kind") == "outcome":
                    open_res.pop(ident, None)
                    rc = (d.get("receipt") or {}).get("reported_cost_usd")
                    try:
                        confirmed += float(rc) if rc is not None else 0.0
                    except (TypeError, ValueError):
                        pass
    except OSError:
        return None
    if not seen:
        return None
    return {"confirmed_usd": round(confirmed, 6), "open_count": len(open_res),
            "open_usd": round(sum(open_res.values()), 6), "last": last}


def lock_held(path):
    """True si algún proceso tiene flock sobre el archivo. No crea ni modifica nada."""
    if not os.path.exists(path):
        return False
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def live_runners():
    """Procesos vivos de gs_automation.sequential_cli / auto_run (y tools/recover_*)."""
    out = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        joined = " ".join(args)
        kind = None
        if "gs_automation.sequential_cli" in joined:
            kind = "sequential_cli"
        elif "gs_automation.auto_run_monthly" in joined:
            kind = "auto_run_monthly"
        elif "gs_automation.auto_run" in joined:
            kind = "auto_run"
        elif re.search(r"tools/recover_\w+\.py", joined):
            kind = "recovery"
        if not kind:
            continue
        info = {"pid": int(pid), "kind": kind, "period": None, "config": None, "stop_after": None}
        for i, a in enumerate(args[:-1]):
            if a == "--period":
                info["period"] = args[i + 1]
            elif a == "--country":
                info["stop_after"] = args[i + 1]
            elif a == "--config":
                info["config"] = args[i + 1]
            elif a == "--stop-after":
                info["stop_after"] = args[i + 1]
        for a in args:
            for flag in ("--period=", "--config=", "--stop-after="):
                if a.startswith(flag):
                    info[flag.strip("-=").replace("-", "_")] = a[len(flag):]
        cfg = _read_json(info["config"]) if info["config"] and os.path.isabs(info["config"]) else (
            _read_json(os.path.join(ROOT, info["config"])) if info["config"] else None)
        if isinstance(cfg, dict):
            info["order"] = (cfg.get("scope") or {}).get("order")
            if not info["period"]:
                info["period"] = cfg.get("period")
        if kind == "auto_run":
            info["stop_after"] = info["stop_after"] or "CO"
        elif kind == "auto_run_monthly":
            for a in args:
                if a.startswith("--country="):
                    info["stop_after"] = a.split("=", 1)[1]
        out.append(info)
    return out


def runner_covers(info, period, country, batches):
    p = info.get("period")
    if p == "current-week" or p is None:
        # semana actual o periodo no identificable: solo se asocia si el periodo consultado es semanal
        if p is None and not WEEKLY_RE.match(period):
            return False
    elif p != period:
        return False
    order = info.get("order") or list(COUNTRIES)
    stop = info.get("stop_after")
    run_order = order[:order.index(stop) + 1] if stop in order else order
    if country not in run_order:
        return False
    # país activo = primer país del orden que aún no está publicado
    return True


def active_country(info, period, state):
    order = info.get("order") or list(COUNTRIES)
    stop = info.get("stop_after")
    run_order = order[:order.index(stop) + 1] if stop in order else order
    for c in run_order:
        if not os.path.exists(os.path.join(state, f"published-{period}-{c}.json")):
            return c
    return None


def times_files(logs, period, country):
    d = os.path.join(logs, "monthly")
    res = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return res
    for n in names:
        if n.endswith(".times") and n.startswith(f"run-{period}-{country}"):
            res.append(os.path.join(d, n))
    return res


def parse_times(path):
    rec = {"start": None, "end": None, "exit": None}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line.startswith("start "):
                    rec["start"] = line[6:]
                elif line.startswith("end "):
                    rec["end"] = line[4:]
                elif line.startswith("exit="):
                    rec["exit"] = line[5:]
    except OSError:
        pass
    return rec


def journal_status(logs, period, country):
    found = []
    for sub in ("weekly/auto", "monthly/auto", "monthly"):
        p = os.path.join(logs, sub, f"{period}-{country}.json")
        d = _read_json(p)
        if isinstance(d, dict) and d.get("period") == period and d.get("country") == country:
            found.append((p, d.get("status"), d.get("failure_reason")))
    return found


def publication(state, period, country):
    p = os.path.join(state, f"published-{period}-{country}.json")
    d = _read_json(p)
    if not isinstance(d, dict):
        return False, False, None
    v = d.get("verification") or {}
    exp, act = v.get("expected"), v.get("actual")
    cm = (v.get("content") or {}).get("content_match")
    verified = exp is not None and exp == act and cm is True
    return True, bool(verified), d


def georgina_notified(avisos, period, country, batch_id):
    if not batch_id:
        return False
    return os.path.exists(os.path.join(avisos, f"{period}-{country}-{batch_id}.json"))


def status_for(period, country, args, runners, now):
    state = args.state_dir
    batches = _read_json(os.path.join(state, "batches.json")) or {}
    batch_id = batches.get(f"{period}|{country}")
    published, verified, pub = publication(state, period, country)
    if pub and not batch_id:
        batch_id = pub.get("batch_id")

    valid, ck_last = checkpoint_stats(state, period, country)
    led = ledger_stats(state, period, country)
    expected = expected_replicas(args.catalog_root, period, country)

    times = [parse_times(p) for p in times_files(args.logs_dir, period, country)]
    journals = journal_status(args.logs_dir, period, country)

    stamps = [t for t in (ck_last, led["last"] if led else None) if t]
    if published and pub:
        t = _parse_ts(pub.get("published_at"))
        if t:
            stamps.append(t)
    last = max(stamps) if stamps else None
    if last is None:
        for p in times_files(args.logs_dir, period, country):
            m = _mtime(p)
            if m and (last is None or m > last):
                last = m

    held = lock_held(os.path.join(state, "run.lock"))
    covering = [r for r in runners if runner_covers(r, period, country, batches)]
    proc_alive = False
    for r in covering:
        if r["kind"] in ("auto_run", "auto_run_monthly") and r.get("stop_after") == country:
            proc_alive = True
        elif r["kind"] not in ("auto_run", "auto_run_monthly") and (active_country(r, period, state) == country or r.get("stop_after") == country):
            proc_alive = True
    if covering and held and not published:
        # con run.lock tomado por una corrida viva del mismo periodo, el país activo cuenta como vivo
        proc_alive = proc_alive or any(active_country(r, period, state) == country for r in covering)

    minutes = round((now - last).total_seconds() / 60, 1) if last else None

    reason = None
    if batch_id is None and not published:
        status = "not_found"
    elif published:
        status = "published"
    else:
        jf = [j for j in journals if str(j[1] or "").startswith(FINAL_FAIL_PREFIX)]
        closed = [t for t in times if t["end"] or t["exit"] is not None]
        if proc_alive:
            status = "stalled" if (minutes is not None and minutes > args.stale_minutes) else "running"
        elif jf:
            status, reason = "failed", f"bitácora {os.path.relpath(jf[-1][0], ROOT)}: {jf[-1][1]}"
        elif closed and not held:
            status, reason = "failed", f"corrida cerrada sin publicar (exit={closed[-1]['exit']})"
        elif not held:
            status = "stopped"
            if times and not closed:
                reason = "bitácora .times sin cierre (proceso terminó sin registrar fin)"
        else:
            status, reason = "running", "run.lock tomado pero proceso no identificado"

    pct = round(valid * 100 / expected, 1) if (valid is not None and expected) else None
    ep = _read_json(os.path.join(state, f"error-protocol-{period}-{country}.json"))
    if isinstance(ep, dict) and ep.get("confirmed_cost_usd") is not None:
        # cifra oficial "confirmada" del protocolo de errores (la que reportan los bots)
        cost = round(float(ep["confirmed_cost_usd"]), 6)
    elif led:
        cost = led["confirmed_usd"]
    else:
        cost = None
    can_resume = bool(status in ("stopped", "stalled") and batch_id and (valid or 0) < (expected or 10**9))

    out = {
        "country": country,
        "period": period,
        "batch_id": batch_id,
        "status": status,
        "valid_replicas": valid if valid is not None else (0 if batch_id else None),
        "expected_replicas": expected,
        "pct_complete": pct,
        "last_activity_bogota": last.astimezone(BOGOTA).isoformat(timespec="seconds") if last else None,
        "minutes_since_last_activity": minutes,
        "process_alive": bool(proc_alive),
        "lock_held": bool(held),
        "published": published,
        "published_verified": verified,
        "cost_usd": cost,
        "open_reservations": ({"count": led["open_count"], "usd": led["open_usd"]} if led else None),
        "can_resume": can_resume,
        "georgina_notified": georgina_notified(args.avisos_dir, period, country, batch_id),
    }
    if isinstance(ep, dict) and ep.get("pause"):
        out["error_pause"] = True
    if reason:
        out["status_detail"] = reason
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="Estado de solo lectura de un lote Golden Stack")
    ap.add_argument("--period", required=True, help="YYYY-MM o YYYY-Www")
    ap.add_argument("--country", choices=COUNTRIES)
    ap.add_argument("--all", action="store_true", help="todos los países con lote en el periodo")
    ap.add_argument("--stale-minutes", type=float, default=45.0)
    ap.add_argument("--state-dir", default=DEFAULT_STATE)
    ap.add_argument("--logs-dir", default=DEFAULT_LOGS)
    ap.add_argument("--catalog-root", default=DEFAULT_CATALOG)
    ap.add_argument("--avisos-dir", default=DEFAULT_AVISOS)
    ap.add_argument("--pretty", action="store_true")
    args = ap.parse_args(argv)
    if not valid_period(args.period):
        print(json.dumps({"error": f"periodo inválido: {args.period}"}), file=sys.stderr)
        return 2
    now = datetime.now(timezone.utc)
    runners = live_runners()
    indent = 2 if args.pretty else None
    sep = (",", ": ") if args.pretty else (",", ":")
    if args.country and not args.all:
        res = status_for(args.period, args.country, args, runners, now)
    else:
        batches = _read_json(os.path.join(args.state_dir, "batches.json")) or {}
        countries = [c for c in COUNTRIES if f"{args.period}|{c}" in batches or
                     os.path.exists(os.path.join(args.state_dir, f"published-{args.period}-{c}.json"))]
        if args.country and args.country not in countries:
            countries.append(args.country)
        res = [status_for(args.period, c, args, runners, now) for c in countries]
    print(json.dumps(res, ensure_ascii=False, indent=indent, separators=sep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
