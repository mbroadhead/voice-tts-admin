"""Voice cloning text-to-speech with a web admin: a Qwen3-TTS engine plus a passkey-protected UI."""
import os
from pathlib import Path

__version__ = "0.2.0"

ROOT = Path(os.environ.get("VTA_HOME") or Path(__file__).resolve().parent.parent)


def _load_env_file() -> None:
    """Read ROOT/config/env (KEY=VALUE lines) into the environment without overriding what is already set,
    so launchd/systemd units and shells need no wiring beyond running the command."""
    f = ROOT / "config" / "env"
    if not f.is_file():
        return
    for line in f.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


_load_env_file()
