"""REST server around one loaded Qwen3-TTS model. The admin talks to this; so can any other client.

  GET    /health                    (no auth)
  GET    /voices                    list enrolled voices
  POST   /voices                    enroll (multipart: name, audio, transcript?, description?, consent=true, replace?)
  PATCH  /voices/{name}             {"description"?, "public"?, "public_label"?, "public_description"?}
  DELETE /voices/{name}
  POST   /tts                       {"text", "voice"?, "language"?, "speed"?, "max_duration"?, "seed"?} -> audio/wav
  POST   /tts/segments              {"segments":[{"id","text","max_duration"}], "voice"?, ...} -> JSON list with file URLs
  POST   /transcribe                multipart audio/video file -> {"duration_s", "segments":[{"start","end","text"}]}
  GET    /files/{id}.wav            generated audio (random id, no auth, expires after 24 h)
  GET    /poems                     reserved (this engine keeps no poem library): always empty
  /mcp                              MCP over HTTP, if installed with the `mcp` extra (see mcp_tools.py)

Everything except /health and /files/* needs "Authorization: Bearer <token>" (TTS_API_TOKEN, or the file
TTS_API_TOKEN_FILE, default config/api_token).
"""
from __future__ import annotations

import contextlib, os, re, secrets, tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from .. import ROOT
from . import core as E
from .service import MAX_SEGMENTS, MAX_TEXT, FILE_TTL_HOURS, Service, ServiceError

TOKEN_FILE = Path(os.environ.get("TTS_API_TOKEN_FILE", ROOT / "config" / "api_token"))
OUT_DIR = Path(os.environ.get("TTS_OUT_DIR", ROOT / "cache" / "out"))
MAX_UPLOAD = 2 * 1024 ** 3                 # media uploads for /transcribe (a video can be large)
ENGINE = E.Engine()


class TTSRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    voice: str | None = None
    language: str = "English"
    speed: float = 1.0
    max_duration: float | None = None
    seed: int | None = None


class Segment(BaseModel):
    text: str
    id: str | None = None
    max_duration: float | None = None


class SegmentsRequest(BaseModel):
    segments: list[Segment] = Field(min_length=1, max_length=MAX_SEGMENTS)
    voice: str | None = None
    language: str = "English"
    speed: float = 1.0
    seed: int | None = None


class VoicePatch(BaseModel):
    description: str | None = Field(None, max_length=300)
    public: bool | None = None
    public_label: str | None = Field(None, max_length=40)
    public_description: str | None = Field(None, max_length=300)


def load_token() -> bytes:
    tok = os.environ.get("TTS_API_TOKEN") or (TOKEN_FILE.read_text().strip() if TOKEN_FILE.is_file() else "")
    if not tok:
        raise SystemExit(f"no API token: set TTS_API_TOKEN or create {TOKEN_FILE} (install.sh does this)")
    return b"Bearer " + tok.encode()


def media_dirs() -> list[Path]:
    extra = [Path(d) for d in os.environ.get("TTS_MEDIA_DIRS", "").split(os.pathsep) if d]
    return [ROOT / "media", *extra]


def fail(e: ServiceError):
    return HTTPException(e.status, str(e))


def build_app(load_model: bool = True, public_url: str | None = None) -> FastAPI:
    token = load_token()
    public_url = public_url or os.environ.get("TTS_PUBLIC_URL") or "http://127.0.0.1:8765"
    service = Service(ENGINE, OUT_DIR, public_url, media_dirs())

    mcp = mcp_app = None
    if os.environ.get("TTS_MCP", "1") != "0":
        try:
            from . import mcp_tools
        except ImportError:
            pass                                    # the optional `mcp` extra is not installed
        else:
            hosts = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]:*"]
            hosts += [h for h in os.environ.get("TTS_ALLOWED_HOSTS", "").split(",") if h]
            mcp, mcp_app = mcp_tools.build(service, hosts)

    @asynccontextmanager
    async def lifespan(app):
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        E.VOICES_DIR.mkdir(parents=True, exist_ok=True)
        (ROOT / "media").mkdir(exist_ok=True)
        if load_model:
            secs = await anyio.to_thread.run_sync(ENGINE.load)
            print(f"[engine] {ENGINE.model_id} on {E.describe_device(ENGINE.device)} loaded in {secs:.1f}s", flush=True)
        print(f"[engine] MCP at {public_url}/mcp" if mcp else "[engine] MCP not enabled (pip install '.[mcp]')", flush=True)
        async with (mcp.session_manager.run() if mcp else contextlib.nullcontext()):
            yield

    app = FastAPI(title="voice-tts engine", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def auth(request: Request, call_next):
        p = request.url.path
        if p != "/health" and not p.startswith("/files/"):
            if not secrets.compare_digest(request.headers.get("authorization", "").encode(), token):
                return JSONResponse({"detail": "missing or bad bearer token"}, status_code=401,
                                    headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)

    def known(name: str) -> str:
        try:
            E.voice_dir(name)
        except KeyError:
            raise HTTPException(404, f"unknown voice '{name}'")
        return name

    @app.get("/health")
    async def health():
        mem = E.current_memory_gb(ENGINE.device) if ENGINE.model is not None else None
        return {"ok": ENGINE.model is not None, "model": ENGINE.model_id,
                "gpu": E.describe_device(ENGINE.device) if ENGINE.device else None,
                "dtype": getattr(ENGINE, "dtype", None), "params": getattr(ENGINE, "params", None),
                "memory_gb": round(mem, 2) if mem is not None else None,
                "voices": len(E.list_voices()), "mcp": mcp is not None}

    @app.get("/voices")
    async def voices():
        return E.list_voices()

    @app.post("/voices")
    async def add_voice(name: str = Form(...), audio: UploadFile = File(...), transcript: str | None = Form(None),
                        description: str = Form(""), consent: bool = Form(False), replace: bool = Form(True)):
        if not consent:
            raise HTTPException(400, "set consent=true to confirm the speaker agreed to having their voice cloned")
        if not replace and (E.VOICES_DIR / name / "meta.json").is_file():
            raise HTTPException(409, f"a voice named {name!r} already exists")
        with tempfile.TemporaryDirectory() as td:
            raw = Path(td) / "upload"
            raw.write_bytes(await audio.read())
            try:
                return await anyio.to_thread.run_sync(lambda: E.enroll_voice(name, raw, transcript, description))
            except ValueError as e:
                raise HTTPException(400, str(e))

    @app.patch("/voices/{name}")
    async def patch_voice(name: str, req: VoicePatch):
        return E.update_voice(known(name), **req.model_dump())

    @app.delete("/voices/{name}")
    async def delete_voice(name: str):
        E.delete_voice(known(name))
        return {"deleted": name}

    @app.post("/tts")
    async def tts(req: TTSRequest, format: str = "wav"):
        try:
            meta = (await service.synth([req.text], req.voice, req.language, req.seed, req.speed, [req.max_duration]))[0]
        except ServiceError as e:
            raise fail(e)
        if format == "json":
            return meta
        return FileResponse(meta["path"], media_type="audio/wav",
                            headers={"X-Audio-Duration": f"{meta['duration_s']:.3f}", "X-Audio-Url": meta["url"]})

    @app.post("/tts/segments")
    async def tts_segments(req: SegmentsRequest):
        try:
            metas = await service.synth([s.text for s in req.segments], req.voice, req.language, req.seed, req.speed,
                                        [s.max_duration for s in req.segments])
        except ServiceError as e:
            raise fail(e)
        return [{"id": s.id, "text": s.text, **m} for s, m in zip(req.segments, metas)]

    @app.post("/transcribe")
    async def transcribe(file: UploadFile = File(...)):
        with tempfile.TemporaryDirectory() as td:
            raw = Path(td) / "upload"
            size = 0
            with raw.open("wb") as f:
                while chunk := await file.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise HTTPException(413, "file too large")
                    f.write(chunk)
            try:
                return await service.transcribe(raw)
            except ServiceError as e:
                raise fail(e)

    @app.get("/files/{fid}.wav")
    async def get_file(fid: str):
        path = OUT_DIR / f"{fid}.wav"
        if not re.fullmatch(r"[0-9a-f]{32}", fid) or not path.is_file():
            raise HTTPException(404, "not found (files expire after %g h)" % FILE_TTL_HOURS)
        return FileResponse(path, media_type="audio/wav")

    @app.get("/poems")
    async def poems(voice: str | None = None, lines: bool = False):
        return {"voice": voice, "unplayed": 0, "pool_target": 0, "count": 0, "total_audio_s": 0, "poems": []}

    if mcp_app is not None:
        app.mount("/", mcp_app)          # serves /mcp; the routes above take precedence
    return app
