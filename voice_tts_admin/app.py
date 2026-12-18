"""voice-tts admin: passkey sign-in and a web UI in front of a voice-tts server.

One process serves both the UI (/) and its API (/api/). One admin: anyone holding a registered
passkey. The first passkey is registered with a one-time setup link (`voice-tts-admin setup-link`);
more can be added once signed in.

The voice-tts server does the work; this app holds its bearer token so the browser never sees it.
Slow calls (enrolling a voice, speaking text) run as background jobs the page polls, so no proxy in
between has to hold a request open for minutes.

  /api/auth/state                    GET   {signed_in, has_passkeys}
  /api/auth/register/options|verify  POST  add a passkey (signed in, or with a setup token)
  /api/auth/login/options|verify     POST  sign in with a passkey
  /api/auth/logout                   POST
  /api/admin/...                     everything else; needs a session (see the routes below)
"""
from __future__ import annotations

import asyncio, hashlib, json, os, re, secrets, sqlite3, sys, time, uuid
from contextlib import asynccontextmanager, closing
from pathlib import Path
from urllib.parse import urlparse

from . import ROOT
from .readings import BUNDLED

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from webauthn import (base64url_to_bytes, generate_authentication_options, generate_registration_options,
                      options_to_json, verify_authentication_response, verify_registration_response)
from webauthn.helpers import bytes_to_base64url
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                      ResidentKeyRequirement, UserVerificationRequirement)

# ---- configuration (environment variables)
#   ADMIN_ORIGIN    the exact URL people type to reach this admin, no path (passkeys are bound to its host)
#   TTS_URL         the voice-tts server's base URL
#   TTS_TOKEN       its bearer token, or TTS_TOKEN_FILE: a file holding it
#   DATA_DIR        passkeys, sessions and generated clips live here (default: <install dir>/data)
#   HOST, PORT      where `voice-tts-admin serve` listens
ORIGIN = os.environ.get("ADMIN_ORIGIN", "http://localhost:8800").rstrip("/")
RP_ID = os.environ.get("RP_ID") or urlparse(ORIGIN).hostname or "localhost"
RP_NAME = os.environ.get("RP_NAME", "voice-tts admin")
TTS_URL = os.environ.get("TTS_URL", f"http://127.0.0.1:{os.environ.get('TTS_PORT', '8765')}").rstrip("/")
TTS_TOKEN = os.environ.get("TTS_TOKEN", "").strip()
TTS_TOKEN_FILE = Path(os.environ.get("TTS_TOKEN_FILE") or ROOT / "config" / "api_token")
DATA = Path(os.environ.get("DATA_DIR") or ROOT / "data")
CLIPS = DATA / "clips"
STATIC = Path(__file__).parent / "static"

LOOPBACK = {"localhost", "127.0.0.1", "[::1]", "::1"}
ORIGIN_NETLOC = urlparse(ORIGIN).netloc
ORIGIN_IS_LOOPBACK = (urlparse(ORIGIN).hostname or "") in LOOPBACK
SECURE = ORIGIN.startswith("https://")          # plain http is only for localhost; browsers allow passkeys there
COOKIE = "__Host-session" if SECURE else "session"      # the __Host- prefix requires Secure
SESSION_DAYS = 30
SETUP_HOURS = 24
CHALLENGE_S = 300
MAX_UPLOAD = 25 * 1024 * 1024
MAX_TEXT = 5000
MAX_CLIPS = 200                     # oldest generated clips are deleted past this
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
CLIP_RE = re.compile(r"^[0-9a-f]{32}$")
POEM_RE = re.compile(r"^[a-z0-9-]{1,80}$")
USER_ID = b"voice-tts-admin"   # single admin: every passkey belongs to the same user handle


# ----------------------------------------------------------------------------- storage
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DATA / "admin.db", isolation_level=None)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    CLIPS.mkdir(exist_ok=True)
    with closing(db()) as c:
        c.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS passkeys (id TEXT PRIMARY KEY, public_key BLOB NOT NULL,
                sign_count INTEGER NOT NULL, name TEXT NOT NULL, created REAL NOT NULL, last_used REAL);
            CREATE TABLE IF NOT EXISTS sessions (hash TEXT PRIMARY KEY, created REAL NOT NULL,
                expires REAL NOT NULL, passkey TEXT);
            CREATE TABLE IF NOT EXISTS setup_tokens (hash TEXT PRIMARY KEY, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS clips (id TEXT PRIMARY KEY, voice TEXT NOT NULL, text TEXT NOT NULL,
                created REAL NOT NULL, duration REAL);
        """)


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def passkey_count() -> int:
    with closing(db()) as c:
        return c.execute("SELECT count(*) FROM passkeys").fetchone()[0]


def new_setup_token() -> str:
    tok = secrets.token_urlsafe(32)
    with closing(db()) as c:
        c.execute("DELETE FROM setup_tokens WHERE expires < ?", (time.time(),))
        c.execute("INSERT INTO setup_tokens VALUES (?, ?)", (sha(tok), time.time() + SETUP_HOURS * 3600))
    return tok


def setup_token_valid(tok: str | None) -> bool:
    if not tok:
        return False
    with closing(db()) as c:
        return c.execute("SELECT 1 FROM setup_tokens WHERE hash=? AND expires>?",
                         (sha(tok), time.time())).fetchone() is not None


# ----------------------------------------------------------------------------- sessions & guards
def session_of(request: Request) -> str | None:
    tok = request.cookies.get(COOKIE)
    if not tok:
        return None
    with closing(db()) as c:
        row = c.execute("SELECT hash FROM sessions WHERE hash=? AND expires>?", (sha(tok), time.time())).fetchone()
    return row["hash"] if row else None


def require_admin(request: Request) -> str:
    s = session_of(request)
    if not s:
        raise HTTPException(401, "sign in first")
    return s


def start_session(resp: Response, passkey_id: str) -> None:
    tok = secrets.token_urlsafe(32)
    now = time.time()
    with closing(db()) as c:
        c.execute("DELETE FROM sessions WHERE expires < ?", (now,))
        c.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (sha(tok), now, now + SESSION_DAYS * 86400, passkey_id))
    resp.set_cookie(COOKIE, tok, max_age=SESSION_DAYS * 86400, path="/", secure=SECURE, httponly=True,
                    samesite="strict")


class Challenges:
    """Pending WebAuthn challenges, in memory (one process), short-lived and capped."""
    def __init__(self, cap: int = 500):
        self.cap, self.items = cap, {}

    def add(self, kind: str, challenge: bytes, **extra) -> str:
        now = time.time()
        self.items = {k: v for k, v in self.items.items() if v["expires"] > now}
        if len(self.items) >= self.cap:
            raise HTTPException(429, "too many sign-in attempts; try again in a few minutes")
        cid = secrets.token_urlsafe(16)
        self.items[cid] = {"kind": kind, "challenge": challenge, "expires": now + CHALLENGE_S, **extra}
        return cid

    def take(self, cid: str, kind: str) -> dict:
        ch = self.items.pop(cid, None)
        if not ch or ch["kind"] != kind or ch["expires"] < time.time():
            raise HTTPException(400, "this sign-in request expired; try again")
        return ch


CHALLENGES = Challenges()


# ----------------------------------------------------------------------------- voice server
def tts_client(timeout: float = 30) -> httpx.AsyncClient:
    token = TTS_TOKEN or (TTS_TOKEN_FILE.read_text().strip() if TTS_TOKEN_FILE.is_file() else "")
    if not token:
        raise HTTPException(500, "no voice-server token: set TTS_TOKEN or TTS_TOKEN_FILE")
    return httpx.AsyncClient(base_url=TTS_URL, timeout=httpx.Timeout(timeout, connect=10),
                             headers={"Authorization": f"Bearer {token}"})


def upstream_error(e: Exception) -> HTTPException:
    if isinstance(e, httpx.HTTPStatusError):
        try:
            detail = e.response.json().get("detail", e.response.text)
        except ValueError:
            detail = e.response.text
        code = e.response.status_code
        return HTTPException(code if code in (400, 404, 409, 422) else 502, f"voice server: {detail}")
    return HTTPException(503, "the voice server is not reachable")


async def tts_call(method: str, path: str, timeout: float = 30, **kw):
    try:
        async with tts_client(timeout) as c:
            r = await c.request(method, path, **kw)
            r.raise_for_status()
            return r
    except (httpx.HTTPError, OSError) as e:
        raise upstream_error(e)


# ----------------------------------------------------------------------------- jobs
JOBS: dict[str, dict] = {}


def start_job(kind: str, coro) -> dict:
    now = time.time()
    for k in [k for k, j in JOBS.items() if j["state"] != "running" and now - j["started"] > 3600]:
        del JOBS[k]
    job = {"id": uuid.uuid4().hex, "kind": kind, "state": "running", "started": now}
    JOBS[job["id"]] = job

    async def run():
        try:
            job["result"] = await coro
            job["state"] = "done"
        except HTTPException as e:
            job.update(state="error", error=e.detail)
        except Exception as e:          # never leave a job hanging
            job.update(state="error", error=f"unexpected error: {e!r}")
        job["finished"] = time.time()

    job["_task"] = asyncio.create_task(run())
    return job


def job_view(job: dict) -> dict:
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    out["elapsed_s"] = round((job.get("finished") or time.time()) - job["started"], 1)
    return out


def clip_view(row) -> dict:
    return {"id": row["id"], "voice": row["voice"], "text": row["text"], "created": row["created"],
            "duration_s": row["duration"], "audio": f"/api/admin/clips/{row['id']}.wav"}


async def speak(voice: str, text: str) -> dict:
    cid = uuid.uuid4().hex
    path = CLIPS / f"{cid}.wav"
    try:
        async with tts_client(timeout=900) as c:
            async with c.stream("POST", "/tts", json={"text": text, "voice": voice}) as r:
                if r.status_code >= 400:
                    await r.aread()
                    r.raise_for_status()
                dur = float(r.headers.get("x-audio-duration") or 0) or None
                with open(path, "wb") as f:
                    async for chunk in r.aiter_bytes():
                        f.write(chunk)
    except (httpx.HTTPError, OSError) as e:
        path.unlink(missing_ok=True)
        raise upstream_error(e)
    with closing(db()) as c:
        c.execute("INSERT INTO clips VALUES (?, ?, ?, ?, ?)", (cid, voice, text, time.time(), dur))
        old = c.execute("SELECT id FROM clips ORDER BY created DESC LIMIT -1 OFFSET ?", (MAX_CLIPS,)).fetchall()
        for row in old:
            (CLIPS / f"{row['id']}.wav").unlink(missing_ok=True)
            c.execute("DELETE FROM clips WHERE id=?", (row["id"],))
        return clip_view(c.execute("SELECT * FROM clips WHERE id=?", (cid,)).fetchone())


async def enroll(name: str, filename: str, data: bytes, content_type: str, transcript: str,
                 description: str) -> dict:
    form = {"name": name, "description": description, "consent": "true", "replace": "false"}
    if transcript:
        form["transcript"] = transcript
    r = await tts_call("POST", "/voices", timeout=300, data=form,
                       files={"audio": (filename, data, content_type)})
    return r.json()


# ----------------------------------------------------------------------------- app
@asynccontextmanager
async def lifespan(app):
    init_db()
    if passkey_count() == 0:
        print("[admin] no passkeys yet: create a setup link with `python app.py setup-link`", flush=True)
    yield


app = FastAPI(title="voice-tts admin", lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)


CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' blob:; "
       "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")


@app.middleware("http")
async def guard(request: Request, call_next):
    """Cookies are SameSite=Strict; on top of that, refuse any state-changing request that does not
    come from this admin's own pages. Also sets the security headers on every response."""
    # Passkeys and cookies belong to one hostname, and localhost and 127.0.0.1 are different hostnames. When the
    # configured origin is a loopback name and the page was opened on another loopback name, send the browser to
    # the configured one (the #fragment of a setup link survives the redirect). Never done for real hostnames,
    # so a reverse proxy that rewrites Host cannot cause a loop.
    host = request.headers.get("host", "")
    if (ORIGIN_IS_LOOPBACK and host != ORIGIN_NETLOC and host.rsplit(":", 1)[0] in LOOPBACK
            and request.method in ("GET", "HEAD")):
        return RedirectResponse(ORIGIN + request.url.path + (f"?{request.url.query}" if request.url.query else ""),
                                status_code=307)
    if request.method not in ("GET", "HEAD") and request.headers.get("origin") != ORIGIN:
        return JSONResponse({"detail": f"cross-origin request refused: open the admin at {ORIGIN} "
                                       f"(this page was opened at {request.headers.get('origin') or host})"},
                            status_code=403)
    resp = await call_next(request)
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---- auth
class SetupIn(BaseModel):
    setup_token: str | None = None


class CredentialIn(BaseModel):
    id: str = Field(max_length=100)
    credential: dict
    name: str = Field("", max_length=60)


@app.get("/api/auth/state")
async def auth_state(request: Request):
    return {"signed_in": session_of(request) is not None, "has_passkeys": passkey_count() > 0}


@app.post("/api/auth/register/options")
async def register_options(body: SetupIn, request: Request):
    if not session_of(request) and not setup_token_valid(body.setup_token):
        raise HTTPException(403, "this setup link is invalid or has expired")
    with closing(db()) as c:
        existing = [PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["id"]))
                    for r in c.execute("SELECT id FROM passkeys")]
    opts = generate_registration_options(
        rp_id=RP_ID, rp_name=RP_NAME, user_id=USER_ID, user_name="admin", user_display_name="Administrator",
        exclude_credentials=existing,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED, require_resident_key=True,
            user_verification=UserVerificationRequirement.REQUIRED))
    cid = CHALLENGES.add("register", opts.challenge, setup_token=body.setup_token)
    return {"id": cid, "options": json.loads(options_to_json(opts))}


@app.post("/api/auth/register/verify")
async def register_verify(body: CredentialIn, request: Request):
    ch = CHALLENGES.take(body.id, "register")
    signed_in = session_of(request) is not None
    if not signed_in and not setup_token_valid(ch.get("setup_token")):
        raise HTTPException(403, "this setup link is invalid or has expired")
    try:
        v = verify_registration_response(credential=body.credential, expected_challenge=ch["challenge"],
                                         expected_rp_id=RP_ID, expected_origin=ORIGIN,
                                         require_user_verification=True)
    except Exception as e:
        raise HTTPException(400, f"passkey was not accepted: {e}")
    pid = bytes_to_base64url(v.credential_id)
    name = body.name.strip() or time.strftime("Passkey added %Y-%m-%d")
    with closing(db()) as c:
        c.execute("INSERT OR REPLACE INTO passkeys VALUES (?, ?, ?, ?, ?, NULL)",
                  (pid, v.credential_public_key, v.sign_count, name, time.time()))
        if ch.get("setup_token"):
            c.execute("DELETE FROM setup_tokens WHERE hash=?", (sha(ch["setup_token"]),))   # one use
    resp = JSONResponse({"ok": True, "passkey": {"id": pid, "name": name}})
    if not signed_in:
        start_session(resp, pid)
    return resp


@app.post("/api/auth/login/options")
async def login_options():
    opts = generate_authentication_options(rp_id=RP_ID, user_verification=UserVerificationRequirement.REQUIRED)
    cid = CHALLENGES.add("login", opts.challenge)
    return {"id": cid, "options": json.loads(options_to_json(opts))}


@app.post("/api/auth/login/verify")
async def login_verify(body: CredentialIn):
    ch = CHALLENGES.take(body.id, "login")
    with closing(db()) as c:
        row = c.execute("SELECT * FROM passkeys WHERE id=?", (body.credential.get("id", ""),)).fetchone()
    if not row:
        raise HTTPException(401, "that passkey is not registered here")
    try:
        v = verify_authentication_response(credential=body.credential, expected_challenge=ch["challenge"],
                                           expected_rp_id=RP_ID, expected_origin=ORIGIN,
                                           credential_public_key=row["public_key"],
                                           credential_current_sign_count=row["sign_count"],
                                           require_user_verification=True)
    except Exception as e:
        raise HTTPException(401, f"sign-in failed: {e}")
    with closing(db()) as c:
        c.execute("UPDATE passkeys SET sign_count=?, last_used=? WHERE id=?", (v.new_sign_count, time.time(), row["id"]))
    resp = JSONResponse({"ok": True})
    start_session(resp, row["id"])
    return resp


@app.post("/api/auth/logout")
async def logout(request: Request, everywhere: bool = False):
    s = session_of(request)
    with closing(db()) as c:
        if s and everywhere:
            c.execute("DELETE FROM sessions")
        elif s:
            c.execute("DELETE FROM sessions WHERE hash=?", (s,))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/", secure=SECURE, httponly=True, samesite="strict")
    return resp


# ---- passkeys
@app.get("/api/admin/passkeys")
async def list_passkeys(_=Depends(require_admin)):
    with closing(db()) as c:
        return [{"id": r["id"], "name": r["name"], "created": r["created"], "last_used": r["last_used"]}
                for r in c.execute("SELECT * FROM passkeys ORDER BY created")]


@app.delete("/api/admin/passkeys/{pid}")
async def delete_passkey(pid: str, _=Depends(require_admin)):
    with closing(db()) as c:
        if c.execute("SELECT count(*) FROM passkeys").fetchone()[0] <= 1:
            raise HTTPException(400, "can't remove your only passkey; add another one first")
        if not c.execute("DELETE FROM passkeys WHERE id=?", (pid,)).rowcount:
            raise HTTPException(404, "no such passkey")
        c.execute("DELETE FROM sessions WHERE passkey=?", (pid,))
    return {"deleted": pid}


# ---- voice server
@app.get("/api/admin/status")
async def status(_=Depends(require_admin)):
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"{TTS_URL}/health")
            return {"online": r.status_code == 200, **r.json()}
    except (httpx.HTTPError, OSError, ValueError):
        return {"online": False}


@app.get("/api/admin/voices")
async def voices(_=Depends(require_admin)):
    return (await tts_call("GET", "/voices")).json()


@app.post("/api/admin/voices")
async def add_voice(name: str = Form(...), audio: UploadFile = File(...), transcript: str = Form(""),
                    description: str = Form(""), consent: bool = Form(False), _=Depends(require_admin)):
    name = name.strip().lower()
    if not NAME_RE.match(name):
        raise HTTPException(400, "name: lowercase letters, digits, - or _ (up to 40, starting with a letter or digit)")
    if not consent:
        raise HTTPException(400, "confirm that the speaker agreed to having their voice cloned")
    if len(transcript) > 2000 or len(description) > 300:
        raise HTTPException(400, "transcript or description too long")
    data = await audio.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "audio file too large (25 MB max; 10-20 seconds is all it needs)")
    if not data:
        raise HTTPException(400, "the audio file is empty")
    job = start_job("enroll", enroll(name, audio.filename or "upload", data,
                                     audio.content_type or "application/octet-stream",
                                     transcript.strip(), description.strip()))
    return job_view(job)


class VoicePatch(BaseModel):
    description: str | None = Field(None, max_length=300)
    public: bool | None = None
    public_label: str | None = Field(None, max_length=40)
    public_description: str | None = Field(None, max_length=300)


@app.patch("/api/admin/voices/{name}")
async def patch_voice(name: str, body: VoicePatch, _=Depends(require_admin)):
    if not NAME_RE.match(name):
        raise HTTPException(404, "no such voice")
    return (await tts_call("PATCH", f"/voices/{name}", json=body.model_dump(exclude_none=True))).json()


@app.delete("/api/admin/voices/{name}")
async def delete_voice(name: str, _=Depends(require_admin)):
    if not NAME_RE.match(name):
        raise HTTPException(404, "no such voice")
    return (await tts_call("DELETE", f"/voices/{name}")).json()


@app.get("/api/admin/voices/{name}/poems")
async def voice_poems(name: str, _=Depends(require_admin)):
    if not NAME_RE.match(name):
        raise HTTPException(404, "no such voice")
    d = (await tts_call("GET", "/poems", params={"voice": name, "lines": "true"})).json()
    for p in d["poems"]:
        p["audio"] = f"/api/admin/voices/{name}/poems/{p['id']}.wav"
    d["poems"].sort(key=lambda p: p.get("created") or "", reverse=True)
    return d


@app.get("/api/admin/voices/{name}/poems/{pid}.wav")
async def voice_poem_audio(name: str, pid: str, request: Request, _=Depends(require_admin)):
    """Relays the voice server's file, Range requests included (Safari won't play audio without them)."""
    if not NAME_RE.match(name) or not POEM_RE.match(pid):
        raise HTTPException(404, "no such poem")
    headers = {"range": request.headers["range"]} if "range" in request.headers else {}
    client = tts_client(timeout=60)
    try:
        r = await client.send(client.build_request("GET", f"/poems/{name}/{pid}.wav", headers=headers), stream=True)
    except (httpx.HTTPError, OSError) as e:
        await client.aclose()
        raise upstream_error(e)
    if r.status_code >= 400:
        await r.aread(); await client.aclose()
        raise HTTPException(404 if r.status_code == 404 else 502, "no such poem" if r.status_code == 404 else "voice server error")

    async def body():
        try:
            async for chunk in r.aiter_bytes():
                yield chunk
        finally:
            await r.aclose(); await client.aclose()

    keep = {k: r.headers[k] for k in ("content-length", "content-range", "accept-ranges") if k in r.headers}
    return StreamingResponse(body(), status_code=r.status_code, media_type="audio/wav", headers=keep)


@app.get("/api/admin/readings")
async def readings(_=Depends(require_admin)):
    """Poems (with their text) from the voice server's libraries, to read aloud while recording a voice."""
    if time.time() - READINGS["at"] > 600:
        poems: list[dict] = []
        try:
            for v in (await tts_call("GET", "/voices")).json():
                d = (await tts_call("GET", "/poems", params={"voice": v["name"], "lines": "true"})).json()
                poems += [{"title": p.get("title", ""), "author": p.get("author", ""), "lines": p.get("lines") or []}
                          for p in d.get("poems", [])]
        except HTTPException:
            poems = []
        READINGS.update(at=time.time() if poems else 0, poems=poems[:400])
    return {"poems": READINGS["poems"] + BUNDLED}


READINGS: dict = {"at": 0, "poems": []}


# ---- speech
class SpeakIn(BaseModel):
    voice: str = Field(max_length=40)
    text: str = Field(min_length=1, max_length=MAX_TEXT)


@app.post("/api/admin/tts")
async def tts(body: SpeakIn, _=Depends(require_admin)):
    if not NAME_RE.match(body.voice):
        raise HTTPException(400, "bad voice name")
    if not body.text.strip():
        raise HTTPException(400, "type something to say")
    return job_view(start_job("tts", speak(body.voice, body.text.strip())))


@app.get("/api/admin/jobs/{jid}")
async def job(jid: str, _=Depends(require_admin)):
    if jid not in JOBS:
        raise HTTPException(404, "no such job (the server may have restarted)")
    return job_view(JOBS[jid])


@app.get("/api/admin/clips")
async def clips(_=Depends(require_admin)):
    with closing(db()) as c:
        return [clip_view(r) for r in c.execute("SELECT * FROM clips ORDER BY created DESC LIMIT 50")]


@app.get("/api/admin/clips/{cid}.wav")
async def clip_audio(cid: str, _=Depends(require_admin)):
    path = CLIPS / f"{cid}.wav"
    if not CLIP_RE.match(cid) or not path.is_file():
        raise HTTPException(404, "no such clip")
    return FileResponse(path, media_type="audio/wav", filename=f"speech-{cid[:8]}.wav",
                        content_disposition_type="inline")


@app.delete("/api/admin/clips/{cid}")
async def delete_clip(cid: str, _=Depends(require_admin)):
    if not CLIP_RE.match(cid):
        raise HTTPException(404, "no such clip")
    with closing(db()) as c:
        c.execute("DELETE FROM clips WHERE id=?", (cid,))
    (CLIPS / f"{cid}.wav").unlink(missing_ok=True)
    return {"deleted": cid}


# ----------------------------------------------------------------------------- entry points (see cli.py)
def serve(host: str, port: int, reload: bool = False) -> None:
    import uvicorn
    print(f"[admin] open {ORIGIN}   (listening on {host}:{port})", flush=True)
    # reload needs an import string; static/ is read from disk per request, so only .py edits restart
    uvicorn.run("voice_tts_admin.app:app" if reload else app, host=host, port=port, reload=reload,
                reload_dirs=[str(Path(__file__).parent)] if reload else None,
                proxy_headers=True, forwarded_allow_ips="127.0.0.1", server_header=False)


def print_setup_link() -> None:
    init_db()
    print(f"{ORIGIN}/#setup={new_setup_token()}")
    print(f"(one use, valid {SETUP_HOURS} h; {passkey_count()} passkey(s) registered so far)", file=sys.stderr)
