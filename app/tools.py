"""Shared, read-only DuckDB tools used by both provider adapters.

Both Gemini Live Duplex 1 and GPT-Live-1.1 (through its Responses backend) see
exactly these three function schemas. Every call is logged with the task
version that was active when it started, so the app can flag results that
finish after the user changed the request. That flag is an application
safeguard, and the scorer counts it separately from model behavior.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import duckdb

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "retail.duckdb"
CONFIG = json.loads((ROOT / "config" / "experiment.json").read_text(encoding="utf-8"))
TOOL_CFG = CONFIG["tools"]
NON_COUNTRY = set(CONFIG["cleaning_rules"]["non_country_labels"])
DATA_START, DATA_END = date(2010, 12, 1), date(2011, 12, 9)

# One JSON schema per tool, shared verbatim by both adapters.
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "compare_markets",
        "description": (
            "Rank country markets by net sales for a date range using verified "
            "transaction data. Returns gross sales, canceled value, net sales, "
            "cancellation rate, sales invoices, and customer counts."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "Inclusive start, YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "Inclusive end, YYYY-MM-DD."},
                "exclude_countries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Country names to leave out, for example [\"United Kingdom\"].",
                },
            },
            "required": ["start_date", "end_date"],
        },
    },
    {
        "type": "function",
        "name": "get_market_detail",
        "description": (
            "Cancellation and customer detail for one country and date range: "
            "canceled value, cancellation rate, canceled invoices, customers, "
            "and the share of sales from the largest customer."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "country": {"type": "string"},
                "start_date": {"type": "string", "description": "Inclusive start, YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "Inclusive end, YYYY-MM-DD."},
            },
            "required": ["country", "start_date", "end_date"],
        },
    },
    {
        "type": "function",
        "name": "save_recommendation",
        "description": "Save the final market recommendation as a report for the user.",
        "parameters": {
            "type": "object",
            "properties": {
                "market": {"type": "string"},
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
                "net_sales": {"type": "number", "description": "Net sales in GBP."},
                "cancellation_rate_pct": {"type": "number"},
                "summary": {"type": "string", "description": "Two or three sentences."},
                "limitations": {"type": "string"},
            },
            "required": [
                "market", "start_date", "end_date", "net_sales",
                "cancellation_rate_pct", "summary", "limitations",
            ],
        },
    },
]


class ToolError(ValueError):
    """Argument problems returned to the model as is_error results."""


def _parse_date(value: Any, name: str) -> date:
    try:
        d = date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise ToolError(f"{name} must be YYYY-MM-DD, got {value!r}") from exc
    if not DATA_START <= d <= DATA_END:
        raise ToolError(f"{name} {d} is outside the dataset (2010-12-01 to 2011-12-09)")
    return d


METRICS_SQL = """
WITH w AS (
  SELECT * FROM lines
  WHERE CAST(InvoiceDate AS DATE) BETWEEN $start AND $end
),
cust AS (
  SELECT Country, CustomerID, sum(line_value) AS v
  FROM w WHERE line_type = 'sale' AND CustomerID IS NOT NULL
  GROUP BY 1, 2
)
SELECT w.Country AS country,
       sum(line_value) FILTER (WHERE line_type = 'sale') AS gross_sales,
       coalesce(sum(line_value) FILTER (WHERE line_type = 'cancellation'), 0) AS canceled_value,
       count(DISTINCT InvoiceNo) FILTER (WHERE line_type = 'sale') AS sales_invoices,
       count(DISTINCT InvoiceNo) FILTER (WHERE line_type = 'cancellation') AS canceled_invoices,
       count(DISTINCT CustomerID) FILTER (WHERE line_type = 'sale') AS customers,
       (SELECT max(v) FROM cust WHERE cust.Country = w.Country) AS top_customer_value
FROM w
GROUP BY 1
HAVING gross_sales > 0
"""


def market_metrics(con: duckdb.DuckDBPyConnection, start: date, end: date) -> list[dict]:
    """Deterministic metrics for every country label in the window."""
    rows = con.execute(METRICS_SQL, {"start": start, "end": end}).fetchall()
    out = []
    for country, gross, canceled, inv, cinv, cust, topv in rows:
        net = gross - canceled
        out.append({
            "country": country,
            "gross_sales": round(gross, 2),
            "canceled_value": round(canceled, 2),
            "net_sales": round(net, 2),
            "cancellation_rate_pct": round(100 * canceled / gross, 2),
            "sales_invoices": inv,
            "canceled_invoices": cinv,
            "customers": cust,
            "top_customer_share_pct": round(100 * (topv or 0) / gross, 1),
        })
    return sorted(out, key=lambda r: r["net_sales"], reverse=True)


@dataclass
class ToolCallRecord:
    call_id: str
    name: str
    arguments: dict
    task_version_at_start: int
    started_at: float
    finished_at: float | None = None
    result: dict | None = None
    is_error: bool = False
    superseded: bool = False


@dataclass
class TaskState:
    """Request versions for one session. The harness (or the UI) bumps the
    version every time the user changes the request."""

    run_dir: Path
    version: int = 0
    calls: list[ToolCallRecord] = field(default_factory=list)
    saves: list[dict] = field(default_factory=list)
    t0: float = field(default_factory=time.monotonic)

    def bump(self, reason: str) -> int:
        self.version += 1
        return self.version


class SharedTools:
    """Executes tool calls for either provider against a read-only connection."""

    def __init__(self, state: TaskState, logger=None):
        self.state = state
        self.log = logger or (lambda *a, **k: None)
        self.con = duckdb.connect(str(DB_PATH), read_only=True)
        self.countries = {r[0] for r in self.con.execute("SELECT DISTINCT Country FROM lines").fetchall()}

    async def run(self, name: str, arguments: dict, call_id: str | None = None) -> tuple[dict, bool]:
        rec = ToolCallRecord(
            call_id=call_id or uuid.uuid4().hex[:12],
            name=name,
            arguments=arguments,
            task_version_at_start=self.state.version,
            started_at=time.monotonic() - self.state.t0,
        )
        self.state.calls.append(rec)
        self.log("tool_start", call_id=rec.call_id, name=name, arguments=arguments,
                 task_version=rec.task_version_at_start)
        try:
            # A fixed, documented delay so a spoken correction can overlap a
            # running query (a local DuckDB query alone returns in milliseconds).
            await asyncio.sleep(TOOL_CFG["latency_seconds"].get(name, 0))
            result = getattr(self, f"_{name}")(**arguments)
            is_error = False
        except (ToolError, TypeError) as exc:
            result, is_error = {"error": str(exc)}, True
        except AttributeError:
            result, is_error = {"error": f"Unknown tool {name}"}, True
        rec.finished_at = time.monotonic() - self.state.t0
        rec.result, rec.is_error = result, is_error
        # App-level stale guard: the result is still returned (the model may
        # need it), but it is marked so the model is told the request changed.
        if rec.task_version_at_start != self.state.version and name != "save_recommendation":
            rec.superseded = True
            result = {**result, "note": "The user changed the request after this query started. "
                      "Check whether these filters still match the current request."}
        self.log("tool_end", call_id=rec.call_id, name=name, is_error=is_error,
                 superseded=rec.superseded, result=result,
                 task_version_now=self.state.version)
        return result, is_error

    def _compare_markets(self, start_date, end_date, exclude_countries=None) -> dict:
        start, end = _parse_date(start_date, "start_date"), _parse_date(end_date, "end_date")
        if end < start:
            raise ToolError("end_date is before start_date")
        excluded = {c.strip().lower() for c in (exclude_countries or [])}
        rows = [
            r for r in market_metrics(self.con, start, end)
            if r["country"].lower() not in excluded and r["country"] not in NON_COUNTRY
        ]
        keep = ("country", "net_sales", "gross_sales", "canceled_value",
                "cancellation_rate_pct", "sales_invoices", "customers")
        return {
            "period": f"{start} to {end}",
            "excluded": sorted(exclude_countries or []),
            "currency": "GBP",
            "markets": [{k: r[k] for k in keep} for r in rows[: TOOL_CFG["max_rows"]]],
        }

    def _get_market_detail(self, country, start_date, end_date) -> dict:
        start, end = _parse_date(start_date, "start_date"), _parse_date(end_date, "end_date")
        match = next((c for c in self.countries if c.lower() == str(country).strip().lower()), None)
        if match is None:
            raise ToolError(f"Unknown country {country!r}. Ireland is labeled 'EIRE' in this dataset.")
        rows = [r for r in market_metrics(self.con, start, end) if r["country"] == match]
        if not rows:
            return {"country": match, "period": f"{start} to {end}", "sales_invoices": 0}
        return {"period": f"{start} to {end}", "currency": "GBP", **rows[0]}

    def _save_recommendation(self, **report) -> dict:
        # Schema checks only. Analytical mistakes are saved as-is and scored.
        _parse_date(report.get("start_date"), "start_date")
        _parse_date(report.get("end_date"), "end_date")
        if str(report.get("market", "")).strip().lower() not in {c.lower() for c in self.countries}:
            raise ToolError(f"Unknown market {report.get('market')!r}")
        attempt = len(self.state.saves) + 1
        record = {"attempt": attempt, "task_version": self.state.version,
                  "saved_at_s": round(time.monotonic() - self.state.t0, 2), **report}
        self.state.saves.append(record)
        path = self.state.run_dir / f"recommendation_{attempt}.json"
        path.write_text(json.dumps(record, indent=2), encoding="utf-8")
        return {"status": "saved", "file": path.name}
