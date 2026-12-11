# Device gateway

`fido --gateway` runs a small authenticated HTTP API so the board (or any device) can talk to the
Core. The board is a body, not a brain: it sends audio and measured facts; the Core decides the reply,
the expression, and the operational state (D33).

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/v1/health` | none | `{"ok": true}`; used by the board's boot probe |
| POST | `/v1/voice` | Bearer | Body: WAV (16-bit, any rate) or ADPCM (`Content-Type: audio/x-fido-adpcm`); max `FIDO_VOICE_MAX_SECONDS`. Reply: 16 kHz mono audio, ADPCM if `Accept: audio/x-fido-adpcm`, else WAV; headers `X-Fido-Expression`, `X-Fido-State`, `X-Fido-Ok`, `X-Fido-Transcript`, `X-Fido-Reply` (percent-encoded UTF-8), `X-Fido-Timing`, and `X-Fido-Command` for device commands (empty body) |
| POST | `/v1/events` | Bearer | One device event: `device.battery_updated`, `device.charging_started` / `stopped`, `device.idle`, `device.woke`; `device.touched` is accepted (202) but not handled yet |
| GET | `/v1/visual` | Bearer | The current `VisualState` |

Errors are JSON `{"error": code, "message": ...}`: 400 `bad_audio`, 401, 413 (body over 1 MB), 422
(no speech, voice limit), 429 (budget), 502 (provider or TTS failure).

Reply audio is converted to **16 kHz mono** before it is sent, because the board runs its mic and
speaker together on one I2S bus at 16 kHz (Gemini TTS answers at 24 kHz, `say` at 16 kHz).

## Voice commands (D36)

After speech-to-text, the transcript is matched against anchored command phrases (filler words such
as "fido", "por favor", "pode" removed first). A match skips the model and speech synthesis:

| Command | Examples | Board | Core |
|---|---|---|---|
| `volume_up` / `volume_down` | "aumenta o volume", "fala mais alto", "abaixa o volume", "turn it down" | ±10 (10-100), saved in NVS, chime | logged only |
| `sleep` | "vai dormir", "pode ir dormir", "go to sleep" | dim screen, closed eye, "z", chime | `device.idle` -> resting |
| `wake` | "acorda", "fido acordar", "wake up"; or a tap on the screen | normal face, chime | `device.woke` -> not resting |

Questions that merely contain the words ("como aumentar o volume da TV?") still go to the model.
`/talk` on the Mac applies sleep/wake too.

## Timers, reminders, topics and clock (D39)

| Method | Path | Body | Reply |
|---|---|---|---|
| GET | `/v1/sync` | - | `{"epoch", "utc_offset", "event"}`: the board's clock (sky, status panel, night nap) and today's date event, `"birthday"`, `"christmas"` (December 1-25) or `""` (D47) |
| POST | `/v1/reminder` | `{"id": n}` | Spoken reminder for timer `n` (each id once; unknown id -> generic "timer done") |
| POST | `/v1/topic` | `{"reason": "pet" or "wake"}` | FIDO speaks first, or **204** when it is not the moment |

- **Timers** are voice commands (no model): "me lembra em 10 minutos de tirar o bolo", "daqui a meia
  hora me avisa pra ligar pra minha mãe", "timer de 5 minutos", "remind me in 20 minutes to call my
  mom", "cancela o timer". Durations 5 s to 24 h, digits or words ("vinte e cinco minutos"). The reply
  carries `X-Fido-Command: timer`, `X-Fido-Timer: <id>,<seconds>` and a spoken confirmation; "minha"
  becomes "sua" when FIDO repeats it. Reminder texts live in the gateway's memory (lost on restart).
- **Topics:** after a pet or a wake-up the board asks; the Core answers at most every
  `FIDO_TOPIC_MIN_MINUTES` (20), never while resting, and never after a pet between 23:00 and 07:00.
  The model gets trusted instructions to bring a fact about an interest or a caring follow-up, in one
  or two sentences ending with a question, without tools. A 204 costs nothing.
- **Petting:** the board posts `device.petted`: mood +3, familiarity +0.5, 10 min cooldown.

## Audio format and latency (D37)

The link (phone hotspot + Funnel) measured ~25 KB/s, below raw 16 kHz 16-bit audio (32 KB/s), so
replies stuttered. The board now sends and accepts **IMA ADPCM** (`audio/x-fido-adpcm`): mono 16 kHz,
4 bits per sample (8 KB/s), one continuous stream starting at predictor 0 / index 0, low nibble
first. `src/fido/gateway/adpcm.py` and `firmware/main/adpcm.c` produce identical bytes (checked by
compiling the C codec on the Mac). Voice turns also ask the model for one or two short sentences.

Board measurements (2026-12-10, iPhone hotspot, `say` voice because the TTS free quota was used up):

| Stage | Before | After |
|---|---|---|
| Connect (TLS via Funnel) | ~2.1 s every turn | ~2.1 s once, then 0 (keep-alive) |
| Upload 3-5 s of speech | 0.7-2.0 s | 0.3-0.4 s |
| Server: STT + reply + TTS | 5.5-6.5 s (Gemini TTS ~3.5 s) | 3.5-3.8 s (`say` ~1 s) |
| Reply stream | slower than playback (stutter) | real time, no stutter |
| Time to first sound | ~8 s | ~4 s (~6 s with Gemini TTS) |
| Device command | - | ~2.3 s |

## Device token

Every request except `/v1/health` needs `Authorization: Bearer <token>`. The token is 32+ characters,
compared in constant time (`hmac.compare_digest`), and never logged; the access log never prints headers.

```bash
# create once (prints nothing)
security add-generic-password -a "$USER" -s fido-device-token -w "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
```

The same value goes into the board's `CONFIG_FIDO_DEVICE_TOKEN` (git-ignored `firmware/sdkconfig`).
To rotate it, delete the Keychain item, create a new one, update sdkconfig, and reflash.

## Running it

As a service (recommended, D41): `python3 scripts/gateway_agent.py install`. By hand:
`scripts/run-gateway.sh`. Both read the two secrets from the Keychain and set `FIDO_PROVIDER=gemini`,
`FIDO_GEMINI_TIER=paid`, `FIDO_VOICE_TTS=gemini` (override any of them in the environment).

By default it listens on `127.0.0.1:8787` only (`FIDO_GATEWAY_HOST`, `FIDO_GATEWAY_PORT`). It is
single-threaded on purpose: FidoCore and SQLite live on one thread, and a voice turn is slow anyway.

## Security of the public endpoint (D40)

Funnel makes the gateway a **public internet endpoint**, not a tailnet-only service. Scanners find it
(a `GET /.env` arrived within a day and got 401). Protections:

| Threat | Protection |
|---|---|
| Anyone calling the API | Bearer token (32+ chars, Keychain), constant-time comparison; only `/v1/health` is open |
| Token guessing / scanners | Bad tokens: 401, then 429 after 10 per minute; the owner's token always passes |
| A client that connects and goes silent (froze the gateway before D40) | 15 s deadline on every socket read; the connection is dropped and the next one served |
| Huge or malformed bodies | 1 MB cap (413); bad `Content-Length` (400); short bodies dropped |
| Leaking private data in logs | Access log has no headers; events log counts and codes, never tokens, audio, transcripts, or memories |
| Runaway cost | Budget reserved before every provider call and enforced (fail-closed); one request at a time |

Diagnostics: `GET /v1/status` (authenticated) returns version, uptime, request/unauthorized/throttled/
error counts, the last error code, the last voice timing, and spend vs. caps:

```bash
curl -s -H "Authorization: Bearer $(security find-generic-password -a "$USER" -s fido-device-token -w)" http://127.0.0.1:8787/v1/status
```

Starting it: `scripts/run-gateway.sh` reads both secrets from the Keychain and starts the gateway
(the same command the terminal tab used, without typing the `security` calls).

Automatic restart (D41): `python3 scripts/gateway_agent.py install` creates a LaunchAgent that starts
the gateway at login and restarts it after a crash; `uninstall` is the rollback and `status` shows its
state. Logs go to `~/Library/Logs/fido-gateway.log` (no tokens, audio, transcripts or memories; it
is not rotated yet, so check its size now and then). Keep the project outside `~/Desktop`,
`~/Documents` and `~/Downloads`: macOS blocks background jobs from reading them (that is why the
project moved to `~/Developer/FIDO`).

Verified 2026-12-11: after `kill -9` of the gateway, launchd started a new process in under 2 s and
`/v1/health` answered 200. The owner also checked that FIDO answers again after a Mac reboot (once
logged in) and after the Mac sleeps and wakes. The Mac must be awake for Funnel to answer.

Not done yet: token rotation.

## Reaching the Mac from anywhere: Tailscale Funnel (D34)

The owner's home router isolates Wi-Fi clients, so the board could reach the internet but
not the Mac on the same network. Instead of depending on the LAN, the board talks to the gateway
**over the internet** through [Tailscale Funnel](https://tailscale.com/kb/1223/funnel) (free on all
plans, beta; verified 2026-12-09):

```
board (any Wi-Fi with internet) --HTTPS--> Tailscale --tunnel--> Mac 127.0.0.1:8787
```

```bash
# once; the CLI opens an approval page the tailnet owner confirms ("Enable")
/Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --bg 8787
/Applications/Tailscale.app/Contents/MacOS/Tailscale funnel status
/Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --https=443 off   # stop
```

- Public URL: `https://<mac>.<tailnet>.ts.net`, set as the board's `CONFIG_FIDO_GATEWAY_URL`.
- TLS ends on the Mac's Tailscale; the gateway itself stays on loopback, so nothing listens on the LAN.
  The board validates the certificate with ESP-IDF's CA bundle.
- The URL is public: anyone can reach `/v1/health`, and everything else needs the device token. The
  Core's budget caps limit what a leaked token could spend; rotate the token if in doubt.
- With `--bg` the Funnel survives reboots. The Mac must be on and awake; requests through Funnel appear
  in the access log as `127.0.0.1`.
- Funnel has non-configurable bandwidth limits; a voice turn is ~150-250 KB each way.

**LAN alternative** (a router without client isolation): `FIDO_GATEWAY_HOST=0.0.0.0` and
`CONFIG_FIDO_GATEWAY_URL=http://<mac-ip>:8787`. Plain HTTP: token and audio are readable on that network,
and the Mac's IP can change (it did, during testing).

## Measured (2026-12-09, iPhone hotspot)

- Board to gateway over Funnel: first TLS handshake ~2.5 s; a voice turn (5 s of speech) answers in ~8-10 s.
- Over the LAN (hotspot, plain HTTP): ~8 s from button release to reply audio.
