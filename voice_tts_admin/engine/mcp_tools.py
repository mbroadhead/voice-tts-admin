"""MCP tools (optional extra: pip install '.[mcp]'): list voices, speak, dub timed segments, transcribe.

Served at /mcp on the engine, behind the same bearer token as the REST API.
"""
from __future__ import annotations

import json

from mcp.server import MCPServer
from mcp.server.mcpserver.utilities.types import Audio
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

from . import core as E
from .service import MAX_SEGMENTS, MAX_TEXT, Service, ServiceError

INSTRUCTIONS = (
    "Text-to-speech with cloned voices, running on the user's own machine. list_voices shows the voices. "
    "synthesize_speech speaks one text. For dubbing or replacing narration in a video: transcribe_audio gives "
    "timed segments {start, end, text} for an audio/video file; pass them (text plus max_duration = end - start) "
    "to synthesize_segments, which speeds each cue up by at most 1.3x to fit and reports `fits` (false means the "
    "text is too long for its slot: shorten it). Each result has a `url` (WAV, expires after a day) and, for "
    "agents on the same machine, a `path`. Place the clips at their start times and mux them into the video with "
    "ffmpeg (-itsoffset / adelay + amix, then map the original video stream)."
)


class Segment(BaseModel):
    text: str = Field(description="What to say for this cue")
    id: str | None = Field(default=None, description="Your identifier for the cue, echoed back (e.g. its start time)")
    max_duration: float | None = Field(default=None, description="Seconds available; speech is sped up (<=1.3x) to fit")


def build(service: Service, allowed_hosts: list[str]):
    """Returns (MCPServer, ASGI app serving /mcp)."""
    mcp = MCPServer(name="voice-tts-admin", instructions=INSTRUCTIONS)

    @mcp.tool(structured_output=False)
    async def list_voices() -> str:
        """List the voices available for synthesis (name, description)."""
        return json.dumps([{k: v[k] for k in ("name", "description", "mode") if k in v} for v in E.list_voices()])

    @mcp.tool(structured_output=False)
    async def synthesize_speech(text: str, voice: str | None = None, language: str = "English", speed: float = 1.0,
                                max_duration: float | None = None, seed: int | None = None,
                                include_audio: bool = False):
        """Speak `text` in a cloned voice (the only/default voice if omitted). Returns JSON with a WAV `url`, a
        local `path` and `duration_s`. speed: tempo multiplier (0.5-2.0, pitch kept). max_duration: seconds to fit
        into (sped up by at most 1.3x; `fits` says whether it made it). include_audio=true also returns the audio inline."""
        try:
            meta = (await service.synth([text], voice, language, seed, speed, [max_duration]))[0]
        except ServiceError as e:
            return f"error: {e}"
        out = [json.dumps(meta)]
        if include_audio:
            out.append(Audio(path=meta["path"]))
        return out

    @mcp.tool(structured_output=False)
    async def synthesize_segments(segments: list[Segment], voice: str | None = None, language: str = "English",
                                  speed: float = 1.0, seed: int | None = None) -> str:
        """Synthesize many cues in one batched call (one per subtitle line / scene). Returns a JSON list in the
        same order: {id, text, url, path, duration_s, tempo_applied, max_duration_s, fits}."""
        if not segments or len(segments) > MAX_SEGMENTS:
            return f"error: give 1-{MAX_SEGMENTS} segments"
        try:
            metas = await service.synth([s.text for s in segments], voice, language, seed, speed,
                                        [s.max_duration for s in segments])
        except ServiceError as e:
            return f"error: {e}"
        return json.dumps([{"id": s.id, "text": s.text, **m} for s, m in zip(segments, metas)])

    @mcp.tool(structured_output=False)
    async def transcribe_audio(path: str) -> str:
        """Transcribe an audio or video file on the server's machine (English) into timed segments:
        {duration_s, segments: [{start, end, text}]}. The file must be inside a folder the server allows
        (TTS_MEDIA_DIRS, default: the `media/` folder of the install); otherwise upload it to POST /transcribe."""
        try:
            return json.dumps(await service.transcribe(service.media_path(path)))
        except ServiceError as e:
            return f"error: {e}"

    app = mcp.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=allowed_hosts,
            allowed_origins=[f"{s}://{h}" for h in allowed_hosts for s in ("http", "https")]))
    return mcp, app
