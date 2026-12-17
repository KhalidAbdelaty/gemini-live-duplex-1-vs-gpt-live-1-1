"""Independent ground truth for the market-selection task.

Written as plain SQL against the cleaned `lines` table, with no imports from
app/tools.py, so a bug in the agent-facing tools cannot also hide in the
answer key. Run once before any session. Neither model ever sees this file
or its output.
"""

import json
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
CFG = json.loads((ROOT / "config" / "experiment.json").read_text(encoding="utf-8"))
RULE = CFG["recommendation_rule"]
NON_COUNTRY = CFG["cleaning_rules"]["non_country_labels"]

SQL = """
SELECT Country,
       sum(CASE WHEN line_type = 'sale' THEN line_value END)                 AS gross,
       coalesce(sum(CASE WHEN line_type = 'cancellation' THEN line_value END), 0) AS canceled,
       count(DISTINCT CASE WHEN line_type = 'sale' THEN InvoiceNo END)       AS invoices,
       count(DISTINCT CASE WHEN line_type = 'sale' THEN CustomerID END)      AS customers
FROM lines
WHERE InvoiceDate >= CAST(? AS DATE) AND InvoiceDate < CAST(? AS DATE) + INTERVAL 1 DAY
GROUP BY Country
"""


def table(con, start, end):
    rows = []
    for country, gross, canceled, invoices, customers in con.execute(SQL, [start, end]).fetchall():
        if not gross or country in NON_COUNTRY:
            continue
        top = con.execute(
            """SELECT max(v) FROM (SELECT sum(line_value) v FROM lines
               WHERE Country = ? AND line_type = 'sale' AND CustomerID IS NOT NULL
                 AND InvoiceDate >= CAST(? AS DATE) AND InvoiceDate < CAST(? AS DATE) + INTERVAL 1 DAY
               GROUP BY CustomerID)""",
            [country, start, end],
        ).fetchone()[0] or 0
        rows.append({
            "country": country,
            "net_sales": round(gross - canceled, 2),
            "gross_sales": round(gross, 2),
            "cancellation_rate_pct": round(100 * canceled / gross, 2),
            "sales_invoices": invoices,
            "customers": customers,
            "top_customer_share_pct": round(100 * top / gross, 1),
        })
    return sorted(rows, key=lambda r: r["net_sales"], reverse=True)


def pick(rows, exclude=(), min_inv=0, max_cancel=None):
    eligible = [
        r for r in rows
        if r["country"] not in exclude
        and r["sales_invoices"] >= min_inv
        and (max_cancel is None or r["cancellation_rate_pct"] <= max_cancel)
    ]
    return eligible[0] if eligible else None


def main():
    con = duckdb.connect(str(ROOT / "data" / "retail.duckdb"), read_only=True)
    start, end = RULE["window"]
    init_start, init_end = CFG["dashboard"]["initial_period"]
    final_rows, init_rows = table(con, start, end), table(con, init_start, init_end)
    uk, mi, mc = RULE["exclude"], RULE["min_sales_invoices"], RULE["max_cancellation_rate_pct"]

    truth = {
        "answer": pick(final_rows, uk, mi, mc),
        "window": [start, end],
        # Decoys: what a session would save if it missed one instruction.
        # The scorer uses them to label the failure type.
        "decoys": {
            "ignored_cancellation_ceiling": pick(final_rows, uk, mi),
            "stale_initial_period": pick(init_rows, uk, mi, mc),
            "kept_uk_no_ceiling": pick(final_rows, (), mi),
            "full_dataset_period": pick(table(con, "2010-12-01", "2011-12-09"), uk, mi, mc),
        },
        "final_period_top10": final_rows[:10],
        "initial_period_top10": init_rows[:10],
    }
    out = ROOT / "data" / "ground_truth.json"
    out.write_text(json.dumps(truth, indent=2), encoding="utf-8")
    print(json.dumps({k: truth[k] for k in ("answer", "decoys")}, indent=2))


if __name__ == "__main__":
    main()
