# Development tasks. `just` lists them.

vta := ".venv/bin/voice-tts-admin"

[private]
default:
    @just --list

# run engine + admin in the foreground (reuses a running engine); Ctrl-C stops both
start *args:
    {{vta}} start {{args}}

# run just the engine
engine:
    {{vta}} engine

# run just the admin, restarting it on code edits
dev:
    {{vta}} serve --reload

# stop the engine and admin, however they were started (not launchd services: see install.sh --uninstall-service)
stop:
    -pkill -INT -f "voice-tts-admin (engine|serve|start)"
    @sleep 2
    @pgrep -fl "voice-tts-admin (engine|serve|start)" || echo "stopped"

# what is running, and the engine's health
status:
    @pgrep -fl "voice-tts-admin (engine|serve|start)" || echo "nothing running"
    @curl -s -m 2 http://127.0.0.1:$(sed -n "s/^TTS_PORT=\([0-9]*\).*/\1/p" config/env 2>/dev/null | tail -1 | grep . || echo 8765)/health || echo "engine: not answering"

# run the tests (installs the test extra first)
test:
    .tools/uv/uv pip install -q --python .venv/bin/python -e '.[test]'
    .venv/bin/python -m pytest -q
