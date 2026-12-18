"""Model loading, voice registry, enrollment and synthesis (Qwen3-TTS)."""
from __future__ import annotations

import json, os, re, shutil, subprocess, tempfile, threading, time
from pathlib import Path

from .. import ROOT

# Must be set before torch is imported: let MPS fall back to the CPU for ops it lacks, instead of failing.
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
os.environ.setdefault("HF_HOME", str(ROOT / "cache" / "hf"))
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")        # plain HTTPS downloads: Xet transfers have stalled in practice

import numpy as np
import soundfile as sf

VOICES_DIR = Path(os.environ.get("TTS_VOICES_DIR", ROOT / "voices"))
MODEL_ID = os.environ.get("TTS_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-Base")
ASR_MODEL = os.environ.get("TTS_ASR_MODEL", "openai/whisper-small.en")
SR = 24000
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
MIN_REF_S, MAX_REF_S = 3.0, 30.0
PUBLIC_FIELDS = ("public_label", "public_description")


# ----------------------------------------------------------------------------- device
def pick_device() -> str:
    """TTS_DEVICE wins; otherwise CUDA/ROCm if present, then Apple's MPS, then the CPU."""
    import torch
    if os.environ.get("TTS_DEVICE"):
        return os.environ["TTS_DEVICE"]
    if torch.cuda.is_available():
        return "cuda:0"
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def pick_dtype(device: str):
    """TTS_DTYPE wins. bfloat16 by default (fp16 can overflow to NaN on some backends); the CPU uses fp32."""
    import torch
    name = os.environ.get("TTS_DTYPE") or ("float32" if device == "cpu" else "bfloat16")
    return getattr(torch, name)


def describe_device(device: str) -> str:
    import torch
    if device.startswith("cuda"):
        return torch.cuda.get_device_name(0)
    return {"mps": "Apple GPU (MPS)", "cpu": "CPU"}.get(device, device)


def sync(device: str) -> None:
    import torch
    if device.startswith("cuda"):
        torch.cuda.synchronize()
    elif device == "mps":
        torch.mps.synchronize()


def free_cache(device: str) -> None:
    """Return the allocator's cached blocks to the system. Without this the cache keeps every request's peak;
    on Apple silicon that memory is shared with everything else, so the engine grows to fill the machine."""
    import torch
    if device.startswith("cuda"):
        torch.cuda.empty_cache()
    elif device == "mps":
        torch.mps.empty_cache()


def memory_gb(device: str) -> float | None:
    """Memory held by tensors on the accelerator, in GB (None on the CPU)."""
    import torch
    if device.startswith("cuda"):
        return torch.cuda.max_memory_allocated() / 1e9
    if device == "mps":
        return torch.mps.driver_allocated_memory() / 1e9
    return None


def current_memory_gb(device: str | None) -> float | None:
    """Memory held right now by tensors on the accelerator, in GB (None on the CPU or before the model loads)."""
    import torch
    if device and device.startswith("cuda"):
        return torch.cuda.memory_allocated() / 1e9
    if device == "mps":
        return torch.mps.current_allocated_memory() / 1e9
    return None


# ----------------------------------------------------------------------------- audio
def split_text(text: str, max_chars: int = 150) -> list[str]:
    """Group sentences into chunks of up to max_chars (a single long sentence stays whole)."""
    sents = [s for s in re.split(r"(?<=[.!?])\s+", " ".join(text.split())) if s]
    chunks, cur = [], ""
    for s in sents:
        if cur and len(cur) + 1 + len(s) > max_chars:
            chunks.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        chunks.append(cur)
    return chunks


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


# ----------------------------------------------------------------------------- voices
def list_voices() -> list[dict]:
    return [json.loads(f.read_text()) for f in sorted(VOICES_DIR.glob("*/meta.json"))]


def voice_dir(name: str) -> Path:
    d = VOICES_DIR / name
    if not NAME_RE.match(name) or not (d / "meta.json").is_file():
        raise KeyError(name)
    return d


_asr = None
_asr_lock = threading.Lock()


def _get_asr():
    global _asr
    from transformers import pipeline
    if _asr is None:
        _asr = pipeline("automatic-speech-recognition", model=ASR_MODEL, device="cpu")
    return _asr


def transcribe(wav_path: Path) -> str:
    """Whisper small.en on the CPU (keeps the accelerator free for TTS)."""
    import librosa
    with _asr_lock:
        y, _ = librosa.load(str(wav_path), sr=16000)
        return _get_asr()(y)["text"].strip()


def transcribe_timed(media_path: Path, max_minutes: float = 60.0) -> dict:
    """Transcribe any audio/video file (anything ffmpeg can read) into timed segments:
    {"duration_s", "segments": [{"start", "end", "text"}]}. English only (the small.en model)."""
    import librosa
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "audio.wav"
        try:
            ffmpeg("-i", str(media_path), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav))
        except FileNotFoundError:
            raise ValueError("ffmpeg is not installed on the server (macOS: brew install ffmpeg)")
        except subprocess.CalledProcessError:
            raise ValueError("could not read audio from that file")
        dur = sf.info(wav).duration
        if dur > max_minutes * 60:
            raise ValueError(f"{dur/60:.0f} minutes of audio; the limit is {max_minutes:g} (TTS_MAX_TRANSCRIBE_MIN)")
        y, _ = librosa.load(str(wav), sr=16000)
    with _asr_lock:
        out = _get_asr()(y, return_timestamps=True, chunk_length_s=30)
    segs = []
    for c in out.get("chunks", []):
        text = c["text"].strip()
        if not text:
            continue
        a, b = c["timestamp"]
        segs.append({"start": round(a or 0.0, 2), "end": round(b if b is not None else dur, 2), "text": text})
    return {"duration_s": round(dur, 2), "segments": segs}


def enroll_voice(name: str, audio_path: Path, transcript: str | None = None, description: str = "") -> dict:
    """Convert any ffmpeg-readable clip to 24 kHz mono, validate, transcribe if needed, store."""
    if not NAME_RE.match(name):
        raise ValueError("name must be lowercase letters, digits, - or _ (max 40, starting alphanumeric)")
    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=VOICES_DIR) as td:
        wav = Path(td) / "ref.wav"
        try:
            ffmpeg("-i", str(audio_path), "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", str(wav))
        except FileNotFoundError:
            raise ValueError("ffmpeg is not installed on the server (macOS: brew install ffmpeg)")
        except subprocess.CalledProcessError:
            raise ValueError("could not decode the audio file")
        dur = sf.info(wav).duration
        if not MIN_REF_S <= dur <= MAX_REF_S:
            raise ValueError(f"reference is {dur:.1f}s; use a clean 10-20 s clip ({MIN_REF_S:g}-{MAX_REF_S:g} s accepted)")
        auto = not transcript
        if auto:
            transcript = transcribe(wav)
        d = VOICES_DIR / name
        if d.exists():
            shutil.rmtree(d)
        d.mkdir()
        shutil.move(str(wav), d / "ref.wav")
    (d / "ref.txt").write_text(transcript.strip() + "\n")
    meta = {"name": name, "description": description, "mode": "icl (audio+transcript)",
            "ref_seconds": round(dur, 2), "transcript": transcript.strip(), "transcript_auto": auto,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S")}
    (d / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    return meta


def update_voice(name: str, description: str | None = None, public: bool | None = None,
                 public_label: str | None = None, public_description: str | None = None) -> dict:
    """Edit a voice's descriptive metadata. public=False clears the public_* fields; public=True needs a
    label (default: the name)."""
    f = voice_dir(name) / "meta.json"
    meta = json.loads(f.read_text())
    if description is not None:
        meta["description"] = description.strip()
    if public is False:
        for k in PUBLIC_FIELDS:
            meta.pop(k, None)
    elif public or meta.get("public_label"):
        meta["public_label"] = (public_label or meta.get("public_label") or name).strip()[:40]
        if public_description is not None:
            meta["public_description"] = public_description.strip()[:300]
        meta.setdefault("public_description", "")
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, indent=2) + "\n")
    os.replace(tmp, f)
    return meta


def delete_voice(name: str) -> None:
    shutil.rmtree(voice_dir(name))


# ----------------------------------------------------------------------------- engine
class Engine:
    def __init__(self, model_id: str = MODEL_ID, batch: int = 8):
        self.model_id = model_id
        self.batch = batch
        self.lock = threading.Lock()          # one accelerator: generations run one at a time
        self.model = None
        self.device = None
        self.dtype = None
        self.params = None                    # parameter count of the loaded model
        self._prompts: dict[tuple, object] = {}

    def load(self) -> float:
        from qwen_tts import Qwen3TTSModel
        t = time.time()
        self.device = pick_device()
        dtype = pick_dtype(self.device)
        self.model = Qwen3TTSModel.from_pretrained(self.model_id, device_map=self.device,
                                                   dtype=dtype, attn_implementation="sdpa")
        self.dtype = str(dtype).removeprefix("torch.")
        self.params = sum(p.numel() for p in self.model.model.parameters())
        return time.time() - t

    def _prompt(self, ref_wav: Path, ref_text: str | None):
        key = (str(ref_wav), ref_wav.stat().st_mtime, ref_text)   # re-enrolled voices invalidate
        if key not in self._prompts:
            self._prompts[key] = self.model.create_voice_clone_prompt(
                ref_audio=str(ref_wav), ref_text=ref_text, x_vector_only_mode=not ref_text)
        return self._prompts[key]

    def voice_prompt(self, name: str):
        d = voice_dir(name)
        text = (d / "ref.txt").read_text().strip() if (d / "ref.txt").is_file() else None
        return self._prompt(d / "ref.wav", text)

    def synth(self, texts: list[str], voice: str, *, language: str = "English", seed: int | None = None,
              pause: float = 0.35, max_chars: int = 150) -> list[np.ndarray]:
        """Synthesize independent texts with a named voice; all sentence chunks of all texts are batched."""
        import torch
        chunks, owner = [], []
        for i, t in enumerate(texts):
            for c in split_text(t, max_chars):
                chunks.append(c)
                owner.append(i)
        with self.lock:
            prompt = self.voice_prompt(voice)
            wavs = []
            for b in range(0, len(chunks), self.batch):
                part = chunks[b:b + self.batch]
                if seed is not None:
                    torch.manual_seed(seed + b)
                out, sr = self.model.generate_voice_clone(
                    text=part, language=[language] * len(part), voice_clone_prompt=prompt * len(part))
                assert sr == SR, sr
                wavs += [np.asarray(w, dtype=np.float32) for w in out]
                sync(self.device)
                free_cache(self.device)   # per batch: a long request otherwise stacks each batch's peak
        gap = np.zeros(int(pause * SR), dtype=np.float32)
        result = []
        for i in range(len(texts)):
            parts = [w for w, o in zip(wavs, owner) if o == i]
            pieces = [x for w in parts for x in (w, gap)][:-1] or [np.zeros(1, np.float32)]
            result.append(np.concatenate(pieces))
        return result
