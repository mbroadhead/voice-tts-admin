#!/usr/bin/env bash
# One-command setup: toolchain, Python environment, models, config. Nothing is left running unless you ask (--service).
#   ./install.sh                  everything (macOS Apple Silicon is the target; Linux works too)
#   ./install.sh --admin-only     just the web admin (the engine runs elsewhere; set TTS_URL/TTS_API_TOKEN in config/env)
#   ./install.sh --origin URL     the URL you will open the admin at (default http://localhost:8800)
#   ./install.sh --service        also install launchd (macOS) / systemd (Linux) units that start it at login
#                                 (default: no; the script ends with the command to start it yourself)
#   ./install.sh --skip-models    do not download models now (the engine downloads them on first start)
#   ./install.sh --uninstall-service   stop and remove the launchd/systemd units installed by --service, then exit
#   ./install.sh --mcp            also install the MCP extra, so AI agents can use the engine (dub video, replace audio)
#   ./install.sh --force          carry on even if the hardware check says the engine will not run
# Everything lives inside this folder (.tools/, .venv/, cache/, config/, data/, voices/). Safe to re-run.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0" 2>/dev/null || echo "$0")")"
ROOT=$PWD
UV_VERSION=0.14.0
PY_VERSION=3.12
ORIGIN=http://localhost:8800 ENGINE=1 SERVICE=0 MODELS=1 FORCE=0 UNINSTALL=0 MCP=0
while [ $# -gt 0 ]; do case $1 in
  --admin-only) ENGINE=0 ;; --service) SERVICE=1 ;; --uninstall-service) UNINSTALL=1 ;; --mcp) MCP=1 ;; --skip-models) MODELS=0 ;; --force) FORCE=1 ;;
  --origin) ORIGIN=${2:?--origin needs a URL}; shift ;;
  -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
  *) echo "unknown option: $1" >&2; exit 2 ;; esac; shift; done
ORIGIN=${ORIGIN%/}
say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

# ------------------------------------------------------------------ 0. --uninstall-service
if [ $UNINSTALL = 1 ]; then
  found=0
  for n in engine admin; do
    if [ "$(uname -s)" = Darwin ]; then
      plist="$HOME/Library/LaunchAgents/local.voice-tts-admin.$n.plist"
      launchctl bootout "gui/$(id -u)/local.voice-tts-admin.$n" 2>/dev/null && echo "stopped local.voice-tts-admin.$n"
      [ -f "$plist" ] && { rm "$plist"; echo "removed $plist"; found=1; }
    elif command -v systemctl >/dev/null; then
      unit="$HOME/.config/systemd/user/voice-tts-admin-$n.service"
      if [ -f "$unit" ]; then
        systemctl --user disable --now "voice-tts-admin-$n.service" 2>/dev/null || true
        rm "$unit"; echo "removed $unit"; found=1
      fi
    fi
  done
  [ "$(uname -s)" = Darwin ] || { command -v systemctl >/dev/null && systemctl --user daemon-reload; } || true
  [ $found = 1 ] && echo "Services removed. Your data, voices and models in $ROOT are untouched." || echo "No services were installed."
  exit 0
fi

# ------------------------------------------------------------------ 1. hardware check (before anything is downloaded)
OS=$(uname -s) ARCH=$(uname -m)
case "$OS-$ARCH" in
  Darwin-arm64)  UV_TRIPLE=aarch64-apple-darwin ;;
  Darwin-x86_64) UV_TRIPLE=x86_64-apple-darwin ;;
  Linux-x86_64)  UV_TRIPLE=x86_64-unknown-linux-gnu ;;
  Linux-aarch64) UV_TRIPLE=aarch64-unknown-linux-gnu ;;
  *) die "unsupported platform $OS $ARCH" ;;
esac
command -v curl >/dev/null || die "curl is required"

BLOCKERS=()
block() { BLOCKERS+=("$*"); }
free_gb=$(df -k . | awk 'NR==2{print int($4/1048576)}')
if [ $ENGINE = 1 ]; then
  say "Checking this machine can run the speech engine"
  [ "$free_gb" -ge 15 ] || block "only ${free_gb} GB of free disk; PyTorch and the models need about 15 GB"
  if [ "$OS" = Darwin ]; then
    macos=$(sw_vers -productVersion 2>/dev/null || echo 0); major=${macos%%.*}
    if [ "$ARCH" = x86_64 ] && [ "$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)" = 1 ]; then
      block "this shell is running under Rosetta, so the GPU is hidden. Open a native Terminal (not 'Open using Rosetta') and re-run"
    elif [ "$ARCH" = x86_64 ]; then
      block "Intel Mac: no usable GPU acceleration, and CPU speech is far slower than real time. Apple Silicon is required"
    fi
    [ "$major" -ge 13 ] || block "macOS $macos is too old; the GPU backend (MPS) needs macOS 13 or newer"
    [ "$major" -ge 14 ] || warn "macOS $macos: bfloat16 on the GPU needs macOS 14; if audio comes out wrong set TTS_DTYPE=float32 in config/env"
    mem_gb=$(( $(sysctl -n hw.memsize) / 1073741824 ))
    [ "$mem_gb" -ge 12 ] || block "${mem_gb} GB of unified memory; the 1.7B model needs about 8 GB on its own, so 16 GB or more is recommended and 12 GB the minimum"
    [ "$mem_gb" -ge 16 ] || warn "${mem_gb} GB of memory is tight; close other apps, 16 GB or more is comfortable"
  else
    if command -v nvidia-smi >/dev/null && vram=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null | sort -n | tail -1) && [ -n "$vram" ]; then
      [ "$vram" -ge 8000 ] || block "the NVIDIA GPU has $((vram / 1024)) GB of memory; at least 8 GB is needed"
    elif [ -e /dev/kfd ]; then
      block "an AMD GPU was found, but this installer installs the standard PyTorch build, which has no ROCm support. Use an NVIDIA GPU or a Mac"
    else
      block "no NVIDIA GPU found (and this is not a Mac). Speech on a CPU is far slower than real time"
    fi
    ram_gb=$(awk '/MemTotal/{print int($2/1048576)}' /proc/meminfo 2>/dev/null || echo 0)
    [ "$ram_gb" -ge 8 ] || block "${ram_gb} GB of RAM; at least 8 GB is needed"
  fi
else
  [ "$free_gb" -ge 2 ] || block "only ${free_gb} GB of free disk"
fi
if [ ${#BLOCKERS[@]} -gt 0 ]; then
  printf 'This machine does not look able to run the speech engine:\n' >&2
  printf '  - %s\n' "${BLOCKERS[@]}" >&2
  if [ $FORCE = 1 ]; then warn "continuing anyway because of --force"
  else
    printf 'Nothing was installed. Re-run with --force to try anyway, or --admin-only to install just the web admin\n' >&2
    printf '(the engine can then run on another machine).\n' >&2
    exit 1
  fi
fi

if [ $ENGINE = 1 ] && ! command -v ffmpeg >/dev/null; then
  if [ "$OS" = Darwin ] && command -v brew >/dev/null; then say "Installing ffmpeg (Homebrew)"; brew install ffmpeg
  else die "ffmpeg is required (macOS: install Homebrew from https://brew.sh, then re-run; Linux: your package manager)"; fi
fi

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
  EXTRAS=engine; [ $MCP = 1 ] && EXTRAS=engine,mcp
  "$UV" pip install --python .venv/bin/python -e ".[$EXTRAS]"
else
  say "Installing the admin"
  "$UV" pip install --python .venv/bin/python -e .
fi
VTA=.venv/bin/voice-tts-admin

# ------------------------------------------------------------------ 3. config
mkdir -p config data logs voices cache media
if [ ! -f config/env ]; then
  cat > config/env <<CFG
# Read by every voice-tts-admin command (variables already in the environment win).
# ADMIN_ORIGIN must be exactly what you type in the browser: passkeys are bound to its hostname.
ADMIN_ORIGIN=$ORIGIN
#HOST=127.0.0.1
#PORT=8800
#TTS_PORT=8765          # engine port; the admin follows it unless TTS_URL is set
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

# ------------------------------------------------------------------ 5. services (opt-in)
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
START=start; [ $ENGINE = 1 ] || START=serve
say "Installed. $([ $SERVICE = 1 ] && echo 'The services are running.' || echo 'Nothing is running yet.')"
if [ $SERVICE = 1 ]; then
  echo "Logs: $ROOT/logs/   (the first start downloads the model, unless already done: minutes; later starts load it in seconds)"
  echo "To stop and remove them later: ./install.sh --uninstall-service"
else
  echo "To start it (keep this terminal open; Ctrl-C stops it):"
  echo
  echo "    cd $ROOT && .venv/bin/voice-tts-admin $START"
  echo
  [ $ENGINE = 0 ] || echo "The engine loads its model first (minutes the first time, seconds after); then open the admin at $ORIGIN"
  echo "To have it start automatically at login instead, run: ./install.sh --service"
fi
echo
echo "First visit: open this one-time link to create your passkey (valid 24 h):"
"$VTA" setup-link
if [ $ENGINE = 1 ] && [ $MCP = 1 ]; then
  echo
  echo "MCP is on. Connect Claude Code to the engine (it must be running):"
  echo
  echo "    $ROOT/$VTA mcp-add      # uses TTS_PORT and the token from config/; --name to pick another name"
  echo
  echo "Put videos/audio you want transcribed in $ROOT/media (or set TTS_MEDIA_DIRS in config/env)."
fi
case "$ORIGIN" in http://localhost*) echo; echo "To use it from a phone, serve it over HTTPS (any reverse proxy, see the README) and re-run: ./install.sh --origin https://<your-host>" ;; esac
