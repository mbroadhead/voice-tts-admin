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
            os.environ.setdefault(k.strip(), env_value(v))


def env_value(v: str) -> str:
    """A config/env value: a quoted value is taken as is; otherwise a ` #` comment after it is dropped."""
    v = v.strip()
    if v[:1] in ("'", '"') and v[0] in v[1:]:
        return v[1:v.index(v[0], 1)]
    return v.split(" #", 1)[0].split("\t#", 1)[0].strip()


_load_env_file()


def api_token() -> tuple[str, Path]:
    """The token shared by the engine and the admin, and the file it is read from when not set directly.
    TTS_API_TOKEN / TTS_API_TOKEN_FILE; the admin's older names TTS_TOKEN / TTS_TOKEN_FILE also work."""
    f = Path(os.environ.get("TTS_API_TOKEN_FILE") or os.environ.get("TTS_TOKEN_FILE") or ROOT / "config" / "api_token")
    tok = (os.environ.get("TTS_API_TOKEN") or os.environ.get("TTS_TOKEN") or "").strip()
    return (tok or (f.read_text().strip() if f.is_file() else "")), f
