"""Gemini Live Duplex 1 adapter: Live Interactions API on v1beta over WebSocket.

Audio (16 kHz PCM) and 1 FPS JPEG screen frames go into the same interaction.
The bundled background reasoning model calls our tools asynchronously.
"""

from __future__ import annotations

import asyncio
import base64
import os
from typing import Any, Awaitable, Callable

from google import genai

from app.prompts import GEMINI_SYSTEM_INSTRUCTION
from app.tools import TOOL_SCHEMAS

MODEL = "gemini-live-duplex-1"


class GeminiDuplexAdapter:
    name = MODEL
    input_rate = 16_000
    output_rate = 24_000
    sends_video = True

    def __init__(self, emit: Callable[..., None],
                 run_tool: Callable[[str, dict, str], Awaitable[tuple[dict, bool]]],
                 thinking_level: str = "medium"):
        self.emit, self.run_tool = emit, run_tool
        self.thinking_level = thinking_level
        self.client = genai.Client(api_key=os.environ["GEMINI_API_KEY"],
                                   http_options={"api_version": "v1beta"})
        self.usage: dict[str, Any] = {}
        self.closed = asyncio.Event()
        self._tool_tasks: set[asyncio.Task] = set()
        self._sources: dict[str, str] = {}

    async def start(self) -> None:
        interaction = await self.client.aio.interactions.create(
            model=MODEL,
            store=False,  # required for Live Interactions sessions
            system_instruction=GEMINI_SYSTEM_INSTRUCTION,
            tools=TOOL_SCHEMAS,
            generation_config={
                "thinking_level": self.thinking_level,  # low | medium | high
                "audio_config": {"input_stream": "audio/pcm;rate=16000"},
            },
            api_version="v1beta",
        )
        self.interaction_id = interaction.id
        self._ctx = self.client.aio.interactions.connect(interaction.id, api_version="v1beta")
        self.session = await self._ctx.__aenter__()
        self.emit("session_started", provider=MODEL, session_id=interaction.id,
                  thinking_level=self.thinking_level, transport="websocket")
        self._recv = asyncio.create_task(self._receive())

    async def send_audio(self, pcm16k: bytes) -> None:
        await self.session.send({"event_type": "input.audio.append",
                                 "data": base64.b64encode(pcm16k).decode("ascii")})

    async def send_frame(self, jpeg: bytes, changed: bool) -> None:
        # Native visual input: every frame goes straight into the live session.
        await self.session.send({"event_type": "input.video.append", "mime_type": "image/jpeg",
                                 "data": base64.b64encode(jpeg).decode("ascii")})

    async def _answer_tool(self, call_id: str, name: str, args: dict) -> None:
        result, is_error = await self.run_tool(name, args, call_id)
        await self.session.send({"event_type": "function_result", "call_id": call_id,
                                 "name": name, "is_error": is_error, "result": result})

    async def _receive(self) -> None:
        try:
            async for ev in self.session.receive():
                et = getattr(ev, "event_type", None)
                if et == "output.audio.append" and ev.data:
                    self.emit("model_audio", pcm=base64.b64decode(ev.data))
                elif et == "output.transcript.start":
                    # `source` ("user" or "model") arrives on start; deltas carry only the id.
                    self._sources[ev.transcript_id] = getattr(ev, "source", None) or "model"
                elif et == "output.transcript.delta":
                    if getattr(ev, "transcription_type", None) != "interim" and getattr(ev, "text", None):
                        src = getattr(ev, "source", None) or self._sources.get(ev.transcript_id, "model")
                        self.emit("transcript", source=src, text=ev.text, transcript_id=ev.transcript_id)
                elif et == "function_call":
                    args = getattr(ev, "arguments", None) or {}
                    self.emit("tool_call", call_id=ev.call_id, name=ev.name, arguments=args)
                    t = asyncio.create_task(self._answer_tool(ev.call_id, ev.name, dict(args)))
                    self._tool_tasks.add(t)
                    t.add_done_callback(self._tool_tasks.discard)
                elif et in ("interaction.status_update", "interaction.completed", "interaction.cancelled"):
                    usage = getattr(ev, "usage", None)
                    if usage is not None:
                        self.usage = usage.model_dump(exclude_none=True)
                        self.emit("usage", usage=self.usage)
                    self.emit("status", status=getattr(ev, "status", et))
                    if et != "interaction.status_update":
                        break
                elif et == "error":
                    self.emit("provider_error", error=ev.model_dump(exclude_none=True))
                elif et == "interaction.requires_reconnection":
                    self.emit("provider_error", error={"requires_reconnection": True})
        except Exception as exc:  # connection drops are logged as infrastructure failures
            self.emit("provider_error", error={"exception": repr(exc)})
        finally:
            self.closed.set()

    async def close(self) -> dict:
        try:
            await self.session.complete()
            await asyncio.wait_for(self.closed.wait(), timeout=20)
        except Exception as exc:
            self.emit("provider_error", error={"close_exception": repr(exc)})
        finally:
            try:
                await self._ctx.__aexit__(None, None, None)
            except Exception:
                pass
        return {"provider": MODEL, "session_id": self.interaction_id, "usage": self.usage}
