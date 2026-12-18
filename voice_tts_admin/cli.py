"""Command line: `voice-tts-admin <command>`."""
from __future__ import annotations

import argparse, os, signal, subprocess, sys, time

from . import ROOT


def cmd_serve(a):
    from . import app
    app.serve(a.host, a.port, a.reload)


def cmd_setup_link(a):
    from . import app
    app.print_setup_link()


def cmd_engine(a):
    import uvicorn
    from .engine.server import build_app
    shown = "127.0.0.1" if a.host in ("0.0.0.0", "::") else a.host
    uvicorn.run(build_app(public_url=os.environ.get("TTS_PUBLIC_URL") or f"http://{shown}:{a.port}"),
                host=a.host, port=a.port, log_level="info")


def cmd_download_models(a):
    """Fetch the TTS model and the speech-to-text model into cache/hf (resumable; safe to re-run)."""
    from .engine import core as E
    from huggingface_hub import snapshot_download
    for repo in (E.MODEL_ID, E.ASR_MODEL):
        print(f"downloading {repo} ...", flush=True)
        path = snapshot_download(repo)
        print(f"  ok: {path}", flush=True)


def cmd_doctor(a):
    """Check the machine can run the engine: device, memory, then (if a voice exists) a timed synthesis."""
    import shutil, torch
    from .engine import core as E
    dev = E.pick_device()
    print(f"python {sys.version.split()[0]} · torch {torch.__version__} · device {dev} ({E.describe_device(dev)})")
    print(f"dtype {E.pick_dtype(dev)} · ffmpeg {'found' if shutil.which('ffmpeg') else 'MISSING (macOS: brew install ffmpeg)'}")
    try:
        import mcp  # noqa: F401
        print("MCP: installed (served at /mcp)")
    except ImportError:
        print("MCP: not installed (optional: ./install.sh --mcp, or pip install '.[mcp]')")
    x = torch.randn(256, 256, device=dev, dtype=E.pick_dtype(dev))
    ok = bool(torch.isfinite(x @ x).all())
    print(f"matmul on {dev}: {'ok' if ok else 'NON-FINITE RESULT; try TTS_DTYPE=float32'}")
    eng = E.Engine()
    print(f"loading {eng.model_id} ...", flush=True)
    print(f"  loaded in {eng.load():.1f}s · memory {E.memory_gb(dev) or 0:.1f} GB")
    voices = E.list_voices()
    name = a.voice or (voices[0]["name"] if voices else None)
    if not name:
        print("no voice enrolled yet: add one in the admin (Voices tab), then re-run for a speed test")
        return
    text = "The quick brown fox jumps over the lazy dog. Then it took a short nap in the warm afternoon sun."
    eng.synth(["Warm up."], name)
    t = time.time()
    wav = eng.synth([text], name)[0]
    took, dur = time.time() - t, len(wav) / E.SR
    print(f"voice {name}: {dur:.1f}s of audio in {took:.1f}s ({dur/took:.2f}x real time) · peak memory {E.memory_gb(dev) or 0:.1f} GB")
    import numpy as np
    print("audio looks sane" if np.isfinite(wav).all() and np.abs(wav).max() > 0.01 else "WARNING: audio is silent or non-finite")


def cmd_mcp_add(a):
    """Register this engine's MCP endpoint with Claude Code, using the port and token from config/env."""
    port = int(os.environ.get("TTS_PORT", "8765"))
    tok = os.environ.get("TTS_API_TOKEN") or ""
    f = os.environ.get("TTS_API_TOKEN_FILE") or str(ROOT / "config" / "api_token")
    if not tok and os.path.isfile(f):
        tok = open(f).read().strip()
    if not tok:
        sys.exit(f"no API token: set TTS_API_TOKEN or create {f} (install.sh does this)")
    cmd = ["claude", "mcp", "add", "--transport", "http", "--scope", a.scope, a.name,
           f"http://127.0.0.1:{port}/mcp", "--header", f"Authorization: Bearer {tok}"]
    try:
        sys.exit(subprocess.call(cmd))
    except FileNotFoundError:
        sys.exit("the claude command is not on PATH; install Claude Code first")


def cmd_start(a):
    """Run the engine and the admin together (foreground; Ctrl-C stops both)."""
    eng = subprocess.Popen([sys.executable, "-m", "voice_tts_admin", "engine"])
    def stop(*_):
        eng.terminate()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    try:
        from . import app
        app.serve(a.host, a.port, a.reload)
    finally:
        eng.terminate()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="voice-tts-admin", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    def add(name, fn, help, host=None, port=None):
        p = sub.add_parser(name, help=help)
        if port:
            p.add_argument("--host", default=host)
            p.add_argument("--port", type=int, default=port)
        p.set_defaults(fn=fn)
        return p
    add("serve", cmd_serve, "run the admin web app", os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8800"))) \
        .add_argument("--reload", action="store_true", help="restart the admin when its Python code changes (development)")
    add("engine", cmd_engine, "run the speech engine (REST API)", os.environ.get("TTS_HOST", "127.0.0.1"), int(os.environ.get("TTS_PORT", "8765")))
    add("start", cmd_start, "run engine + admin together in the foreground", os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8800"))) \
        .add_argument("--reload", action="store_true", help="restart the admin (not the engine) when its code changes")
    p = add("mcp-add", cmd_mcp_add, "register the engine's MCP endpoint with Claude Code (port and token from config/env)")
    p.add_argument("--name", default="voice-tts")
    p.add_argument("--scope", default="user", choices=("local", "user", "project"))
    add("setup-link", cmd_setup_link, "print a one-time link that registers the first passkey")
    add("download-models", cmd_download_models, "download the TTS and speech-to-text models")
    add("doctor", cmd_doctor, "check this machine can run the engine; time a synthesis").add_argument("--voice")
    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
