"""GPT-Live-1.1 adapter: v1/live/sessions over WebSocket with Responses delegation.

The live model takes audio only. Screen understanding is delegated: the app
queues dashboard screenshots as image items for the Responses backend
(gpt-6-luna), which also runs the shared tools. Delegation mode is fixed per
session; the backend model could be changed with session.update, but this
experiment locks it.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any, Awaitable, Callable

from openai import AsyncOpenAI

from app.prompts import GPT_LIVE_BACKEND_INSTRUCTIONS, GPT_LIVE_INSTRUCTIONS
from app.tools import TOOL_SCHEMAS

MODEL = "gpt-live-1.1"
BACKEND = {"model": "gpt-6-luna", "reasoning": {"effort": "medium"}, "image_detail": "high"}


class GptLiveAdapter:
    name = MODEL
    input_rate = 24_000
    output_rate = 24_000
    sends_video = False

    def __init__(self, emit: Callable[..., None],
                 run_tool: Callable[[str, dict, str], Awaitable[tuple[dict, bool]]]):
        self.emit, self.run_tool = emit, run_tool
        self.client = AsyncOpenAI()
        self.usage: dict[str, Any] = {}
        self.backend_usage: list[dict] = []
        self.closed = asyncio.Event()
        self.started = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self._images_sent = 0

    async def start(self) -> None:
        self._mgr = self.client.live.connect()
        self.conn = await self._mgr.__aenter__()
        await self.conn.session.start(session={
            "model": MODEL,
            "instructions": GPT_LIVE_INSTRUCTIONS,
            "audio": {"format": {"type": "audio/pcm", "rate": 24000},
                      "output": {"voice": "marin"}},
            "delegation": {
                "type": "responses",
                "responses": {
                    "model": BACKEND["model"],
                    "instructions": GPT_LIVE_BACKEND_INSTRUCTIONS,
                    "tools": TOOL_SCHEMAS,
                    "tool_choice": "auto",
                    "parallel_tool_calls": False,
                    "reasoning": BACKEND["reasoning"],
                },
            },
        })
        self._recv = asyncio.create_task(self._receive())
        await asyncio.wait_for(self.started.wait(), timeout=30)

    async def send_audio(self, pcm24k: bytes) -> None:
        await self.conn.session.input_audio.append(audio=base64.b64encode(pcm24k).decode("ascii"))

    async def send_frame(self, jpeg: bytes, changed: bool) -> None:
        # Refresh policy: queue a screenshot for the backend at session start and
        # whenever the captured pixels change. No text describing the screen.
        if not changed:
            return
        self._images_sent += 1
        await self.conn.response.item.create(item={
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Latest screenshot of the shared dashboard."},
                {"type": "input_image", "detail": BACKEND["image_detail"],
                 "image_url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")},
            ],
        })
        self.emit("frame_queued", n=self._images_sent, bytes=len(jpeg))

    async def _finish_calls(self, delegation_id: str, calls: list[dict]) -> None:
        for call in calls:
            try:
                args = json.loads(call.get("arguments") or "{}")
            except ValueError:
                args = {}
            result, is_error = await self.run_tool(call["name"], args, call["call_id"])
            if is_error:
                result = {"is_error": True, **result}
            await self.conn.response.item.create(item={
                "type": "function_call_output", "call_id": call["call_id"],
                "output": json.dumps(result)})
        await self.conn.response.create()

    async def _receive(self) -> None:
        try:
            async for ev in self.conn:
                et = ev.type
                if et == "session.started":
                    self.session_id = ev.session.id
                    self.emit("session_started", provider=MODEL, session_id=ev.session.id,
                              backend=BACKEND, transport="websocket", delegation="responses")
                    self.started.set()
                elif et == "session.output_audio.delta":
                    self.emit("model_audio", pcm=base64.b64decode(ev.delta))
                elif et in ("session.output_transcript.delta", "session.input_transcript.delta"):
                    self.emit("transcript", source="model" if "output" in et else "user",
                              text=ev.delta, start_ms=getattr(ev, "start_ms", None))
                elif et == "session.delegation.created":
                    d = ev.model_dump(exclude_none=True)
                    self.emit("delegation", **{k: v for k, v in d.items() if k != "type"})
                elif et == "response.event":
                    # The nested Responses event can arrive as a plain dict, so
                    # normalize it before reading fields.
                    inner = ev.event if isinstance(ev.event, dict) else ev.event.model_dump(exclude_none=True)
                    it = inner.get("type")
                    if it and not it.endswith(".delta"):
                        self.emit("backend_event", inner_type=it, delegation_id=ev.delegation_id)
                    if it == "response.output_item.done":
                        item = inner.get("item") or {}
                        if item.get("type") == "function_call":
                            self.emit("tool_call", call_id=item["call_id"], name=item["name"],
                                      arguments=item.get("arguments"), delegation_id=ev.delegation_id)
                            # Run it now; an accepted response.create waits for the
                            # current backend response to finish on its own.
                            t = asyncio.create_task(self._finish_calls(ev.delegation_id, [item]))
                            self._tasks.add(t)
                            t.add_done_callback(self._tasks.discard)
                    elif it in ("response.completed", "response.incomplete", "response.failed"):
                        resp = inner.get("response") or {}
                        if resp.get("usage"):
                            self.backend_usage.append({"response_id": resp.get("id"),
                                                       "model": resp.get("model"),
                                                       "usage": resp["usage"]})
                            self.emit("backend_usage", usage=resp["usage"], model=resp.get("model"))
                        self.emit("backend_done", status=it, delegation_id=ev.delegation_id)
                elif et == "session.usage.updated":
                    self.usage = ev.usage.model_dump(exclude_none=True)
                    self.emit("usage", usage=self.usage)
                elif et == "session.closed":
                    self.usage = ev.usage.model_dump(exclude_none=True) if ev.usage else self.usage
                    self.emit("usage", usage=self.usage, final=True,
                              reason=getattr(ev, "reason", None))
                    break
                elif et == "error":
                    self.emit("provider_error", error=ev.model_dump(exclude_none=True))
                elif not et.endswith(".delta"):
                    self.emit("raw_event", event_type=et,
                              data={k: v for k, v in ev.model_dump(exclude_none=True).items()
                                    if k not in ("type", "session")})
        except Exception as exc:
            import traceback
            self.emit("provider_error", error={"exception": repr(exc), "tb": traceback.format_exc()[-800:]})
        finally:
            self.closed.set()
            self.started.set()

    async def close(self) -> dict:
        try:
            await self.conn.session.close()
            await asyncio.wait_for(self.closed.wait(), timeout=20)
        except Exception as exc:
            self.emit("provider_error", error={"close_exception": repr(exc)})
        finally:
            try:
                await self._mgr.__aexit__(None, None, None)
            except Exception:
                pass
        return {"provider": MODEL, "session_id": getattr(self, "session_id", None),
                "usage": self.usage, "backend": BACKEND, "backend_usage": self.backend_usage,
                "images_sent": self._images_sent}
