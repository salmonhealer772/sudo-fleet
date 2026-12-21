# macOS dictation recorder

The reference recorder for the `@letta-ai/dictation` mod on a Mac. Two files:

| File | What it is |
| --- | --- |
| `stream.py` | The recorder. Captures the mic through `ffmpeg`, transcribes with a local whisper server, and speaks the JSON-lines protocol in `../../docs/dictation-recorder-contract.md`. |
| `stop.sh` | The stop script. Signals the recorder, waits for it to finalize and emit `done`, and sweeps any orphaned `ffmpeg` still holding the mic. |

This directory is the canonical copy. The mod itself contains no recorder — it is
a thin client that spawns whatever `DICTATION_CMD` / `DICTATION_REMOTE_CMD`
points at (see `../../mods/dictation/README.md`).

## What the Mac needs

- **`python3`** (3.9+; developed against 3.14). `/opt/homebrew/bin/python3` on
  Apple silicon, `/usr/local/bin/python3` on Intel.
- **`ffmpeg`** with the `avfoundation` input device, on the non-interactive PATH.
  A non-interactive ssh session does **not** inherit `/opt/homebrew/bin`, so
  `stream.py` prepends it itself.
- **A microphone the terminal app can reach.** macOS gates this: *System
  Settings › Privacy & Security › Microphone* must allow `sshd` (or the terminal
  app that owns the session). A denied mic shows up as `ffmpeg` exiting with no
  audio, not as a Python error.
- **A whisper server** on `http://127.0.0.1:8080` exposing
  `POST /v1/audio/transcriptions`. `stream.py --check` reports whether it answers.

## Install

Copy both files into a directory on the Mac and keep them executable:

```bash
mkdir -p ~/ears
scp recorders/mac/stream.py recorders/mac/stop.sh mac:~/ears/
ssh mac 'chmod +x ~/ears/stream.py ~/ears/stop.sh'
```

Point a deployment at it with the ssh shape (`DICTATION_HOST`,
`DICTATION_REMOTE_CMD`, `DICTATION_REMOTE_STOP_CMD`, `DICTATION_SSH_KEY`) in the
factory's `.sudo-letta/.env`, and make sure the key named by `DICTATION_SSH_KEY`
reaches the pod — with `DICTATION_SSH_KEY_SRC` set, `bin/up.sh` stores it in the
deploy Secret and an initContainer installs it on every pod start (plus the
`kubectl cp` backstop). The full procedure is
`../../skills/dictation-setup/SKILL.md`.

## Health check

```bash
ssh mac 'python3 -u ~/ears/stream.py --check'
```

It prints one JSON line per check (`python`, `ffmpeg`, mic devices, whisper,
stale recorders) and a final `{"type":"done","reason":"check","ok":true|false}`.
Exit status is `0` when every check passed.

## Stopping behaviour

The recorder stops on any of: the line `stop` on stdin, **EOF on stdin**, or
`SIGTERM`/`SIGINT`/`SIGHUP`. In every case it flushes the current utterance as a
`final`, prints `done`, and exits `0`. EOF within `EOF_START_GRACE_S` (2 s) of
startup with no audio yet is ignored, so a dead-on-arrival stdin cannot end a
session the operator just started.

## Logs and transcripts

- `~/ears/logs/stream.log` — rotating, 2 MB × 5.
- `~/ears/logs/stop.log` — one line per stop, including failures.
- `~/ears/transcripts/<session>.json` — the transcript as it grows, so a dropped
  ssh link loses nothing. Replay it with `stream.py --recover <session>`.

The last 100 transcripts are kept; older ones are pruned at session start.

## Writing your own

Nothing here is required by the mod. Any program that speaks the protocol in
`../../docs/dictation-recorder-contract.md` works — a Windows box, a WSL2 host,
or a recorder on the CLI's own machine. Contract §10 has a minimal skeleton.
