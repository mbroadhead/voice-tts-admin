"""What the REST routes and the MCP tools share: synthesis to files (with fit-to-duration), and timed transcription."""
from __future__ import annotations

import os, time, uuid
from pathlib import Path

import anyio
import numpy as np
import soundfile as sf

from .. import ROOT
from . import core as E

MAX_TEXT = 5000
MAX_SEGMENTS = 100
MAX_FIT_SPEEDUP = 1.3            # a cue is sped up by at most this much to fit its slot
FILE_TTL_HOURS = float(os.environ.get("TTS_FILE_TTL_HOURS", "24"))
MAX_TRANSCRIBE_MIN = float(os.environ.get("TTS_MAX_TRANSCRIBE_MIN", "60"))


class ServiceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def change_tempo(path: Path, tempo: float) -> None:
    """Pitch-preserving tempo change in place (tempo > 1 = faster)."""
    if abs(tempo - 1.0) < 1e-3:
        return
    tmp = path.with_suffix(".tmp.wav")
    E.ffmpeg("-i", str(path), "-filter:a", f"atempo={tempo:.4f}", str(tmp))
    os.replace(tmp, path)


class Service:
    def __init__(self, engine, out_dir: Path, public_url: str, media_dirs: list[Path] | None = None):
        self.engine = engine
        self.out_dir = out_dir
        self.public_url = public_url.rstrip("/")
        self.media_dirs = [d.resolve() for d in (media_dirs or [])]

    # ---- voices
    def resolve_voice(self, name: str | None) -> str:
        voices = [v["name"] for v in E.list_voices()]
        name = name or os.environ.get("TTS_DEFAULT_VOICE") or (voices[0] if len(voices) == 1 else None)
        if not name:
            raise ServiceError(f"say which voice to use. Known voices: {voices}")
        try:
            E.voice_dir(name)
        except KeyError:
            raise ServiceError(f"unknown voice '{name}'. Known voices: {voices}", 404)
        return name

    # ---- synthesis
    def write_output(self, wav: np.ndarray, speed: float = 1.0, max_duration: float | None = None) -> dict:
        fid = uuid.uuid4().hex
        path = self.out_dir / f"{fid}.wav"
        sf.write(path, wav, E.SR)
        natural = len(wav) / E.SR
        tempo, fits = speed, None
        if max_duration:
            needed = (natural / speed) / max_duration
            if needed > 1.0:
                tempo = speed * min(needed, MAX_FIT_SPEEDUP)
            fits = natural / tempo <= max_duration + 0.05
        change_tempo(path, tempo)
        meta = {"file_id": fid, "url": f"{self.public_url}/files/{fid}.wav", "path": str(path),
                "duration_s": round(sf.info(path).duration, 3), "sample_rate": E.SR,
                "tempo_applied": round(tempo, 3)}
        if max_duration:
            meta.update(max_duration_s=max_duration, fits=fits)
        return meta

    def cleanup(self) -> None:
        cutoff = time.time() - FILE_TTL_HOURS * 3600
        for f in self.out_dir.glob("*.wav"):
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)

    async def synth(self, texts: list[str], voice: str | None, language: str = "English", seed: int | None = None,
                    speed: float = 1.0, max_durations: list[float | None] | None = None) -> list[dict]:
        voice = self.resolve_voice(voice)
        if not 0.5 <= speed <= 2.0:
            raise ServiceError("speed must be between 0.5 and 2.0")
        if any(not t.strip() for t in texts):
            raise ServiceError("empty text")
        if any(len(t) > MAX_TEXT for t in texts):
            raise ServiceError(f"text longer than {MAX_TEXT} characters; split it into segments")
        max_durations = max_durations or [None] * len(texts)
        if any(m is not None and m <= 0 for m in max_durations):
            raise ServiceError("max_duration must be positive")
        t0 = time.time()
        wavs = await anyio.to_thread.run_sync(
            lambda: self.engine.synth(texts, voice, language=language, seed=seed))
        metas = [await anyio.to_thread.run_sync(lambda w=w, m=m: self.write_output(w, speed, m))
                 for w, m in zip(wavs, max_durations)]
        await anyio.to_thread.run_sync(self.cleanup)
        print(f"[tts] voice={voice} items={len(texts)} audio={sum(len(w) for w in wavs)/E.SR:.1f}s "
              f"gen={time.time()-t0:.1f}s", flush=True)
        return metas

    # ---- transcription
    def media_path(self, path: str) -> Path:
        """A file on this machine, but only inside the allowed media folders (TTS_MEDIA_DIRS)."""
        if not self.media_dirs:
            raise ServiceError("no media folders are configured (set TTS_MEDIA_DIRS), or upload the file instead")
        p = Path(path).expanduser().resolve()
        if not any(p == d or d in p.parents for d in self.media_dirs):
            raise ServiceError("that file is outside the allowed media folders: " + ", ".join(map(str, self.media_dirs)), 403)
        if not p.is_file():
            raise ServiceError(f"no such file: {p}", 404)
        return p

    async def transcribe(self, media: Path) -> dict:
        try:
            return await anyio.to_thread.run_sync(lambda: E.transcribe_timed(media, MAX_TRANSCRIBE_MIN))
        except ValueError as e:
            raise ServiceError(str(e))
