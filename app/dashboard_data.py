"""Dashboard payload: per-period net sales by market, from the same DuckDB file."""

import json
from datetime import date
from pathlib import Path

import duckdb

from app.tools import DB_PATH, NON_COUNTRY, market_metrics

ROOT = Path(__file__).resolve().parents[1]
CFG = json.loads((ROOT / "config" / "experiment.json").read_text(encoding="utf-8"))

PERIODS = {
    "initial": ("Mar 1 to May 31, 2011", CFG["dashboard"]["initial_period"]),
    "final": ("Sep 1 to Nov 30, 2011", CFG["dashboard"]["final_period"]),
    "full": ("Dec 1, 2010 to Dec 9, 2011", ["2010-12-01", "2011-12-09"]),
}


def build() -> dict:
    con = duckdb.connect(str(DB_PATH), read_only=True)
    out = {"default": "initial", "periods": {}}
    for key, (label, (start, end)) in PERIODS.items():
        rows = [r for r in market_metrics(con, date.fromisoformat(start), date.fromisoformat(end))
                if r["country"] not in NON_COUNTRY]
        out["periods"][key] = {
            "label": label,
            "total_net": round(sum(r["net_sales"] for r in rows), 2),
            "total_invoices": sum(r["sales_invoices"] for r in rows),
            "markets_with_sales": len(rows),
            "markets": [{"country": r["country"], "net_sales": r["net_sales"]} for r in rows[:8]],
        }
    return out


if __name__ == "__main__":
    print(json.dumps(build(), indent=2))
