# voice-tts-admin

A small, passkey-protected web admin for a voice-tts server: a local voice-cloning text-to-speech service
built on Qwen3-TTS that exposes a REST API (`/voices`, `/tts`, `/poems`, `/health`, bearer-token auth).

- **Speak**: type text, pick any enrolled voice, get a WAV (recent clips are kept, newest 200).
- **Voices**: add a voice by recording in the browser (with a poem to read aloud) or uploading a clip, mark
  voices public/private, browse each voice's poem library with audio, delete voices.
- **Passkeys**: passkey-only sign-in (Face ID, Touch ID, Windows Hello, password managers). No passwords.

It is a thin client: it talks to the voice-tts server over that REST API and holds the API token on the server side, so the
browser never sees it. Python (FastAPI + [py_webauthn](https://github.com/duo-labs/py_webauthn)), SQLite, no
build step, no external requests from the page.

```
browser ──HTTPS──> voice-tts-admin (UI + /api, passkeys, sessions) ──HTTP(S) + bearer token──> voice-tts
```

It can run on the same machine as voice-tts or anywhere that can reach it.

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -e .
export ADMIN_ORIGIN=http://localhost:8800          # the exact URL you will type in the browser
export TTS_URL=http://127.0.0.1:8765               # your voice-tts server
export TTS_TOKEN_FILE=/path/to/voice-tts/config/api_token     # or TTS_TOKEN=...
.venv/bin/voice-tts-admin setup-link               # prints a one-time link (valid 24 h)
.venv/bin/voice-tts-admin serve                    # 127.0.0.1:8800
```

Open the setup link, create your passkey, done. Lost every passkey? Run `setup-link` again on the server.

| Variable | Default | |
|---|---|---|
| `ADMIN_ORIGIN` | `http://localhost:8800` | Public URL of this admin, no path. Passkeys are bound to its hostname, and writes from any other origin are refused. |
| `TTS_URL` | `http://127.0.0.1:8765` | voice-tts server |
| `TTS_TOKEN` / `TTS_TOKEN_FILE` | none | Bearer token for voice-tts (give the admin its own: `config/api_token.<name>`) |
| `DATA_DIR` | `./data` | passkeys, sessions, generated clips |
| `HOST`, `PORT` | `127.0.0.1`, `8800` | listen address |
| `RP_ID` | host of `ADMIN_ORIGIN` | WebAuthn relying-party id; rarely needs changing |

### HTTPS

Passkeys need a secure context. `http://localhost` works as is. For other devices, put HTTPS in front, for
example [Tailscale Serve](https://tailscale.com/kb/1242/tailscale-serve) (private to your tailnet):

```bash
sudo tailscale serve --bg --https=8444 http://127.0.0.1:8800
# then ADMIN_ORIGIN=https://<host>.<tailnet>.ts.net:8444
```

Any reverse proxy that forwards to the port works; keep `ADMIN_ORIGIN` equal to the public URL.

### As a service

- macOS: `deploy/com.example.voice-tts-admin.plist` (launchd)
- Linux: `deploy/voice-tts-admin.service` (systemd, user)
- Docker: `docker build -t voice-tts-admin .` then `docker run -p 8800:8800 -v admin-data:/data -e ADMIN_ORIGIN=... -e TTS_URL=... -e TTS_TOKEN=... voice-tts-admin`
  (a container on macOS can reach a host-native voice-tts at `http://host.docker.internal:8765`)

## Security model

One administrator (anyone holding a registered passkey). Sessions are `HttpOnly`, `SameSite=Strict` cookies
(`__Host-` prefixed over HTTPS) lasting 30 days; every non-GET request must carry this admin's `Origin`;
the page is served with a strict CSP. Adding a voice requires ticking a consent box, and voice-tts enforces it
too. Expose it only on a network you trust (a tailnet, a VPN) unless you are comfortable with a public
passkey login page.

## Develop

```bash
pip install -e '.[test]' && pytest        # software passkey + a fake voice server, no hardware needed
```

## License

MIT
