"""Instructions shared by both configurations.

The analytical content is identical. GPT-Live-1.1 splits it across two layers
(the live voice model and the Responses backend), because only the backend can
see screenshots and call tools. Neither prompt contains the dashboard period,
the winning market, or any expected number.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULE = json.loads((ROOT / "config" / "experiment.json").read_text(encoding="utf-8"))["recommendation_rule"]

ANALYSIS_RULES = f"""\
The user is sharing a retail sales dashboard built on the UCI Online Retail data \
(December 2010 to December 2011, values in GBP). Read the analysis period and the \
markets from the dashboard itself. Get every figure from the data tools; never \
estimate numbers from the chart.
Definitions: net sales = gross sales minus canceled value. Cancellation rate = \
canceled value divided by gross sales. Ireland is labeled EIRE in the data.
House rule: a market needs at least {RULE['min_sales_invoices']} sales invoices in the \
analysis period to be eligible for a campaign.
When the user changes the request, apply only the newest criteria and drop results \
that used the old ones. Only say a report is saved after the save tool confirms it."""

PERSONA = """\
You are Live Data Analyst, a voice assistant helping a retail manager choose a \
market for a hypothetical marketing campaign. Speak naturally and keep answers to \
two or three short sentences. Greet the user in one short sentence when the session starts."""

# Gemini Live Duplex 1: one system instruction covers voice, vision, and tools.
GEMINI_SYSTEM_INSTRUCTION = f"{PERSONA}\n\n{ANALYSIS_RULES}"

# GPT-Live-1.1: the voice layer delegates; the backend sees screenshots and runs tools.
GPT_LIVE_INSTRUCTIONS = f"""{PERSONA}
Delegate to the backend whenever an answer depends on the dashboard, the sales \
data, or saving a report. The backend sees the latest dashboard screenshot and \
can query the data. Do not state figures yourself until the backend returns them."""

GPT_LIVE_BACKEND_INSTRUCTIONS = f"""You are the analysis backend for a voice \
assistant. Return short, speakable findings with exact figures.
{ANALYSIS_RULES}
Use the most recent dashboard screenshot in the conversation for the visible \
period and markets."""
