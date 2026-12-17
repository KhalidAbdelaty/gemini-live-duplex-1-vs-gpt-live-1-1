"""Line-item cost from raw usage, at published Paid/Standard rates (checked Dec 17, 2026).

These are formula estimates from logged usage, not provider invoices.
Sources:
  Gemini Live Duplex 1: https://aistudio.google.com/docs/models/gemini-live-duplex-1
  GPT-Live-1.1:         https://developers.openai.com/api/docs/models/gpt-live-1.1
  gpt-6-luna backend:   https://developers.openai.com/api/docs/models/gpt-6-luna
"""

from __future__ import annotations

PRICES = {
    "gemini": {
        "audio_per_min": 0.09,            # audio-only seconds
        "audio_video_per_min": 0.105,     # seconds with an active 1 FPS frame
        "thinking_input_per_m": 1.50,
        "thinking_cached_per_m": 0.075,   # implicit caching, thinking input only
        "thinking_output_per_m": 7.50,    # includes thoughts and function calls
    },
    "openai": {
        "active_per_min": 0.05,
        "standby_per_min": 0.02,          # WebRTC only; this harness uses WebSocket
        "backend": {                      # gpt-6-luna, short context, Standard
            "input_per_m": 0.10,
            "cached_per_m": 0.01,
            "cache_write_per_m": 0.125,
            "output_per_m": 0.50,         # includes reasoning tokens
        },
    },
}


def gemini_cost(usage: dict) -> dict:
    p = PRICES["gemini"]
    audio_s = usage.get("total_audio_seconds", 0) or 0
    av_s = usage.get("total_audio_video_seconds", 0) or 0
    inp = usage.get("total_input_tokens", 0) or 0
    cached = usage.get("total_cached_tokens", 0) or 0
    out = (usage.get("total_output_tokens", 0) or 0) + (usage.get("total_thought_tokens", 0) or 0)
    lines = {
        "usd_audio": audio_s / 60 * p["audio_per_min"],
        "usd_audio_video": av_s / 60 * p["audio_video_per_min"],
        "usd_thinking_input": (inp - cached) / 1e6 * p["thinking_input_per_m"],
        "usd_thinking_cached": cached / 1e6 * p["thinking_cached_per_m"],
        "usd_thinking_output": out / 1e6 * p["thinking_output_per_m"],
        "usd_standby": 0.0,  # Duplex standby is "coming soon" (not billable on Dec 17, 2026)
        "usd_backend": 0.0,
    }
    return {
        "billed_seconds": audio_s + av_s, "video_seconds": av_s,
        "thinking_input_tokens": inp, "thinking_cached_tokens": cached, "thinking_output_tokens": out,
        **{k: round(v, 5) for k, v in lines.items()},
        "total_usd": round(sum(lines.values()), 5),
    }


def openai_cost(summary: dict) -> dict:
    p = PRICES["openai"]
    usage = summary.get("usage") or {}
    seconds = usage.get("seconds", 0) or 0
    standby = usage.get("standby_seconds", 0) or 0
    b = p["backend"]
    inp = cached = cwrite = out = 0
    for r in summary.get("backend_usage", []):
        u = r["usage"]
        details = u.get("input_tokens_details") or {}
        inp += u.get("input_tokens", 0)
        cached += details.get("cached_tokens", 0) or 0
        cwrite += details.get("cache_write_tokens", 0) or 0
        out += u.get("output_tokens", 0)
    lines = {
        "usd_audio": (seconds - standby) / 60 * p["active_per_min"],
        "usd_audio_video": 0.0,
        "usd_standby": standby / 60 * p["standby_per_min"],
        "usd_backend": ((inp - cached - cwrite) * b["input_per_m"] + cached * b["cached_per_m"]
                        + cwrite * b["cache_write_per_m"] + out * b["output_per_m"]) / 1e6,
        "usd_thinking_input": 0.0, "usd_thinking_cached": 0.0, "usd_thinking_output": 0.0,
    }
    return {
        "billed_seconds": seconds, "video_seconds": 0,
        "backend_input_tokens": inp, "backend_cached_tokens": cached, "backend_output_tokens": out,
        "backend_responses": len(summary.get("backend_usage", [])),
        **{k: round(v, 5) for k, v in lines.items()},
        "total_usd": round(sum(lines.values()), 5),
    }


def session_cost(provider: str, summary: dict) -> dict:
    if provider == "gemini":
        return gemini_cost(summary.get("usage") or {})
    return openai_cost(summary)
