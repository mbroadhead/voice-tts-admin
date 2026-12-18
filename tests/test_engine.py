"""Engine REST API with a fake model (no GPU, no downloads). Needs ffmpeg for the enrollment path."""
from __future__ import annotations

import importlib, io, shutil, wave
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
AUTH = {"Authorization": "Bearer secret"}


def wav_bytes(seconds=5.0, sr=24000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        t = np.arange(int(seconds * sr)) / sr
        w.writeframes((np.sin(2 * np.pi * 220 * t) * 8000).astype("<i2").tobytes())
    return buf.getvalue()


class FakeEngine:
    model, device, model_id = object(), "cpu", "fake"

    def synth(self, texts, voice, **kw):
        return [np.full(24000, 0.1, dtype=np.float32) for _ in texts]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TTS_VOICES_DIR", str(tmp_path / "voices"))
    monkeypatch.setenv("TTS_OUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("TTS_API_TOKEN", "secret")
    monkeypatch.setenv("TTS_MEDIA_DIRS", str(tmp_path / "media"))
    (tmp_path / "media").mkdir()
    from voice_tts_admin.engine import core, server
    core = importlib.reload(core)
    server = importlib.reload(server)
    server.ENGINE = FakeEngine()
    with TestClient(server.build_app(load_model=False), base_url="http://127.0.0.1:8765") as c:
        c.media = tmp_path / "media"
        yield c


def test_auth_and_health(client):
    h = client.get("/health").json()                           # health needs no token
    assert h["ok"] is True and {"model", "gpu", "dtype", "params", "memory_gb"} <= set(h)
    assert client.get("/voices").status_code == 401
    assert client.get("/voices", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/voices", headers=AUTH).json() == []


def test_voice_lifecycle_and_tts(client):
    files = {"audio": ("clip.wav", wav_bytes(), "audio/wav")}
    r = client.post("/voices", headers=AUTH, data={"name": "alice", "transcript": "hello there"}, files=files)
    assert r.status_code == 400 and "consent" in r.text                                   # consent required
    r = client.post("/voices", headers=AUTH, data={"name": "Bad Name", "transcript": "x", "consent": "true"}, files=files)
    assert r.status_code == 400
    r = client.post("/voices", headers=AUTH, data={"name": "alice", "transcript": "hello there", "consent": "true"}, files=files)
    assert r.status_code == 200 and r.json()["ref_seconds"] == 5.0
    short = {"audio": ("s.wav", wav_bytes(1.0), "audio/wav")}
    assert client.post("/voices", headers=AUTH, data={"name": "tiny", "transcript": "x", "consent": "true"}, files=short).status_code == 400
    assert client.post("/voices", headers=AUTH, data={"name": "alice", "consent": "true", "replace": "false"}, files=files).status_code == 409
    r = client.patch("/voices/alice", headers=AUTH, json={"public": True, "public_label": "Alice"})
    assert r.json()["public_label"] == "Alice"
    assert "public_label" not in client.patch("/voices/alice", headers=AUTH, json={"public": False}).json()
    r = client.post("/tts", headers=AUTH, json={"text": "Hello.", "voice": "alice"})
    assert r.status_code == 200 and r.headers["x-audio-duration"] == "1.000" and r.content[:4] == b"RIFF"
    assert client.post("/tts", headers=AUTH, json={"text": "Hello.", "voice": "ghost"}).status_code == 404
    assert client.get("/poems", headers=AUTH, params={"voice": "alice"}).json()["poems"] == []
    assert client.delete("/voices/alice", headers=AUTH).status_code == 200
    assert client.delete("/voices/alice", headers=AUTH).status_code == 404


def test_device_and_dtype_selection(monkeypatch):
    torch = pytest.importorskip("torch")
    from voice_tts_admin.engine import core
    monkeypatch.setenv("TTS_DEVICE", "mps")
    assert core.pick_device() == "mps"
    monkeypatch.setenv("TTS_DTYPE", "float16")
    assert core.pick_dtype("mps") is torch.float16
    monkeypatch.delenv("TTS_DTYPE"); monkeypatch.setenv("TTS_DEVICE", "cpu")
    assert core.pick_dtype("cpu") is torch.float32
    assert core.pick_dtype("mps") is torch.bfloat16


def enroll(client, name="alice"):
    files = {"audio": ("clip.wav", wav_bytes(), "audio/wav")}
    r = client.post("/voices", headers=AUTH, data={"name": name, "transcript": "hello there", "consent": "true"}, files=files)
    assert r.status_code == 200, r.text


def test_segments_fit_to_their_slot_and_files_are_downloadable(client):
    enroll(client)                       # the fake model speaks 1.0 s for any text
    segs = [{"id": "a", "text": "One.", "max_duration": 1.0},      # fits as is
            {"id": "b", "text": "Two.", "max_duration": 0.9},      # sped up ~1.11x
            {"id": "c", "text": "Three.", "max_duration": 0.5},    # would need 2x: capped at 1.3x, does not fit
            {"id": "d", "text": "Four."}]                          # no slot
    r = client.post("/tts/segments", headers=AUTH, json={"segments": segs})
    assert r.status_code == 200, r.text
    a, b, c, d = r.json()
    assert (a["id"], a["fits"], a["tempo_applied"]) == ("a", True, 1.0)
    assert b["fits"] is True and 1.1 < b["tempo_applied"] < 1.12 and b["duration_s"] <= 0.91
    assert c["fits"] is False and c["tempo_applied"] == 1.3 and 0.76 < c["duration_s"] < 0.78
    assert "fits" not in d
    # files: no token needed (random id), wav, and the id must look like one
    got = client.get(a["url"].replace("http://127.0.0.1:8765", ""))
    assert got.status_code == 200 and got.content[:4] == b"RIFF"
    assert client.get("/files/" + "0" * 32 + ".wav").status_code == 404
    assert client.get("/files/..%2Fsecret.wav").status_code == 404
    assert client.post("/tts/segments", headers=AUTH, json={"segments": []}).status_code == 422
    assert client.post("/tts", headers=AUTH, json={"text": "x", "speed": 3.0}).status_code == 400
    # the only voice is the default; two voices need an explicit choice
    assert client.post("/tts", headers=AUTH, json={"text": "Hello."}).status_code == 200
    enroll(client, "bob")
    r = client.post("/tts", headers=AUTH, json={"text": "Hello."})
    assert r.status_code == 400 and "which voice" in r.text


def test_transcribe_upload_and_media_folder(client, monkeypatch):
    from voice_tts_admin.engine import core
    seen = []
    def fake(path, max_minutes=60.0):
        seen.append(Path(path).name)
        return {"duration_s": 6.0, "segments": [{"start": 0.0, "end": 3.2, "text": "Hello."}, {"start": 3.2, "end": 6.0, "text": "Bye."}]}
    monkeypatch.setattr(core, "transcribe_timed", fake)
    r = client.post("/transcribe", headers=AUTH, files={"file": ("movie.mp4", b"not really a movie", "video/mp4")})
    assert r.status_code == 200 and r.json()["segments"][1]["text"] == "Bye."
    assert client.post("/transcribe", files={"file": ("a", b"x")}).status_code == 401


MCP_HEADERS = {**AUTH, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def rpc(client, method, params=None, id=1):
    r = client.post("/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def call(client, name, **args):
    res = rpc(client, "tools/call", {"name": name, "arguments": args})
    return "\n".join(c["text"] for c in res["content"] if c["type"] == "text")


def test_mcp_tools(client, monkeypatch):
    pytest.importorskip("mcp")
    import json
    from voice_tts_admin.engine import core
    assert client.get("/health").json()["mcp"] is True
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401   # token required
    init = rpc(client, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
    assert "transcribe_audio" in init["instructions"]
    names = {t["name"] for t in rpc(client, "tools/list")["tools"]}
    assert names == {"list_voices", "synthesize_speech", "synthesize_segments", "transcribe_audio"}
    enroll(client)
    assert json.loads(call(client, "list_voices"))[0]["name"] == "alice"
    one = json.loads(call(client, "synthesize_speech", text="Hello there.", voice="alice", max_duration=0.5))
    assert one["fits"] is False and one["path"].endswith(".wav")
    many = json.loads(call(client, "synthesize_segments", voice="alice",
                           segments=[{"id": "s1", "text": "One.", "max_duration": 2.0}, {"id": "s2", "text": "Two."}]))
    assert [m["id"] for m in many] == ["s1", "s2"] and many[0]["fits"] is True
    assert call(client, "synthesize_speech", text="x", voice="ghost").startswith("error: unknown voice")
    # transcription: only inside the allowed media folder
    monkeypatch.setattr(core, "transcribe_timed", lambda p, m=60.0: {"duration_s": 1.0, "segments": [{"start": 0, "end": 1, "text": "Hi."}]})
    (client.media / "clip.mp4").write_bytes(b"x")
    ok = json.loads(call(client, "transcribe_audio", path=str(client.media / "clip.mp4")))
    assert ok["segments"][0]["text"] == "Hi."
    assert call(client, "transcribe_audio", path="/etc/passwd").startswith("error: that file is outside")
    assert call(client, "transcribe_audio", path=str(client.media / "../../etc/passwd")).startswith("error:")
