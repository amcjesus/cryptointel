#!/usr/bin/env python3
"""Descarrega séries do FRED (no servidor do GitHub, sem CORS) e escreve data/macro.json.

Requer a variável de ambiente FRED_API_KEY (guardada em GitHub > Settings > Secrets).
O dashboard lê este ficheiro através de raw.githubusercontent.com.
"""
import json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone

SERIES = ["WALCL", "WRESBAL", "WTREGEN", "DTWEXBGS", "RRPONTSYD", "DFEDTARL", "DFEDTARU"]
KEEP = 600  # observações mais recentes por série
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "macro.json")


def fetch_series(series_id, key, retries=3):
    q = urllib.parse.urlencode({
        "series_id": series_id, "api_key": key, "file_type": "json",
        "sort_order": "asc", "limit": 100000,
    })
    url = "https://api.stlouisfed.org/fred/series/observations?" + q
    last = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                payload = json.load(r)
            if "error_message" in payload:
                raise RuntimeError(payload["error_message"])
            rows = []
            for o in payload.get("observations", []):
                try:
                    v = float(o["value"])  # FRED usa "." para valores em falta
                except (TypeError, ValueError):
                    continue
                rows.append({"date": o["date"][:10], "value": v})
            if not rows:
                raise RuntimeError("sem observações válidas")
            return rows[-KEEP:]
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{series_id}: {last}")


def main():
    key = os.environ.get("FRED_API_KEY", "").strip()
    if not key:
        sys.exit("FRED_API_KEY não definida")
    series, failed = {}, []
    for sid in SERIES:
        try:
            series[sid] = fetch_series(sid, key)
        except Exception as e:  # noqa: BLE001
            failed.append(str(e))
    if failed:
        # Falha visível no GitHub Actions e o ficheiro anterior mantém-se intacto.
        sys.exit("Falharam séries: " + " | ".join(failed))
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    doc = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "series": series}
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, separators=(",", ":"))
    os.replace(tmp, OUT)
    print("OK:", {k: (v[-1]["date"], v[-1]["value"]) for k, v in series.items()})


if __name__ == "__main__":
    main()
