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
# Ctrl-C first; anything still up after 10 s (e.g. an engine stuck mid-generation or in swap) gets kill -9
stop:
    #!/usr/bin/env bash
    pat="voice-tts-admin (engine|serve|start)"
    pkill -INT -f "$pat" || { echo "nothing running"; exit 0; }
    for _ in {1..20}; do pgrep -f "$pat" >/dev/null || { echo "stopped"; exit 0; }; sleep 0.5; done
    echo "still running after 10 s, forcing:"; pgrep -fl "$pat"
    pkill -9 -f "$pat"; sleep 1
    pgrep -fl "$pat" || echo "stopped"

# what is running, and the engine's health
status:
    @pgrep -fl "voice-tts-admin (engine|serve|start)" || echo "nothing running"
    @curl -s -m 2 http://127.0.0.1:$(sed -n "s/^TTS_PORT=\([0-9]*\).*/\1/p" config/env 2>/dev/null | tail -1 | grep . || echo 8765)/health || echo "engine: not answering"

# run the tests (installs the test extra first)
test:
    .tools/uv/uv pip install -q --python .venv/bin/python -e '.[test]'
    .venv/bin/python -m pytest -q
