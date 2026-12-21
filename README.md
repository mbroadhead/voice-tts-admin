# voice-tts-admin

Voice-cloning text-to-speech that bootstraps itself on a Mac, with a passkey-protected web admin.

- **Engine**: [Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS) (1.7B, Apache-2.0) behind a small REST API. Runs on Apple Silicon
  (MPS), CUDA/ROCm GPUs, or the CPU.
- **Admin** (web UI):
  - **Speak**: type text, pick any enrolled voice, get a WAV. The newest 200 clips are kept.
  - **Voices**: add a voice by recording in the browser (with a public-domain poem to read aloud) or uploading a
    clip, edit, delete.
  - **Passkeys**: passkey-only sign-in (Face ID, Touch ID, Windows Hello, password managers). No passwords.

```
browser ──HTTPS──> admin (UI + /api, passkeys, sessions) ──HTTP + bearer token──> engine (model, voices)
```

## Quick start

1. **Install** (one time, about 5 GB of models; re-running is safe):

   ```bash
   git clone <this repo> && cd voice-tts-admin
   ./install.sh
   ```

   It downloads everything into the folder, runs a self-check (`doctor`), and prints a one-time passkey link.
   **It does not start anything.** Nothing is running when it finishes.

2. **Start the engine and the admin** (one command; keep this terminal open, Ctrl-C stops both):

   ```bash
   .venv/bin/voice-tts-admin start
   ```

   The engine loads its model first (minutes the first time, seconds after). Give it a moment before opening the admin.

3. **Create your passkey**: open the one-time link `install.sh` printed (valid 24 h). Lost it? Run
   `.venv/bin/voice-tts-admin setup-link` for a new one. After that, sign in at <http://localhost:8800>.

4. **Add a voice**: open the **Voices** tab, record or upload a clip, then use **Speak**.

To have it start automatically at login instead of running `start` by hand, install with `./install.sh --service`.

Requirements: Apple Silicon Mac with 16 GB of unified memory or more (8 GB is too tight), `ffmpeg` (the installer runs
`brew install ffmpeg` if Homebrew is present), about 15 GB of free disk. Linux x86_64 works too.

> **Status:** the admin and the engine's REST layer are tested automatically. The model itself on Apple's GPU (MPS) is
> not verified yet. Run `.venv/bin/voice-tts-admin doctor` after installing: it reports the device, memory, speed and
> whether the audio is sane. If audio is silent or garbled, set `TTS_DTYPE=float32` (or `TTS_DEVICE=cpu`) in `config/env`.

Options: `--origin https://your-host` (the URL you open the admin at), `--admin-only` (no engine; point `TTS_URL` at one
running elsewhere), `--service` (also install launchd/systemd units so it starts at login; off by default), `--uninstall-service` (stop and remove them; your data stays), `--skip-models`, `--mcp` (also install the MCP extra, below).

Before downloading anything, `install.sh` checks the hardware and stops with a list of reasons if the engine is unlikely to run:
Intel Macs, a shell running under Rosetta, macOS older than 13, less than 16 GB of unified memory (the engine peaks at about 11 GB while speaking),
Linux without an NVIDIA GPU of at least 8 GB (AMD/ROCm is not supported by this installer), or less than 15 GB of free disk.
`--force` carries on anyway; `--admin-only` skips the engine checks.

## Commands

| | |
|---|---|
| `voice-tts-admin start` | run engine + admin in the foreground (uses an engine already running on `TTS_PORT` instead of starting one) |
| `voice-tts-admin serve` / `engine` | run just the admin / just the engine |
| `voice-tts-admin mcp-add` | register the engine's MCP endpoint with Claude Code |
| `voice-tts-admin setup-link` | print a one-time link that registers a passkey (use it again if you lose every passkey) |
| `voice-tts-admin download-models` | fetch the TTS and speech-to-text models (resumable) |
| `voice-tts-admin doctor [--voice NAME]` | check the device, then time a synthesis |

## Configuration

`config/env` (written by the installer; `KEY=VALUE` lines; the real environment wins over it):

| Variable | Default | |
|---|---|---|
| `ADMIN_ORIGIN` | `http://localhost:8800` | The exact URL you open the admin at, no path. Passkeys are bound to its hostname, and writes from any other origin are refused. |
| `HOST`, `PORT` | `127.0.0.1`, `8800` | admin listen address |
| `TTS_URL` | `http://127.0.0.1:$TTS_PORT` | where the admin reaches the engine |
| `TTS_HOST`, `TTS_PORT` | `127.0.0.1`, `8765` | engine listen address |
| `TTS_API_TOKEN` / `TTS_API_TOKEN_FILE` | `config/api_token` | the token the engine accepts and the admin sends (older names `TTS_TOKEN` / `TTS_TOKEN_FILE` also work) |
| `TTS_MODEL` | `Qwen/Qwen3-TTS-12Hz-1.7B-Base` | model to load |
| `TTS_MEDIA_DIRS` | `media/` | extra folders (`:`-separated) the MCP `transcribe_audio` tool may read |
| `TTS_PUBLIC_URL` | `http://127.0.0.1:8765` | base URL used in the clip links the engine returns |
| `TTS_DEVICE`, `TTS_DTYPE` | auto, `bfloat16` | `mps`, `cuda:0`, `cpu`; `bfloat16`, `float16`, `float32` |
| `DATA_DIR`, `TTS_VOICES_DIR` | `data/`, `voices/` | admin database and clips; enrolled voices |

State lives in the install folder: `config/` (token, settings), `data/` (passkeys, sessions, clips), `voices/`,
`cache/` (models), `logs/`. None of it is in git.

### Reaching it from other devices (HTTPS)

Passkeys need a secure context. `http://localhost` works as is. Passkeys and cookies belong to one hostname, and `localhost`
and `127.0.0.1` count as different ones, so the admin redirects the loopback name you didn't configure to the one you did
(use the URL that `serve`/`start` prints). To use the admin from a phone or another computer,
serve it over HTTPS with any reverse proxy or tunnel, for example [Caddy](https://caddyserver.com):

```bash
caddy reverse-proxy --from admin.example.com --to 127.0.0.1:8800
./install.sh --origin https://admin.example.com
```

Keep `ADMIN_ORIGIN` equal to the public URL. Only the admin needs to be exposed: the engine listens on localhost.

## Let an AI agent dub video or replace audio (MCP, optional)

Install with `./install.sh --mcp` (or `pip install -e '.[engine,mcp]'`). The engine then also serves
[MCP](https://modelcontextprotocol.io) at `http://127.0.0.1:8765/mcp` (the port is `TTS_PORT`), behind the same bearer
token. Connect Claude Code:

```bash
.venv/bin/voice-tts-admin mcp-add     # --name NAME (default voice-tts), --scope local|user|project (default user)
```

It runs `claude mcp add` with the engine's URL and token from `config/`, so it follows `TTS_PORT`. Run it again after
changing the port (`claude mcp remove voice-tts -s user` first).

| Tool | |
|---|---|
| `list_voices` | the enrolled voices |
| `synthesize_speech` | speak one text; returns a WAV `url`, a local `path` and the duration |
| `synthesize_segments` | many cues at once, each with an optional `max_duration`; a cue is sped up by at most 1.3x to fit, and `fits: false` means the text is too long for its slot |
| `transcribe_audio` | timed segments `{start, end, text}` for an audio or video file (English, Whisper small.en) |

### MCP quickstart: re-dub a file into one of your voices

1. Install with MCP and start the engine (the MCP endpoint lives on the engine, so `start` or `engine` must be running):

   ```bash
   ./install.sh --mcp              # on an existing install this just adds the MCP extra
   .venv/bin/voice-tts-admin start
   ```

2. In a second terminal, register it with Claude Code (once), then restart Claude Code or run `/mcp` to check that
   `voice-tts` is connected:

   ```bash
   .venv/bin/voice-tts-admin mcp-add
   ```

3. Put the file in the install folder's `media/` directory (the only place `transcribe_audio` may read, unless you set
   `TTS_MEDIA_DIRS`), and make sure the voice you want exists in the **Voices** tab.

4. Ask Claude Code, for example:

   > Re-dub `media/demo.mp4` in the voice "Mitch". Transcribe it, keep the wording, and write the result to `media/demo-dubbed.mp4`.

Behind the scenes the agent calls `transcribe_audio` for timed segments, `synthesize_segments` with
`max_duration = end - start` per cue, then places the clips at their start times and muxes them over the original video
with `ffmpeg`. Note that this is transcribe-then-speak, not voice conversion: the original delivery, background sound
and music are replaced by the new voice. Add instructions like "translate", "tighten the script" or "keep the original
audio quietly underneath" as you like.

Another typical request: *"Replace the narration in `media/demo.mp4` with my voice."* The agent transcribes the file, rewrites
the text if you ask it to, synthesizes each segment with `max_duration = end - start`, then places the clips at their start
times and muxes them into the video with `ffmpeg`. `transcribe_audio` only reads files inside `media/` (or the folders in
`TTS_MEDIA_DIRS`); from another machine upload the file with `POST /transcribe` instead. Generated clips are served at
`/files/<random id>.wav` without a token (the id is unguessable) and are deleted after 24 hours.

Limits: transcription is English only; long translations may not fit short gaps; there is no lip-sync. Only voices that
were enrolled with the speaker's consent are available.

## Engine API

All routes except `/health` need `Authorization: Bearer <token>`.

| | |
|---|---|
| `GET /health` | status, device, voice count |
| `GET /voices`, `POST /voices`, `PATCH /voices/{name}`, `DELETE /voices/{name}` | list; enroll (multipart: `name`, `audio`, `consent=true`, optional `transcript`, `description`); edit; delete |
| `POST /tts` | `{"text", "voice"?, "language"?, "speed"?, "max_duration"?, "seed"?}` returns `audio/wav` (the voice may be omitted when only one is enrolled) |
| `POST /tts/segments` | `{"segments": [{"id", "text", "max_duration"}], "voice"?}` returns a JSON list with a WAV `url` and `fits` per segment |
| `POST /transcribe` | multipart `file` (audio or video) returns `{"duration_s", "segments": [{"start", "end", "text"}]}` |
| `GET /files/{id}.wav` | a generated clip (no token; random id; expires after 24 h) |

Enrolling clones a voice from one 3 to 30 second clip (10 to 20 seconds of clean speech is best); if you give no
transcript it is transcribed with Whisper. The API refuses to enroll a voice unless `consent=true` is sent, confirming the speaker agreed.

## Security model

One administrator (anyone holding a registered passkey). Sessions are `HttpOnly`, `SameSite=Strict` cookies (`__Host-`
prefixed over HTTPS) lasting 30 days; every non-GET request must carry this admin's `Origin`; the page is served with a
strict CSP. Prefer exposing it only on a network you trust (for example a VPN) unless you are comfortable with a public passkey
login page. Only clone voices of people who agreed to it.

## Docker (admin only)

The model needs the host's GPU, so the engine cannot run in a container on macOS. The admin can:

```bash
docker build -t voice-tts-admin .
docker run -p 8800:8800 -v admin-data:/data -e ADMIN_ORIGIN=... -e TTS_URL=http://host.docker.internal:8765 -e TTS_API_TOKEN=... voice-tts-admin
```

## Develop

```bash
.tools/uv/uv pip install --python .venv/bin/python -e '.[test]' && .venv/bin/python -m pytest   # software passkey, fake engine; no hardware needed
```

With [just](https://just.systems): `just start`, `just dev`, `just stop`, `just status`, `just test` (`just` lists them).

Leave the engine running (`voice-tts-admin engine`, or the installed service) and run the admin with
`.venv/bin/voice-tts-admin serve --reload`: Python edits restart only the admin, which holds no model, and edits
under `static/` need just a browser refresh. Engine code changes still need an engine restart (the model reloads).

## License

MIT. Qwen3-TTS is Apache-2.0; check each model's license before redistributing.
