#!/usr/bin/env python3
"""Congela un catálogo local en un snapshot canónico + hash.

Uso:
    python -m gs_automation.freeze_cli --from-csv origen.csv --out catalog/frozen.csv

`--from-csv` acepta el CSV exportado del Google Sheet (gviz:out=csv), que se
descarga una sola vez a mano. NO accede a la red ni al Sheet.
"""
from __future__ import annotations

import argparse
import csv
import sys

from .catalog import CATALOG_COLS, catalog_hash, freeze_catalog


def read_csv(path: str) -> list:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows = []
        for r in reader:
            rows.append({(k or "").strip(): (v if v is not None else "") for k, v in r.items()})
    return rows


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Congela el catálogo Golden Stack")
    p.add_argument("--from-csv", required=True, help="CSV de origen (Google Sheet exportado)")
    p.add_argument("--out", required=True, help="Ruta del snapshot congelado")
    args = p.parse_args(argv)

    rows = read_csv(args.from_csv)
    if not rows:
        print("ERROR: el CSV de origen está vacío", file=sys.stderr)
        return 2

    missing = [c for c in ("prompt_id", "country_iso", "priority", "is_active")
               if c not in rows[0]]
    if missing:
        print(f"ERROR: faltan columnas requeridas: {missing}", file=sys.stderr)
        return 2

    h = freeze_catalog(rows, args.out)
    countries = sorted({str(r.get("country_iso", "")).strip().upper() for r in rows})
    print(f"Filas: {len(rows)}")
    print(f"Países: {countries}")
    print(f"Snapshot: {args.out}")
    print(f"Hash: {h}")
    print("\nCopia el hash en config.catalog.hash para fijar el periodo.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
