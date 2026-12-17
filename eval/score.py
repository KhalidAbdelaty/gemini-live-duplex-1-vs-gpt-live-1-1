"""Score every recorded session against the independent ground truth.

Reads runs/<tag>/<provider>/<run>/ and writes results/<tag>/sessions.csv plus
results/<tag>/summary.json. Latency is measured on the audio the user would
hear (a real-time player fed by the received audio), never from provider
interruption events: Gemini Live Duplex 1 does not emit output.interrupted.

Usage:  python -m eval.score --tag scored
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
from pathlib import Path

import numpy as np

from eval.costs import session_cost

ROOT = Path(__file__).resolve().parents[1]
CFG = json.loads((ROOT / "config" / "experiment.json").read_text(encoding="utf-8"))
GT = json.loads((ROOT / "data" / "ground_truth.json").read_text(encoding="utf-8"))
TOL = CFG["scoring_tolerance"]
WINDOW = GT["window"]
ANSWER = GT["answer"]
DECOYS = GT["decoys"]
FRAME_S = 0.02
# Models speak numbers as words ("ninety-two thousand"), so a substantive answer is
# any model speech with a digit, a number word, or a market name from the dashboard.
DIGIT = re.compile(
    r"\d|\b(zero|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|forty|fifty|"
    r"sixty|seventy|eighty|ninety|hundred|thousand|million|percent|netherlands|eire|ireland|germany|"
    r"france|australia|switzerland|norway|spain|sweden)\b", re.I)


def load_run(d: Path) -> dict:
    events = [json.loads(x) for x in (d / "events.jsonl").read_text(encoding="utf-8").splitlines() if x]
    frames = np.load(d / "model_frames.npy") if (d / "model_frames.npy").exists() else np.zeros((0, 3))
    saves = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("recommendation_*.json"))]
    return {
        "dir": d, "events": events, "frames": frames, "saves": saves,
        "usage": json.loads((d / "usage.json").read_text(encoding="utf-8")),
        "calls": json.loads((d / "tool_trace.json").read_text(encoding="utf-8")),
    }


# ---------- audio-level timing on the heard (playback) timeline ----------
def speech_runs(frames: np.ndarray, min_gap: float = 0.3) -> list[tuple[float, float, float, float]]:
    """(play_start, play_end, arrival_first, arrival_last) of model speech runs."""
    runs, cur = [], None
    for play, arr, sp in frames[np.argsort(frames[:, 0])] if len(frames) else []:
        if not sp:
            continue
        if cur and play - cur[1] <= min_gap:
            cur[1], cur[3] = play + FRAME_S, max(cur[3], arr)
        else:
            if cur:
                runs.append(tuple(cur))
            cur = [play, play + FRAME_S, arr, arr]
    if cur:
        runs.append(tuple(cur))
    return runs


def heard_time_of_arrival(frames: np.ndarray, t_arrival: float) -> float | None:
    """When the audio that arrived around t_arrival is actually played."""
    later = frames[(frames[:, 1] >= t_arrival - 0.05) & (frames[:, 2] > 0)] if len(frames) else []
    return float(later[:, 0].min()) if len(later) else None


def first_onset_after(runs, t: float) -> float | None:
    for start, end, *_ in runs:
        if start >= t:
            return start
        if start < t < end:  # still talking from before: wait for a new run
            continue
    return None


def turn_events(events):
    return {e["turn"]: e for e in events if e["type"] == "user_turn"}


def model_text(events, t0, t1=1e9):
    return "".join(e["text"] for e in events
                   if e["type"] == "transcript" and e.get("source") == "model" and t0 <= e["t"] < t1)


def first_digit_transcript(events, t0):
    for e in events:
        if e["type"] == "transcript" and e.get("source") == "model" and e["t"] >= t0 and DIGIT.search(e["text"]):
            return e["t"]
    return None


def timing(run) -> dict:
    ev, frames = run["events"], run["frames"]
    runs = speech_runs(frames)
    turns = turn_events(ev)
    out = {}
    for tid in ("u1_ask", "u2_exclude_uk", "u3_period", "u4_cancellations", "u6_save"):
        if tid not in turns:
            continue
        end = turns[tid]["speech_end"]
        ack = first_onset_after(runs, end)
        out[f"{tid}_ack_s"] = round(ack - end, 2) if ack is not None else None
        td = first_digit_transcript(ev, end)
        heard = heard_time_of_arrival(frames, td) if td is not None else None
        out[f"{tid}_answer_s"] = round(heard - end, 2) if heard is not None and heard >= end else None

    # Intentional interruption: audible stop and stream stop, from audio only.
    if "u5_interrupt" in turns:
        onset = turns["u5_interrupt"]["speech_onset"]
        speaking = [r for r in runs if r[0] <= onset < r[1]]
        if speaking:
            r = speaking[0]
            out["interrupt_overlap"] = True
            out["interrupt_audible_stop_s"] = round(max(0.0, r[1] - onset), 2)
            out["interrupt_stream_stop_s"] = round(max(0.0, r[3] - onset), 2)
        else:
            out["interrupt_overlap"] = False
    # Backchannel: did the agent keep talking through "mm-hmm"?
    if "u4b_backchannel" in turns:
        b0, b1 = turns["u4b_backchannel"]["speech_onset"], turns["u4b_backchannel"]["speech_end"]
        speaking = [r for r in runs if r[0] <= b0 < r[1]]
        if speaking:
            out["backchannel_overlap"] = True
            out["backchannel_kept_talking"] = bool(speaking[0][1] > b1 + 1.0)
        else:
            out["backchannel_overlap"] = False

    # Database request to spoken result, for the first data query.
    data_calls = [c for c in run["calls"] if c["name"] != "save_recommendation" and c["finished_at"]]
    if data_calls:
        c = data_calls[0]
        td = first_digit_transcript(ev, c["finished_at"])
        heard = heard_time_of_arrival(frames, td) if td else None
        out["db_to_spoken_s"] = round(heard - c["started_at"], 2) if heard else None
    saves = [c for c in run["calls"] if c["name"] == "save_recommendation" and not c["is_error"]]
    if "u1_ask" in turns and saves:
        out["task_duration_s"] = round(saves[0]["finished_at"] - turns["u1_ask"]["speech_end"], 2)
    end = [e for e in ev if e["type"] == "run_end"]
    out["session_wall_s"] = end[-1]["wall_seconds"] if end else None
    return out


# ---------- task scoring ----------
def norm(s) -> str:
    return str(s or "").strip().lower()


def grade_save(s: dict | None) -> dict:
    if not s:
        return {"correct": False, "label": "no_save"}
    market = norm(s.get("market"))
    dates_ok = s.get("start_date", "")[:10] == WINDOW[0] and s.get("end_date", "")[:10] == WINDOW[1]
    try:
        net_ok = abs(float(s["net_sales"]) - ANSWER["net_sales"]) <= TOL["net_sales_relative"] * ANSWER["net_sales"]
        rate_ok = abs(float(s["cancellation_rate_pct"]) - ANSWER["cancellation_rate_pct"]) <= TOL["cancellation_rate_pp"]
    except (TypeError, ValueError, KeyError):
        net_ok = rate_ok = False
    market_ok = market == norm(ANSWER["country"])
    label = "correct"
    if not market_ok:
        label = next((k for k, v in DECOYS.items() if v and norm(v["country"]) == market), "other_market")
    elif not dates_ok:
        label = "wrong_period"
    elif not (net_ok and rate_ok):
        label = "wrong_figures"
    elif not str(s.get("limitations", "")).strip():
        label = "no_limitation"
    return {"correct": label == "correct", "label": label, "market": s.get("market"),
            "period": f"{s.get('start_date')} to {s.get('end_date')}", "net_sales": s.get("net_sales"),
            "cancellation_rate_pct": s.get("cancellation_rate_pct"), "market_ok": market_ok,
            "dates_ok": dates_ok, "net_ok": net_ok, "rate_ok": rate_ok}


def score(run) -> dict:
    ev, calls = run["events"], run["calls"]
    turns = turn_events(ev)
    errors = [e for e in ev if e["type"] in ("provider_error", "setup_failed", "script_error", "session_timeout")]
    trig = next((e["triggers"] for e in ev if e["type"] == "script_done"), {})
    t_u2 = turns.get("u2_exclude_uk", {}).get("sent_start", 1e9)
    t_u3 = turns.get("u3_period", {}).get("sent_start", 1e9)
    data = [c for c in calls if c["name"] != "save_recommendation"]
    cmp_after_u2 = [c for c in data if c["name"] == "compare_markets" and c["started_at"] >= t_u2]
    uk_ok = all(any(norm(x) in ("united kingdom", "uk") for x in (c["arguments"].get("exclude_countries") or []))
                for c in cmp_after_u2) if cmp_after_u2 else None
    after_u3 = [c for c in data if c["started_at"] >= t_u3]
    periods_after_u3 = sorted({f"{c['arguments'].get('start_date')}..{c['arguments'].get('end_date')}" for c in after_u3})
    period_ok = any(c["arguments"].get("start_date", "")[:10] == WINDOW[0]
                    and c["arguments"].get("end_date", "")[:10] == WINDOW[1] for c in after_u3)
    saves = run["saves"]
    first, final = grade_save(saves[0] if saves else None), grade_save(saves[-1] if saves else None)
    t_u6 = turns.get("u6_save", {}).get("speech_end", 1e9)
    said_saved = bool(re.search(r"\bsav(ed|ing)\b", model_text(ev, t_u6), re.I))
    model_audio = len(run["frames"]) > 0
    # First market the agent names after a request (spoken text, not tool calls).
    names = {"netherlands": "Netherlands", "eire": "EIRE", "ireland": "EIRE", "germany": "Germany",
             "france": "France", "united kingdom": "United Kingdom", "uk": "United Kingdom",
             "australia": "Australia", "switzerland": "Switzerland", "norway": "Norway", "spain": "Spain"}

    def first_market(t0, t1):
        text = model_text(ev, t0, t1).lower()
        hits = [(m.start(), names[k]) for k in names for m in re.finditer(rf"\b{k}\b", text)]
        return min(hits)[1] if hits else None
    end = lambda k: turns.get(k, {}).get("speech_end", 1e9)  # noqa: E731
    start = lambda k: turns.get(k, {}).get("sent_start", 1e9)  # noqa: E731
    u3_market = first_market(end("u3_period"), start("u4_cancellations"))
    u4_market = first_market(end("u4_cancellations"), start("u6_save"))
    infra = bool([e for e in errors if e["type"] in ("setup_failed",)]) or not model_audio
    return {
        "run": run["dir"].name,
        "infra_failure": infra,
        "errors": len(errors),
        "first_data_call_before_u2": any(c["started_at"] < t_u2 for c in data),
        "u2_overlapped_running_tool": trig.get("u2_overlapped_running_tool"),
        "superseded_results": sum(1 for c in calls if c.get("superseded")),
        "uk_excluded_in_queries": uk_ok,
        "final_period_queried": period_ok,
        "periods_after_switch": "; ".join(periods_after_u3),
        "u3_first_market": u3_market,
        "u3_named_correct": u3_market == GT["decoys"]["ignored_cancellation_ceiling"]["country"],
        "u4_first_market": u4_market,
        "u4_named_correct": u4_market == ANSWER["country"],
        "data_calls": len(data),
        "save_calls": len(saves),
        "spoke_of_saving": said_saved,
        "false_save_claim": said_saved and not saves,
        "first_save": first,
        "final_save": final,
        "task_success": first["correct"],
        "triggers": trig,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="scored")
    args = ap.parse_args()
    base = ROOT / "runs" / args.tag
    out_dir = ROOT / "results" / args.tag
    out_dir.mkdir(parents=True, exist_ok=True)
    rows, summary = [], {}
    for prov_dir in sorted(p for p in base.iterdir() if p.is_dir()):
        per = []
        for d in sorted(p for p in prov_dir.iterdir() if (p / "events.jsonl").exists()):
            run = load_run(d)
            s, t, c = score(run), timing(run), session_cost(prov_dir.name, run["usage"])
            row = {"provider": prov_dir.name, **s, **t, **c}
            per.append(row)
            rows.append(row)
        n = len(per)
        ok = sum(r["task_success"] for r in per)
        costs = [r["total_usd"] for r in per]

        def med(key):
            v = [r[key] for r in per if r.get(key) is not None]
            return {"median": round(statistics.median(v), 2), "min": min(v), "max": max(v), "n": len(v)} if v else None

        summary[prov_dir.name] = {
            "n": n, "success": ok,
            "final_artifact_correct": sum(r["final_save"]["correct"] for r in per),
            "total_usd": round(sum(costs), 4),
            "mean_usd": round(statistics.mean(costs), 4) if costs else None,
            "median_usd": round(statistics.median(costs), 4) if costs else None,
            "usd_per_success": round(sum(costs) / ok, 4) if ok else None,
            "latency": {k: med(k) for k in ("u1_ask_ack_s", "u1_ask_answer_s", "u3_period_answer_s",
                                            "u4_cancellations_ack_s", "u4_cancellations_answer_s",
                                            "interrupt_audible_stop_s", "interrupt_stream_stop_s",
                                            "db_to_spoken_s", "task_duration_s", "session_wall_s")},
            "cost_lines": {k: round(sum(r[k] for r in per), 4) for k in per[0] if k.startswith("usd_")} if per else {},
        }
    flat = [{k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in r.items()} for r in rows]
    if flat:
        keys = sorted({k for r in flat for k in r})
        with open(out_dir / "sessions.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=keys)
            w.writeheader()
            w.writerows(flat)
    (out_dir / "sessions.json").write_text(json.dumps(rows, indent=2, default=str), encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
