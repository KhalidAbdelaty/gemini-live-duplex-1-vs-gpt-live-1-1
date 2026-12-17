"""Build the Live Data Analyst DuckDB database from the UCI Online Retail workbook.

Source: Chen, D. (2015). Online Retail. UCI Machine Learning Repository.
https://doi.org/10.24432/C5BW33 (CC BY 4.0)

The cleaning rules below are pre-registered in config/experiment.json and were
frozen before any model session ran. Cancellations are kept, because the task
asks the agent to weigh them against sales.
"""

import json
import sys
import zipfile
from pathlib import Path

import duckdb
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
DB_PATH = ROOT / "data" / "retail.duckdb"
CONFIG = json.loads((ROOT / "config" / "experiment.json").read_text(encoding="utf-8"))
RULES = CONFIG["cleaning_rules"]


def load_workbook() -> pd.DataFrame:
    xlsx = RAW / "Online Retail.xlsx"
    if not xlsx.exists():
        with zipfile.ZipFile(RAW / "online_retail.zip") as zf:
            zf.extractall(RAW)
    # Keep InvoiceNo and StockCode as text so the C and A prefixes survive.
    return pd.read_excel(
        xlsx,
        dtype={"InvoiceNo": str, "StockCode": str, "Description": str, "Country": str},
    )


def profile(con: duckdb.DuckDBPyConnection) -> dict:
    """Counts reported in the article. Computed on the raw table."""
    q = lambda sql: con.execute(sql).fetchone()[0]  # noqa: E731
    return {
        "rows": q("SELECT count(*) FROM raw"),
        "missing_customer_id": q("SELECT count(*) FROM raw WHERE CustomerID IS NULL"),
        "cancellation_rows_C": q("SELECT count(*) FROM raw WHERE InvoiceNo LIKE 'C%'"),
        "negative_qty_without_C": q(
            "SELECT count(*) FROM raw WHERE Quantity < 0 AND InvoiceNo NOT LIKE 'C%'"
        ),
        "zero_price_rows": q("SELECT count(*) FROM raw WHERE UnitPrice = 0"),
        "negative_price_rows": q("SELECT count(*) FROM raw WHERE UnitPrice < 0"),
        "exact_duplicate_rows": q(
            "SELECT count(*) - (SELECT count(*) FROM (SELECT DISTINCT * FROM raw)) FROM raw"
        ),
        "admin_stockcode_rows": con.execute(
            "SELECT count(*) FROM raw WHERE StockCode IN (SELECT UNNEST(?::VARCHAR[]))",
            [RULES["admin_stockcodes"]],
        ).fetchone()[0],
        "rows_sep_to_nov_2011": q(
            "SELECT count(*) FROM raw WHERE InvoiceDate >= '2011-09-01' AND InvoiceDate < '2011-12-01'"
        ),
        "min_date": str(q("SELECT min(InvoiceDate) FROM raw")),
        "max_date": str(q("SELECT max(InvoiceDate) FROM raw")),
        "country_labels": q("SELECT count(DISTINCT Country) FROM raw"),
    }


def main() -> None:
    df = load_workbook()
    if DB_PATH.exists():
        DB_PATH.unlink()
    con = duckdb.connect(str(DB_PATH))
    con.register("df", df)
    con.execute(
        """
        CREATE TABLE raw AS
        SELECT CAST(InvoiceNo AS VARCHAR) AS InvoiceNo,
               CAST(StockCode AS VARCHAR) AS StockCode,
               Description,
               CAST(Quantity AS BIGINT) AS Quantity,
               CAST(InvoiceDate AS TIMESTAMP) AS InvoiceDate,
               CAST(UnitPrice AS DOUBLE) AS UnitPrice,
               CAST(CustomerID AS BIGINT) AS CustomerID,
               Country
        FROM df
        """
    )
    stats = profile(con)

    # Rule set, applied in order (see config/experiment.json for the rationale):
    # 1 drop exact duplicates, 2 drop admin stock codes and bad-debt "A" invoices,
    # 3 drop non-positive prices, 4 label each line as sale, cancellation or
    # stock adjustment (negative quantity without a C prefix), 5 keep rows with
    # missing CustomerID (they are real transactions).
    con.execute(
        """
        CREATE TABLE lines AS
        WITH dedup AS (SELECT DISTINCT * FROM raw)
        SELECT *,
               CASE
                 WHEN InvoiceNo LIKE 'C%' THEN 'cancellation'
                 WHEN Quantity > 0 THEN 'sale'
                 ELSE 'adjustment'
               END AS line_type,
               abs(Quantity) * UnitPrice AS line_value
        FROM dedup
        WHERE StockCode NOT IN (SELECT UNNEST(?::VARCHAR[]))
          AND InvoiceNo NOT LIKE 'A%'
          AND UnitPrice > 0
        """,
        [RULES["admin_stockcodes"]],
    )
    con.execute("DELETE FROM lines WHERE line_type = 'adjustment'")
    stats["clean_rows"] = con.execute("SELECT count(*) FROM lines").fetchone()[0]
    stats["clean_sale_rows"] = con.execute(
        "SELECT count(*) FROM lines WHERE line_type = 'sale'"
    ).fetchone()[0]
    stats["clean_cancellation_rows"] = con.execute(
        "SELECT count(*) FROM lines WHERE line_type = 'cancellation'"
    ).fetchone()[0]
    con.execute("DROP TABLE raw")
    con.close()

    out = ROOT / "data" / "profile.json"
    out.write_text(json.dumps(stats, indent=2), encoding="utf-8")
    json.dump(stats, sys.stdout, indent=2)


if __name__ == "__main__":
    main()
