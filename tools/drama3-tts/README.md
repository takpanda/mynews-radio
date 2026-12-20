# Drama 3 (8bit) TTS server

`drama3_server.py` in this repository is the deployment source for
`/Users/tak/poc-drama3/drama3_server.py` on `192.168.1.102` (M4 Pro, 64GB).
It serves Fish Audio Drama 3 (`mlx-community/fish-audio-drama-3-8bit`,
HF cache snapshot `fedc7cc92bab5a180709cbaae6208d10b390bb97` — do not
delete the cache) over HTTP on port **8899**, mirroring the Fish S2 Pro
server on port 8000:

- `GET /health` — `{"status": "ok", "model": ...}` once the model is loaded
- `GET /voices` — same 24 voice names as the Fish S2 Pro server
- `POST /synthesize` — JSON `{"text": ..., "speaker": <voice_name>, "delivery": ...}`
  → `audio/wav` (44.1 kHz, mono, PCM 16-bit)

Long text is chunked inside `mlx-audio`'s `fish_drama3.generate()`
(300 UTF-8-byte chunks) and the server concatenates the results into a
single WAV. Model work runs on one dedicated worker thread (MLX GPU
streams are thread-bound). Unknown speakers and empty/blank text return
HTTP 422 before reaching the model.

## Startup failure behaviour

The server blocks startup until the model is ready. If `load_model()`
fails or does not finish within 600 s, the process exits non-zero so
launchd `KeepAlive` restarts it — it never stays alive serving
`loading` forever. Regression test: `test_init_failure.py` (see below).

## Deployment

There is no deploy script for this service yet; sync manually, then
restart the LaunchAgent. The deployed copy currently lives in
`~/poc-drama3/` (the PoC directory) together with its venv
(`~/poc-drama3/mlx-audio-venv`, Python 3.12, `mlx-audio>=0.6.2`); the
reference voices are reused from `~/apps/fish-s2-pro/ref_*.wav` and
`ref_texts.json` (same `_VOICES` mapping as the Fish S2 Pro server).

```bash
# from the repository root
rsync -av tools/drama3-tts/drama3_server.py tak@192.168.1.102:/Users/tak/poc-drama3/drama3_server.py
ssh tak@192.168.1.102 'launchctl kickstart -k gui/$(id -u)/com.local.drama3-tts'
curl -sS http://192.168.1.102:8899/health   # {"status":"ok", ...} after ~20s
```

Only install the plist once (it is already installed on .102):

```bash
scp tools/drama3-tts/com.local.drama3-tts.plist tak@192.168.1.102:/Users/tak/Library/LaunchAgents/com.local.drama3-tts.plist
ssh tak@192.168.1.102 'launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.drama3-tts.plist'
```

## Login condition (important)

`com.local.drama3-tts` is a per-user LaunchAgent in the `gui` domain.
It starts on **login** (`RunAtLoad`), not on OS boot alone: after a full
.102 reboot the service comes up only once the `tak` user logs in.
Process `kill` recovery needs no login.

## Operations (.102)

- Status: `launchctl print gui/$(id -u)/com.local.drama3-tts`
- Health: `curl http://127.0.0.1:8899/health`
- Restart: `launchctl kickstart -k gui/$(id -u)/com.local.drama3-tts` (model reload ~20 s)
- Stop: `launchctl bootout gui/$(id -u)/com.local.drama3-tts`
- Start: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.drama3-tts.plist`
- Logs: stdout `/Users/tak/poc-drama3/drama3-server.log`,
  stderr `/Users/tak/poc-drama3/drama3-server.err.log`

## Tests

- Init-failure simulation (run on .102, alternate port 8898, production
  :8899 untouched):

  ```bash
  ~/poc-drama3/mlx-audio-venv/bin/python test_init_failure.py
  # expects rc=1 in ~1s (bogus DRAMA3_MODEL + HF_HUB_OFFLINE=1)
  ```

- Swap/memory sampling during a long generation:

  ```bash
  measure_swap.sh <log> curl -sS -m 600 -X POST http://127.0.0.1:8899/synthesize \
      -H 'Content-Type: application/json' --data-binary @<payload.json>
  ```

  Verified 2026-12-20: during a 197-character `morigawa` generation
  (~31 s, HTTP 200), swap usage stayed constant at 6,878.62M and
  `Swapouts` did not increase (the 6.9 GB swap baseline predates the
  generation). Drama 3 process RSS was stable at ~14.3 GiB.
