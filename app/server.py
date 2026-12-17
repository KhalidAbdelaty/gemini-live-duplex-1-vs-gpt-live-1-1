"""Live Data Analyst: browser app relay.

The browser captures the microphone and a shared screen, then streams both to
this server over one WebSocket. The server keeps the API keys and talks to the
selected provider through the same adapters the evaluation runner uses.

Run:  uvicorn app.server:app --port 8000   then open http://localhost:8000
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(os.getenv("ENV_FILE", ROOT / ".env"))

from app.dashboard_data import build as dashboard_payload  # noqa: E402
from app.providers.gemini_duplex import GeminiDuplexAdapter  # noqa: E402
from app.providers.gpt_live import GptLiveAdapter  # noqa: E402
from app.tools import SharedTools, TaskState  # noqa: E402

STATIC = ROOT / "app" / "static"
app = FastAPI(title="Live Data Analyst")
app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.mount("/fonts", StaticFiles(directory=STATIC / "fonts"), name="fonts")
_DASH = dashboard_payload()


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/dashboard.html")
def dashboard():
    return FileResponse(STATIC / "dashboard.html")


@app.get("/api/dashboard")
def dashboard_data():
    return JSONResponse(_DASH)


@app.websocket("/ws")
async def live(ws: WebSocket, provider: str = "gemini"):
    await ws.accept()
    run_dir = ROOT / "runs" / "interactive" / provider / datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    state = TaskState(run_dir=run_dir)
    last_user_text = [0.0]
    outbox: asyncio.Queue = asyncio.Queue()

    def emit(etype: str, **data):
        if etype == "model_audio":
            outbox.put_nowait({"type": "audio", "data": base64.b64encode(data["pcm"]).decode()})
            return
        if etype == "transcript" and data.get("source") == "user":
            # A new user utterance after a pause counts as a new request version.
            now = time.monotonic()
            if now - last_user_text[0] > 1.5:
                state.bump("user_utterance")
            last_user_text[0] = now
        outbox.put_nowait({"type": etype, **{k: v for k, v in data.items() if k != "pcm"},
                           "task_version": state.version})

    tools = SharedTools(state, logger=lambda t, **d: emit(t, **d))

    async def run_tool(name, args, call_id):
        result, is_error = await tools.run(name, args, call_id)
        if name == "save_recommendation" and not is_error:
            emit("report", report=state.saves[-1])
        return result, is_error

    cls = GeminiDuplexAdapter if provider == "gemini" else GptLiveAdapter
    adapter = cls(emit=emit, run_tool=run_tool)
    try:
        await adapter.start()
    except Exception as exc:
        await ws.send_json({"type": "provider_error", "error": repr(exc)})
        await ws.close()
        return
    await ws.send_json({"type": "ready", "provider": adapter.name, "input_rate": adapter.input_rate,
                        "native_video": adapter.sends_video})

    async def pump_out():
        while True:
            await ws.send_text(json.dumps(await outbox.get(), default=str))

    sender = asyncio.create_task(pump_out())
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            if msg["type"] == "audio":
                await adapter.send_audio(base64.b64decode(msg["data"]))
            elif msg["type"] == "frame":
                await adapter.send_frame(base64.b64decode(msg["data"]), changed=msg.get("changed", True))
            elif msg["type"] == "stop":
                break
    except WebSocketDisconnect:
        pass
    finally:
        summary = await adapter.close()
        (run_dir / "usage.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
        try:
            await ws.send_json({"type": "closed", "usage": summary.get("usage")})
        except Exception:
            pass
        sender.cancel()
