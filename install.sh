#!/usr/bin/env bash
# One-command setup: toolchain, Python environment, models, config, background services.
#   ./install.sh                  everything (macOS Apple Silicon is the target; Linux works too)
#   ./install.sh --admin-only     just the web admin (the engine runs elsewhere; set TTS_URL/TTS_TOKEN in config/env)
#   ./install.sh --origin URL     the URL you will open the admin at (default http://localhost:8800)
#   ./install.sh --no-service     do not install launchd/systemd units; run `.venv/bin/voice-tts-admin start` yourself
#   ./install.sh --skip-models    do not download models now (the engine downloads them on first start)
# Everything lives inside this folder (.tools/, .venv/, cache/, config/, data/, voices/). Safe to re-run.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0" 2>/dev/null || echo "$0")")"
ROOT=$PWD
UV_VERSION=0.14.0
PY_VERSION=3.12
ORIGIN=http://localhost:8800 ENGINE=1 SERVICE=1 MODELS=1
while [ $# -gt 0 ]; do case $1 in
  --admin-only) ENGINE=0 ;; --no-service) SERVICE=0 ;; --skip-models) MODELS=0 ;;
  --origin) ORIGIN=${2:?--origin needs a URL}; shift ;;
  -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
  *) echo "unknown option: $1" >&2; exit 2 ;; esac; shift; done
ORIGIN=${ORIGIN%/}
say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

# ------------------------------------------------------------------ 1. platform
OS=$(uname -s) ARCH=$(uname -m)
case "$OS-$ARCH" in
  Darwin-arm64)  UV_TRIPLE=aarch64-apple-darwin ;;
  Darwin-x86_64) UV_TRIPLE=x86_64-apple-darwin; [ $ENGINE = 1 ] && warn "Intel Mac: no GPU acceleration; speech will be slow" ;;
  Linux-x86_64)  UV_TRIPLE=x86_64-unknown-linux-gnu ;;
  Linux-aarch64) UV_TRIPLE=aarch64-unknown-linux-gnu ;;
  *) die "unsupported platform $OS $ARCH" ;;
esac
command -v curl >/dev/null || die "curl is required"
if [ $ENGINE = 1 ] && ! command -v ffmpeg >/dev/null; then
  if [ "$OS" = Darwin ] && command -v brew >/dev/null; then say "Installing ffmpeg (Homebrew)"; brew install ffmpeg
  else die "ffmpeg is required (macOS: install Homebrew from https://brew.sh, then re-run; Linux: your package manager)"; fi
fi
if [ $ENGINE = 1 ] && [ "$OS" = Darwin ]; then
  mem_gb=$(( $(sysctl -n hw.memsize) / 1073741824 ))
  [ "$mem_gb" -ge 16 ] || warn "${mem_gb} GB of memory: the 1.7B model wants about 8 GB free; 16 GB or more is comfortable"
fi
free_gb=$(df -k . | awk 'NR==2{print int($4/1048576)}')
[ $ENGINE = 0 ] || [ "$free_gb" -ge 15 ] || warn "only ${free_gb} GB free; models and PyTorch need about 15 GB"

# ------------------------------------------------------------------ 2. uv + Python environment
export UV_CACHE_DIR="$ROOT/cache/uv" UV_PYTHON_INSTALL_DIR="$ROOT/.tools/pythons"
UV="$ROOT/.tools/uv/uv"
if [ ! -x "$UV" ] || ! "$UV" --version | grep -q " $UV_VERSION"; then
  say "Downloading uv $UV_VERSION into .tools/uv"
  mkdir -p .tools/uv
  curl -fsSL "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-$UV_TRIPLE.tar.gz" | tar -xz -C .tools/uv --strip-components=1
fi
if [ ! -x .venv/bin/python ]; then
  say "Creating the Python $PY_VERSION environment (.venv)"
  "$UV" python install "$PY_VERSION"
  "$UV" venv --python "$PY_VERSION" .venv
fi
if [ $ENGINE = 1 ]; then
  say "Installing the admin and the speech engine (PyTorch etc.: several GB, a few minutes)"
  "$UV" pip install --python .venv/bin/python -e '.[engine]'
else
  say "Installing the admin"
  "$UV" pip install --python .venv/bin/python -e .
fi
VTA=.venv/bin/voice-tts-admin

# ------------------------------------------------------------------ 3. config
mkdir -p config data logs voices cache
if [ ! -f config/env ]; then
  cat > config/env <<CFG
# Read by every voice-tts-admin command (variables already in the environment win).
# ADMIN_ORIGIN must be exactly what you type in the browser: passkeys are bound to its hostname.
ADMIN_ORIGIN=$ORIGIN
#HOST=127.0.0.1
#PORT=8800
#TTS_URL=http://127.0.0.1:8765
#TTS_MODEL=Qwen/Qwen3-TTS-12Hz-1.7B-Base
#TTS_DEVICE=mps          # mps | cuda:0 | cpu (default: best available)
#TTS_DTYPE=bfloat16      # bfloat16 | float16 | float32 (default: bfloat16; float32 on cpu)
CFG
  echo "wrote config/env"
elif [ "$ORIGIN" != "http://localhost:8800" ]; then
  sed -i.bak "s|^ADMIN_ORIGIN=.*|ADMIN_ORIGIN=$ORIGIN|" config/env && rm -f config/env.bak
fi
if [ $ENGINE = 1 ] && [ ! -f config/api_token ]; then
  (umask 077; .venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))' > config/api_token)
  echo "created config/api_token (shared by the engine and the admin)"
fi
[ $ENGINE = 1 ] || [ -f config/api_token ] || warn "put the engine's token in config/api_token and its URL in config/env as TTS_URL"
chmod 700 config

# ------------------------------------------------------------------ 4. models + check
if [ $ENGINE = 1 ] && [ $MODELS = 1 ]; then
  say "Downloading models (about 5 GB; resumable)"
  "$VTA" download-models
  say "Checking this machine (loads the model once)"
  "$VTA" doctor || warn "the check failed: see above. Try TTS_DTYPE=float32 or TTS_DEVICE=cpu in config/env"
fi

# ------------------------------------------------------------------ 5. services
install_unit() {   # template, destination
  sed "s|@ROOT@|$ROOT|g" "$1" > "$2"
}
if [ $SERVICE = 1 ]; then
  names=(admin); [ $ENGINE = 1 ] && names=(engine admin)
  if [ "$OS" = Darwin ]; then
    say "Installing launchd agents (they start now and at every login)"
    mkdir -p "$HOME/Library/LaunchAgents"
    for n in "${names[@]}"; do
      plist="$HOME/Library/LaunchAgents/local.voice-tts-admin.$n.plist"
      launchctl bootout "gui/$(id -u)/local.voice-tts-admin.$n" 2>/dev/null || true
      install_unit "deploy/launchd-$n.plist.in" "$plist"
      launchctl bootstrap "gui/$(id -u)" "$plist"
    done
  elif command -v systemctl >/dev/null; then
    say "Installing systemd user services"
    mkdir -p "$HOME/.config/systemd/user"
    for n in "${names[@]}"; do
      install_unit "deploy/systemd-$n.service.in" "$HOME/.config/systemd/user/voice-tts-admin-$n.service"
    done
    systemctl --user daemon-reload
    for n in "${names[@]}"; do systemctl --user enable voice-tts-admin-$n.service; systemctl --user restart voice-tts-admin-$n.service; done
  else
    warn "no launchd or systemd found; run: $ROOT/$VTA start"
  fi
fi

# ------------------------------------------------------------------ 6. done
say "Done"
sleep 2
echo "Open this one-time link to create your passkey (valid 24 h):"
echo
"$VTA" setup-link
echo
if [ $SERVICE = 1 ]; then echo "Logs: $ROOT/logs/   ·   the engine takes a minute to load its model after each start."
else echo "Start everything with: $ROOT/$VTA start"; fi
case "$ORIGIN" in http://localhost*) echo "To use it from a phone, serve it over HTTPS (any reverse proxy, see the README) and re-run: ./install.sh --origin https://<your-host>" ;; esac
