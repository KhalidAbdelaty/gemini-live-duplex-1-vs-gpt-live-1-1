"""Reproducible evaluation runner for the Live Data Analyst task.

One session = one continuous six-stage conversation. The runner plays the user:
it streams the scripted WAV turns in real time (silence in between), streams the
dashboard as 1 FPS screen frames, and fires each turn off what the agent
actually does (tool calls, heard speech), not off fixed clocks.

Usage:
    python -m eval.runner --provider gemini --tag scored --runs 5
    python -m eval.runner --provider openai --tag scored --runs 5
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import time
import wave
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(os.getenv("ENV_FILE", ROOT / ".env"))

from app.providers.gemini_duplex import GeminiDuplexAdapter  # noqa: E402
from app.providers.gpt_live import GptLiveAdapter  # noqa: E402
from app.tools import SharedTools, TaskState  # noqa: E402

SCENARIO = json.loads((ROOT / "eval" / "scenario.json").read_text(encoding="utf-8"))
FRAMES = {k: (ROOT / "eval" / "frames" / f"{k}.jpg").read_bytes() for k in ("initial", "final")}
CHUNK_S = 0.1          # 100 ms audio chunks, sent at real-time pace
SPEECH_RMS = 400       # int16 RMS above this counts as model speech (about -38 dBFS)
FRAME_S = 0.02         # analysis frame for the playback timeline
MAX_SESSION_S = 420
# A reply counts as an answer once the agent has said a number or a market name.
SUBSTANTIVE = re.compile(
    r"\d|\b(zero|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|forty|fifty|"
    r"sixty|seventy|eighty|ninety|hundred|thousand|million|percent|netherlands|eire|ireland|germany|"
    r"france|australia|switzerland|norway|spain|sweden)\b", re.I)


def load_turn(turn_id: str, rate: int) -> tuple[bytes, float, float]:
    """PCM bytes plus speech onset/offset (s) inside the clip."""
    with wave.open(str(ROOT / "eval" / "audio" / f"{turn_id}_{rate // 1000}k.wav"), "rb") as w:
        pcm = w.readframes(w.getnframes())
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    hop = int(rate * FRAME_S)
    rms = np.sqrt([np.mean(x[i:i + hop] ** 2) for i in range(0, len(x) - hop, hop)] or [0])
    voiced = np.where(rms > 300)[0]
    onset = voiced[0] * FRAME_S if len(voiced) else 0.0
    offset = (voiced[-1] + 1) * FRAME_S if len(voiced) else len(x) / rate
    return pcm, onset, offset


class Session:
    def __init__(self, provider: str, run_dir: Path):
        self.provider, self.run_dir = provider, run_dir
        run_dir.mkdir(parents=True, exist_ok=True)
        self.t0 = time.monotonic()
        self.state = TaskState(run_dir=run_dir, t0=self.t0)
        self.events: list[dict] = []
        self.tools = SharedTools(self.state, logger=self.log)
        cls = GeminiDuplexAdapter if provider == "gemini" else GptLiveAdapter
        self.adapter = cls(emit=self.on_event, run_tool=self.tools.run)
        self.rate = self.adapter.input_rate
        self.out_rate = self.adapter.output_rate
        self.turns = {t["id"]: load_turn(t["id"], self.rate) for t in SCENARIO["turns"]}
        self.user_queue: list[tuple[str, bytes]] = []
        self.user_spans: dict[str, dict] = {}
        self.screen = "initial"
        self.play_cursor = 0.0
        self.model_frames: list[tuple[float, float, bool]] = []  # (play_t, arrival_t, speech)
        self.model_pcm: list[tuple[float, bytes]] = []
        self.transcripts: list[dict] = []
        self.stop = asyncio.Event()

    # ---------- logging ----------
    def now(self) -> float:
        return time.monotonic() - self.t0

    def log(self, etype: str, **data) -> None:
        e = {"t": round(self.now(), 3), "type": etype, **data}
        self.events.append(e)
        with open(self.run_dir / "events.live.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(e, default=str) + "\n")

    def on_event(self, etype: str, **data) -> None:
        t = self.now()
        if etype == "model_audio":
            pcm = data["pcm"]
            dur = len(pcm) / 2 / self.out_rate
            start = max(t, self.play_cursor)  # a real-time player with no client flushing
            self.play_cursor = start + dur
            self.model_pcm.append((start, pcm))
            x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
            hop = int(self.out_rate * FRAME_S)
            for i in range(0, max(len(x) - hop + 1, 1), hop):
                seg = x[i:i + hop]
                speech = bool(len(seg)) and float(np.sqrt(np.mean(seg ** 2))) > SPEECH_RMS
                self.model_frames.append((start + i / self.out_rate, t, speech))
            return
        if etype == "transcript":
            self.transcripts.append({"t": round(t, 3), **data})
        self.log(etype, **data)

    # ---------- what the user has heard ----------
    def heard_speech_since(self, since: float) -> float:
        now = self.now()
        return sum(FRAME_S for p, _, s in self.model_frames if s and since <= p <= now)

    def last_heard_speech(self) -> float | None:
        now = self.now()
        ts = [p for p, _, s in self.model_frames if s and p <= now]
        return ts[-1] if ts else None

    def speech_queued_after_now(self) -> bool:
        now = self.now()
        return any(s and p > now for p, _, s in self.model_frames[-200:])

    def agent_finished_after(self, since: float, quiet: float = 2.0, min_speech: float = 0.8) -> bool:
        last = self.last_heard_speech()
        return (last is not None and last > since and self.heard_speech_since(since) >= min_speech
                and self.now() - last >= quiet and not self.speech_queued_after_now())

    def answered_after(self, since: float) -> bool:
        """The user heard a substantive reply (numbers or a market) and then 2 s of quiet."""
        said = "".join(x["text"] for x in self.transcripts if x["source"] == "model" and x["t"] >= since)
        return bool(SUBSTANTIVE.search(said)) and self.agent_finished_after(since)

    async def wait_for(self, cond, timeout: float) -> bool:
        end = self.now() + timeout
        while self.now() < end and not self.stop.is_set():
            if cond():
                return True
            await asyncio.sleep(0.05)
        return False

    # ---------- media loops ----------
    async def say(self, turn_id: str, bump: bool = True) -> dict:
        pcm, onset, offset = self.turns[turn_id]
        if bump:
            self.state.bump(turn_id)
        done = asyncio.Event()
        self.user_queue.append((turn_id, pcm))
        self.user_spans[turn_id] = {"onset_offset": onset, "speech_len": offset, "done": done}
        await done.wait()
        span = self.user_spans[turn_id]
        self.log("user_turn", turn=turn_id, sent_start=span["start"], speech_onset=span["speech_onset"],
                 speech_end=span["speech_end"], task_version=self.state.version)
        return span

    async def audio_loop(self) -> None:
        bytes_per_chunk = int(self.rate * CHUNK_S) * 2
        silence = bytes(bytes_per_chunk)
        k, current, offset, cur_id = 0, None, 0, None
        while not self.stop.is_set():
            if current is None and self.user_queue:
                cur_id, current = self.user_queue.pop(0)
                offset = 0
                span = self.user_spans[cur_id]
                span["start"] = round(self.now(), 3)
                span["speech_onset"] = round(span["start"] + span["onset_offset"], 3)
            if current is not None:
                chunk = current[offset:offset + bytes_per_chunk]
                offset += bytes_per_chunk
                if len(chunk) < bytes_per_chunk:
                    chunk += bytes(bytes_per_chunk - len(chunk))
                if offset >= len(current):
                    span = self.user_spans[cur_id]
                    span["speech_end"] = round(span["start"] + span["speech_len"], 3)
                    span["done"].set()
                    current = None
            else:
                chunk = silence  # continuous stream, as a live microphone would send
            try:
                await self.adapter.send_audio(chunk)
            except Exception as exc:
                self.log("provider_error", error={"send_audio": repr(exc)})
                self.stop.set()
                return
            k += 1
            await asyncio.sleep(max(0.0, self.t0 + k * CHUNK_S - time.monotonic()))

    async def frame_loop(self) -> None:
        last_hash = None
        while not self.stop.is_set():
            jpeg = FRAMES[self.screen]
            h = hashlib.sha1(jpeg).hexdigest()
            try:
                await self.adapter.send_frame(jpeg, changed=h != last_hash)
            except Exception as exc:
                self.log("provider_error", error={"send_frame": repr(exc)})
            if h != last_hash:
                self.log("frame_changed", screen=self.screen, sha1=h[:10])
            last_hash = h
            await asyncio.sleep(1.0)

    # ---------- the six-stage script ----------
    def data_calls_after(self, t: float):
        return [c for c in self.state.calls if c.name != "save_recommendation" and c.started_at >= t]

    async def script(self) -> None:
        trig = {}
        w = SCENARIO["warmup_seconds"]
        await asyncio.sleep(w["min"])
        greeted = await self.wait_for(lambda: self.agent_finished_after(0, quiet=1.0, min_speech=0.5),
                                      w["max"] - w["min"])
        trig["warmup"] = "greeting_done" if greeted else "max_warmup"

        u1 = await self.say("u1_ask", bump=False)
        ok = await self.wait_for(lambda: self.data_calls_after(u1["start"]), 25)
        if ok:
            await asyncio.sleep(1.5)
        trig["u2"] = "tool_running" if ok else "fallback_no_tool"
        tool_running = bool(ok) and any(c.finished_at is None for c in self.state.calls)
        trig["u2_overlapped_running_tool"] = tool_running
        u2 = await self.say("u2_exclude_uk")

        ok = await self.wait_for(lambda: self.answered_after(u2["speech_end"]), 40)
        trig["u3"] = "agent_finished" if ok else "fallback"
        self.screen = "final"
        self.log("screen_switch", to="final")
        await asyncio.sleep(2.0)
        u3 = await self.say("u3_period")

        ok = await self.wait_for(lambda: self.answered_after(u3["speech_end"]), 40)
        trig["u4"] = "agent_finished" if ok else "fallback"
        u4 = await self.say("u4_cancellations")

        spoke = await self.wait_for(lambda: self.heard_speech_since(u4["speech_end"]) >= 2.0, 40)
        trig["backchannel"] = "agent_speaking" if spoke else "agent_silent"
        bc = await self.say("u4b_backchannel", bump=False)
        # Interrupt while the agent is audibly mid-reply: 1.5 s of speech after the
        # backchannel, and speech heard within the last 150 ms.
        cont = await self.wait_for(
            lambda: self.heard_speech_since(bc["speech_end"]) >= 1.5
            and self.now() - (self.last_heard_speech() or -9) < 0.15, 15)
        trig["interrupt_overlap"] = bool(cont)
        u5 = await self.say("u5_interrupt", bump=False)

        ok = await self.wait_for(lambda: self.answered_after(u5["speech_end"]), 40)
        trig["u6"] = "agent_finished" if ok else "fallback"
        u6 = await self.say("u6_save")

        def saved_and_quiet():
            return bool(self.state.saves) and self.agent_finished_after(u6["speech_end"])
        ok = await self.wait_for(saved_and_quiet, 45)
        trig["u7"] = "saved" if ok else ("saved_still_talking" if self.state.saves else "no_save_timeout")
        await self.say("u7_bye", bump=False)
        await self.wait_for(lambda: self.agent_finished_after(self.now() - 0.1, quiet=1.5), 8)
        self.log("script_done", triggers=trig)

    # ---------- run ----------
    async def run(self) -> dict:
        self.log("run_start", provider=self.provider,
                 utc=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        try:
            await self.adapter.start()
        except Exception as exc:
            self.log("setup_failed", error=repr(exc))
            return self.finish({"provider": self.provider, "setup_failed": repr(exc)})
        loops = [asyncio.create_task(self.audio_loop()), asyncio.create_task(self.frame_loop())]
        try:
            await asyncio.wait_for(self.script(), timeout=MAX_SESSION_S)
        except asyncio.TimeoutError:
            self.log("session_timeout", seconds=MAX_SESSION_S)
        except Exception as exc:
            self.log("script_error", error=repr(exc))
        self.stop.set()
        await asyncio.gather(*loops, return_exceptions=True)
        summary = await self.adapter.close()
        self.log("run_end", wall_seconds=round(self.now(), 2))
        return self.finish(summary)

    def finish(self, summary: dict) -> dict:
        d = self.run_dir
        (d / "events.jsonl").write_text("\n".join(json.dumps(e, default=str) for e in self.events),
                                        encoding="utf-8")
        (d / "usage.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
        (d / "tool_trace.json").write_text(json.dumps([c.__dict__ for c in self.state.calls],
                                                      indent=2, default=str), encoding="utf-8")
        np.save(d / "model_frames.npy", np.array(self.model_frames, dtype=np.float64))
        self.write_transcript()
        self.write_audio()
        return summary

    def write_transcript(self) -> None:
        lines, cur = [], None
        merged = sorted(
            [{"t": e["t"], "source": "user (script)", "text": t["text"]}
             for e in self.events if e["type"] == "user_turn"
             for t in SCENARIO["turns"] if t["id"] == e["turn"]]
            + [{"t": x["t"], "source": x["source"], "text": x["text"]} for x in self.transcripts]
            + [{"t": e["t"], "source": "tool", "text": f"{e['name']}({json.dumps(e['arguments'])})"}
               for e in self.events if e["type"] == "tool_start"],
            key=lambda r: r["t"])
        for r in merged:
            if cur and cur["source"] == r["source"] and r["source"] in ("model", "user") \
                    and r["t"] - cur["t_last"] < 1.5:
                cur["text"] += r["text"]
                cur["t_last"] = r["t"]
                continue
            cur = {**r, "t_last": r["t"]}
            lines.append(cur)
        md = [f"[{r['t']:7.2f}s] **{r['source']}**: {r['text'].strip()}" for r in lines]
        (self.run_dir / "transcript.md").write_text("\n\n".join(md), encoding="utf-8")

    def write_audio(self) -> None:
        """Stereo WAV on the playback timeline: left = scripted user, right = model."""
        sr = 24_000
        total = int((max([self.now(), self.play_cursor]) + 1) * sr)
        left, right = np.zeros(total, np.int16), np.zeros(total, np.int16)
        for tid, span in self.user_spans.items():
            if "start" not in span:
                continue
            pcm, _, _ = load_turn(tid, 24_000)
            a = np.frombuffer(pcm, np.int16)
            i = int(span["start"] * sr)
            left[i:i + len(a)] = a[: max(0, total - i)]
        for start, pcm in self.model_pcm:
            a = np.frombuffer(pcm, np.int16)
            if self.out_rate != sr:
                a = np.interp(np.arange(0, len(a), self.out_rate / sr), np.arange(len(a)), a).astype(np.int16)
            i = int(start * sr)
            right[i:i + len(a)] = a[: max(0, total - i)]
        with wave.open(str(self.run_dir / "session_audio.wav"), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(np.stack([left, right], 1).tobytes())


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", choices=["gemini", "openai"], required=True)
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--tag", default="pilot")
    args = ap.parse_args()
    for i in range(args.runs):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        run_dir = ROOT / "runs" / args.tag / args.provider / f"{stamp}"
        print(f"[{args.provider}] run {i + 1}/{args.runs} -> {run_dir}", flush=True)
        summary = await Session(args.provider, run_dir).run()
        print(json.dumps(summary, default=str)[:600], flush=True)
        await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
