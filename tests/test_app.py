"""End-to-end tests of the admin API with a software passkey (ES256, "none" attestation) and a fake
voice server. Run: pip install -e .[test] && pytest"""
from __future__ import annotations

import base64, hashlib, importlib, json, os, sys, time
from pathlib import Path

import cbor2
import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

ORIGIN = "https://admin.example.test"


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class SoftPasskey:
    """Just enough of a platform authenticator: user present + verified, discoverable, ES256."""
    def __init__(self, rp_id="admin.example.test"):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(16)
        self.rp_hash = hashlib.sha256(rp_id.encode()).digest()
        self.count = 0

    def _client_data(self, kind, challenge, origin):
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()

    def create(self, options, origin=ORIGIN):
        n = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        auth = (self.rp_hash + bytes([0x45]) + self.count.to_bytes(4, "big") + bytes(16)
                + len(self.cred_id).to_bytes(2, "big") + self.cred_id + cose)
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {"id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64u(self._client_data("webauthn.create", options["challenge"], origin)),
                             "attestationObject": b64u(att)}}

    def get(self, options, origin=ORIGIN):
        self.count += 1
        auth = self.rp_hash + bytes([0x05]) + self.count.to_bytes(4, "big")
        cd = self._client_data("webauthn.get", options["challenge"], origin)
        sig = self.key.sign(auth + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64u(cd), "authenticatorData": b64u(auth), "signature": b64u(sig),
                             "userHandle": b64u(b"voice-tts-admin")}}


def fake_voice_server(request: httpx.Request) -> httpx.Response:
    p, m = request.url.path, request.method
    if p == "/health":                                   # the only unauthenticated endpoint
        return httpx.Response(200, json={"ok": True, "voices": 1, "model": "Qwen/test-1.7B", "params": 1_700_000_000,
                                         "dtype": "bfloat16", "memory_gb": 5.1})
    assert request.headers["authorization"] == "Bearer test-token"
    if p == "/voices" and m == "GET":
        return httpx.Response(200, json=[{"name": "alice", "description": "first voice"}])
    if p == "/voices" and m == "POST":
        body = request.read()
        assert b'name="replace"\r\n\r\nfalse' in body and b'name="consent"\r\n\r\ntrue' in body
        return httpx.Response(200, json={"name": "newvoice", "transcript": "hello there", "ref_seconds": 12.0})
    if p == "/voices/alice" and m == "PATCH":
        return httpx.Response(200, json={"name": "alice", **json.loads(request.read())})
    if p == "/poems":
        assert request.url.params["voice"] == "alice" and request.url.params["lines"] == "true"
        return httpx.Response(200, json={"voice": "alice", "count": 1, "unplayed": 1, "pool_target": 3,
                                         "poems": [{"id": "ode-1234abcd", "title": "Ode", "author": "Keats",
                                                    "duration_s": 3.0, "plays": 0, "lines": ["O!"]}]})
    if p == "/poems/alice/ode-1234abcd.wav":
        if request.headers.get("range") == "bytes=0-1":
            return httpx.Response(206, content=b"RI", headers={"content-range": "bytes 0-1/12", "accept-ranges": "bytes"})
        return httpx.Response(200, content=b"RIFF....WAVE", headers={"accept-ranges": "bytes"})
    if p == "/tts":
        body = json.loads(request.read())
        if body["voice"] != "alice":
            return httpx.Response(404, json={"detail": f"unknown voice '{body['voice']}'"})
        assert body == {"text": "Hello world.", "voice": "alice"}
        return httpx.Response(200, content=b"RIFF....WAVE", headers={"x-audio-duration": "1.5"})
    return httpx.Response(404, json={"detail": "nope"})


@pytest.fixture()
def client(tmp_path, monkeypatch):
    (tmp_path / "tok").write_text("test-token\n")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TTS_API_TOKEN_FILE", str(tmp_path / "tok"))
    monkeypatch.setenv("ADMIN_ORIGIN", ORIGIN)
    monkeypatch.setenv("TTS_URL", "http://voice")
    from voice_tts_admin import app as appmod
    appmod = importlib.reload(appmod)
    real = httpx.AsyncClient
    monkeypatch.setattr(appmod.httpx, "AsyncClient",
                        lambda *a, **kw: real(*a, transport=httpx.MockTransport(fake_voice_server),
                                              **{**kw, "base_url": kw.get("base_url", "http://voice")}))
    from fastapi.testclient import TestClient
    with TestClient(appmod.app, base_url=ORIGIN, headers={"origin": ORIGIN}) as c:
        c.appmod = appmod
        yield c


def register(c, pk, setup_token=None, name="iPhone"):
    r = c.post("/api/auth/register/options", json={"setup_token": setup_token})
    if r.status_code != 200:
        return r
    o = r.json()
    assert o["options"]["authenticatorSelection"]["userVerification"] == "required"
    return c.post("/api/auth/register/verify", json={"id": o["id"], "credential": pk.create(o["options"]), "name": name})


def login(c, pk, origin=ORIGIN):
    o = c.post("/api/auth/login/options").json()
    return c.post("/api/auth/login/verify", json={"id": o["id"], "credential": pk.get(o["options"], origin)})


def wait_job(c, job):
    for _ in range(100):
        j = c.get(f"/api/admin/jobs/{job['id']}").json()
        if j["state"] != "running":
            return j
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_setup_login_and_guards(client):
    c = client
    assert c.get("/api/auth/state").json() == {"signed_in": False, "has_passkeys": False}
    assert c.get("/api/admin/voices").status_code == 401
    pk = SoftPasskey()
    assert register(c, pk, setup_token="made-up").status_code == 403          # no valid setup token
    tok = c.appmod.new_setup_token()
    r = register(c, pk, setup_token=tok)
    assert r.status_code == 200, r.text
    assert "__Host-session" in r.headers["set-cookie"] and "samesite=strict" in r.headers["set-cookie"].lower()
    assert c.get("/api/auth/state").json() == {"signed_in": True, "has_passkeys": True}
    c.post("/api/auth/logout")
    assert c.get("/api/admin/voices").status_code == 401
    assert register(c, SoftPasskey(), setup_token=tok).status_code == 403     # setup token is one-use
    assert login(c, pk, origin="https://evil.example").status_code == 401    # phishing origin rejected
    assert login(c, SoftPasskey()).status_code == 401                        # unknown passkey
    assert login(c, pk).status_code == 200
    assert c.get("/api/admin/voices").json()[0]["name"] == "alice"
    # cross-site writes refused even with a valid session
    assert c.post("/api/admin/tts", json={"voice": "alice", "text": "x"},
                  headers={"origin": "https://evil.example"}).status_code == 403
    # second passkey while signed in, then remove the first
    pk2 = SoftPasskey()
    assert register(c, pk2, name="Mac").status_code == 200
    keys = c.get("/api/admin/passkeys").json()
    assert [k["name"] for k in keys] == ["iPhone", "Mac"]
    assert c.delete(f"/api/admin/passkeys/{keys[0]['id']}").status_code == 200
    assert c.get("/api/admin/voices").status_code == 401                     # its sessions went with it
    assert login(c, pk).status_code == 401
    assert login(c, pk2).status_code == 200
    assert c.delete(f"/api/admin/passkeys/{keys[1]['id']}").status_code == 400   # never the last one


def test_voices_and_speech(client):
    c = client
    assert register(c, SoftPasskey(), setup_token=c.appmod.new_setup_token()).status_code == 200
    st = c.get("/api/admin/status").json()
    assert st["online"] is True and st["model"] == "Qwen/test-1.7B" and st["params"] == 1_700_000_000   # passed through for the UI
    # enrolling: consent required, name validated, then a background job
    files = {"audio": ("clip.m4a", b"\0" * 1000, "audio/mp4")}
    assert c.post("/api/admin/voices", data={"name": "newvoice"}, files=files).status_code == 400
    assert c.post("/api/admin/voices", data={"name": "Bad Name", "consent": "true"}, files=files).status_code == 400
    r = c.post("/api/admin/voices", data={"name": "newvoice", "consent": "true"}, files=files)
    assert r.status_code == 200, r.text
    j = wait_job(c, r.json())
    assert j["state"] == "done" and j["result"]["transcript"] == "hello there"
    r = c.patch("/api/admin/voices/alice", json={"public": True, "public_label": "Alice"})
    assert r.json()["public"] is True
    # the voice's poem library, with audio relayed (Range requests too, for Safari)
    d = c.get("/api/admin/voices/alice/poems").json()
    assert d["poems"][0]["audio"] == "/api/admin/voices/alice/poems/ode-1234abcd.wav"
    assert c.get(d["poems"][0]["audio"]).content == b"RIFF....WAVE"
    r = c.get(d["poems"][0]["audio"], headers={"range": "bytes=0-1"})
    assert r.status_code == 206 and r.headers["content-range"] == "bytes 0-1/12" and r.content == b"RI"
    assert c.get("/api/admin/voices/alice/poems/nope-1.wav").status_code == 404
    assert c.get("/api/admin/voices/alice/poems/..%2F..%2Fx.wav").status_code == 404
    # speaking: job, then the clip is listed and downloadable
    j = wait_job(c, c.post("/api/admin/tts", json={"voice": "alice", "text": " Hello world. "}).json())
    assert j["state"] == "done", j
    clip = j["result"]
    assert clip["duration_s"] == 1.5
    assert c.get(clip["audio"]).content == b"RIFF....WAVE"
    assert [x["id"] for x in c.get("/api/admin/clips").json()] == [clip["id"]]
    assert c.delete(f"/api/admin/clips/{clip['id']}").status_code == 200
    assert c.get(clip["audio"]).status_code == 404
    assert c.get("/api/admin/clips/..%2Fadmin.db.wav").status_code == 404
    # voice server errors come back as readable messages
    j = wait_job(c, c.post("/api/admin/tts", json={"voice": "ghost", "text": "Hello world."}).json())
    assert j["state"] == "error" and "voice server" in j["error"]


def test_ui_and_headers(client):
    r = client.get("/")
    assert r.status_code == 200 and "voice-tts admin" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"] and r.headers["x-content-type-options"] == "nosniff"
    assert client.get("/static/admin.js").status_code == 200
    assert client.get("/api/auth/state").headers["cache-control"] == "no-store"
    assert client.get("/api/admin/readings").status_code == 401


def test_readings(client):
    assert register(client, SoftPasskey(), setup_token=client.appmod.new_setup_token()).status_code == 200
    poems = client.get("/api/admin/readings").json()["poems"]
    assert poems[0]["lines"] == ["O!"] and "audio" not in poems[0]
    assert any(p["title"] == "Sonnet 18" for p in poems)       # bundled public-domain texts are always there


def test_http_localhost_uses_plain_cookie(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path)); monkeypatch.setenv("ADMIN_ORIGIN", "http://localhost:8800")
    from voice_tts_admin import app as appmod
    appmod = importlib.reload(appmod)
    assert appmod.RP_ID == "localhost" and appmod.COOKIE == "session" and appmod.SECURE is False


def test_loopback_aliases_redirect_to_the_configured_origin(tmp_path, monkeypatch):
    """localhost vs 127.0.0.1 are different hosts to a passkey; the admin sends you to the configured one."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path)); monkeypatch.setenv("ADMIN_ORIGIN", "http://localhost:8800")
    from voice_tts_admin import app as appmod
    appmod = importlib.reload(appmod)
    from fastapi.testclient import TestClient
    with TestClient(appmod.app, base_url="http://127.0.0.1:8800", follow_redirects=False) as c:
        r = c.get("/?x=1")
        assert r.status_code == 307 and r.headers["location"] == "http://localhost:8800/?x=1"
        assert c.get("/api/auth/state").headers["location"] == "http://localhost:8800/api/auth/state"
        r = c.post("/api/auth/logout", headers={"origin": "http://127.0.0.1:8800"})
        assert r.status_code == 403 and "http://localhost:8800" in r.json()["detail"]
    with TestClient(appmod.app, base_url="http://localhost:8800", follow_redirects=False) as c:
        assert c.get("/").status_code == 200


def test_no_redirect_for_a_real_hostname(tmp_path, monkeypatch):
    """Behind a reverse proxy that rewrites Host to 127.0.0.1 there must be no redirect (and so no loop)."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path)); monkeypatch.setenv("ADMIN_ORIGIN", "https://admin.example.test")
    from voice_tts_admin import app as appmod
    appmod = importlib.reload(appmod)
    from fastapi.testclient import TestClient
    with TestClient(appmod.app, base_url="http://127.0.0.1:8800", follow_redirects=False) as c:
        assert c.get("/").status_code == 200


def test_bundled_poems_are_complete():
    """Guards against truncated texts: the UI shows an excerpt, but the data must be the whole poem."""
    from voice_tts_admin.readings import BUNDLED
    counts = {p["title"]: len([line for line in p["lines"] if line]) for p in BUNDLED}
    assert counts["Sonnet 18"] == 14 and counts["Ozymandias"] == 14
    assert counts["I Wandered Lonely as a Cloud"] == 24 and counts["A Noiseless Patient Spider"] == 10
    assert counts["\u201cHope\u201d is the thing with feathers"] == 12


def test_env_file_values_drop_inline_comments():
    from voice_tts_admin import env_value
    assert env_value(" 9000   # engine port") == "9000"
    assert env_value("mps\t# device") == "mps"
    assert env_value('"a # not a comment"  # but this is') == "a # not a comment"
    assert env_value("'x'") == "x"
    assert env_value("http://h/#frag") == "http://h/#frag"
    assert env_value("") == ""


def test_start_warns_only_when_the_engine_dies_on_its_own(capsys):
    import subprocess, sys, threading
    from voice_tts_admin.cli import watch_engine
    def run(code, stopping=False):
        ev = threading.Event()
        if stopping:
            ev.set()
        watch_engine(subprocess.Popen([sys.executable, "-c", code], stderr=subprocess.DEVNULL), ev)
        return "WARNING" in capsys.readouterr().err
    assert run("raise SystemExit(1)")                                          # crash
    assert not run("import os, signal, time; os.kill(os.getpid(), signal.SIGINT); time.sleep(1)")  # Ctrl-C
    assert not run("raise SystemExit(1)", stopping=True)                       # we stopped it


def test_one_token_setting_serves_both_sides(tmp_path, monkeypatch):
    from voice_tts_admin import api_token
    for k in ("TTS_API_TOKEN", "TTS_TOKEN", "TTS_API_TOKEN_FILE", "TTS_TOKEN_FILE"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "t").write_text("from-file\n")
    monkeypatch.setenv("TTS_TOKEN_FILE", str(tmp_path / "t"))          # the admin's older name alone
    assert api_token() == ("from-file", tmp_path / "t")
    monkeypatch.setenv("TTS_TOKEN", "old")
    assert api_token()[0] == "old"
    monkeypatch.setenv("TTS_API_TOKEN", "new")                          # the documented name wins
    assert api_token()[0] == "new"
