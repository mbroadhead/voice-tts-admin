"""REST server around one loaded Qwen3-TTS model. The admin talks to this; so can any other client.

  GET    /health                    (no auth)
  GET    /voices                    list enrolled voices
  POST   /voices                    enroll (multipart: name, audio, transcript?, description?, consent=true, replace?)
  PATCH  /voices/{name}             {"description"?, "public"?, "public_label"?, "public_description"?}
  DELETE /voices/{name}
  POST   /tts                       {"text", "voice", "language"?, "seed"?} -> audio/wav (X-Audio-Duration header)
  GET    /poems                     reserved (this engine keeps no poem library): always empty

Everything except /health needs "Authorization: Bearer <token>" (TTS_API_TOKEN, or the file TTS_API_TOKEN_FILE,
default config/api_token).
"""
from __future__ import annotations

import os, secrets, tempfile, time, uuid
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import soundfile as sf
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from .. import ROOT
from . import core as E

TOKEN_FILE = Path(os.environ.get("TTS_API_TOKEN_FILE", ROOT / "config" / "api_token"))
OUT_DIR = Path(os.environ.get("TTS_OUT_DIR", ROOT / "cache" / "out"))
MAX_TEXT = 5000
ENGINE = E.Engine()


class TTSRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    voice: str
    language: str = "English"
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


def build_app(load_model: bool = True) -> FastAPI:
    token = load_token()

    @asynccontextmanager
    async def lifespan(app):
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        E.VOICES_DIR.mkdir(parents=True, exist_ok=True)
        if load_model:
            secs = await anyio.to_thread.run_sync(ENGINE.load)
            print(f"[engine] {ENGINE.model_id} on {E.describe_device(ENGINE.device)} loaded in {secs:.1f}s", flush=True)
        yield

    app = FastAPI(title="voice-tts engine", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def auth(request: Request, call_next):
        if request.url.path != "/health":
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
        return {"ok": ENGINE.model is not None, "model": ENGINE.model_id,
                "gpu": E.describe_device(ENGINE.device) if ENGINE.device else None,
                "voices": len(E.list_voices())}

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
    async def tts(req: TTSRequest):
        known(req.voice)
        if not req.text.strip():
            raise HTTPException(400, "empty text")
        t0 = time.time()
        wav = (await anyio.to_thread.run_sync(
            lambda: ENGINE.synth([req.text], req.voice, language=req.language, seed=req.seed)))[0]
        path = OUT_DIR / f"{uuid.uuid4().hex}.wav"
        sf.write(path, wav, E.SR)
        dur = len(wav) / E.SR
        print(f"[tts] {req.voice}: {dur:.1f}s audio in {time.time()-t0:.1f}s", flush=True)
        return FileResponse(path, media_type="audio/wav", headers={"X-Audio-Duration": f"{dur:.3f}"},
                            background=_remove(path))

    @app.get("/poems")
    async def poems(voice: str | None = None, lines: bool = False):
        return {"voice": voice, "unplayed": 0, "pool_target": 0, "count": 0, "total_audio_s": 0, "poems": []}

    return app


def _remove(path: Path):
    from starlette.background import BackgroundTask
    return BackgroundTask(lambda: path.unlink(missing_ok=True))
