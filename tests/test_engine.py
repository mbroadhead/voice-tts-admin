"""Engine REST API with a fake model (no GPU, no downloads). Needs ffmpeg for the enrollment path."""
from __future__ import annotations

import importlib, io, shutil, wave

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
    from voice_tts_admin.engine import core, server
    core = importlib.reload(core)
    server = importlib.reload(server)
    server.ENGINE = FakeEngine()
    with TestClient(server.build_app(load_model=False)) as c:
        yield c


def test_auth_and_health(client):
    assert client.get("/health").json()["ok"] is True          # health needs no token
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
