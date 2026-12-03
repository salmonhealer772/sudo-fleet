#!/bin/bash
# stop.sh — cleanly stop the live recorder started by stream.py. v2 (2026-12-02)
#
# Signals stream.py (SIGTERM) so it finalizes the transcript (it also saves it to
# ears/transcripts/<session>.json) and kills its ffmpeg child, waits for it to
# exit so the caller knows the `done` line has been emitted, then force-kills
# any leftover ffmpeg still holding the mic, and removes the pidfile.
#
# v2: every step is logged to ears/logs/stop.log and every failure is caught
# (ERR trap + explicit checks); orphaned recorders with no pidfile (a previous
# crash) are swept up too, so a hot mic can never be left behind.
#
# Safe over a non-tty ssh: nothing here reads stdin or needs a terminal.
# Every pid is identity-checked before it is signalled — a recycled pid must
# never be killed. Always exits 0 unless the mic could not be released.
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH
HERE="$(cd "$(dirname "$0")" 2>/dev/null && pwd)" || HERE="$HOME/ears"
LOG_DIR="$HERE/logs"
LOG="$LOG_DIR/stop.log"
P=/tmp/ears-live.pids
WAIT_TENTHS=${STOP_WAIT_TENTHS:-70}   # 7s: inside the clients' 8s stop budget

mkdir -p "$LOG_DIR" 2>/dev/null || LOG=/dev/null
# keep the log bounded (~1 MB, one generation)
if [ -f "$LOG" ] && [ "$(wc -c <"$LOG" 2>/dev/null || echo 0)" -gt 1000000 ]; then
  mv -f "$LOG" "$LOG.1" 2>/dev/null || :
fi
log() { printf '%s pid=%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$$" "$*" >>"$LOG" 2>/dev/null || :; }
trap 'log "ERROR line $LINENO: command failed (exit $?): $BASH_COMMAND"' ERR
trap 'log "exit $?"' EXIT

# is <pid> <pattern>: alive AND actually the process we think it is
is() {
  [ -n "$1" ] || return 1
  case "$1" in *[!0-9]*) return 1 ;; esac
  ps -p "$1" -o command= 2>/dev/null | grep -q -- "$2"
}

# wait_gone <pid> <pattern> <tenths>
wait_gone() {
  local n=0
  while [ $n -lt "$3" ]; do
    is "$1" "$2" || return 0
    sleep 0.1
    n=$((n + 1))
  done
  return 1
}

log "stop requested (caller: ${SSH_CLIENT:-local})"

PY=""; FF=""
if [ -f "$P" ]; then
  # (macOS /bin/bash is 3.2: keep this to plain command substitution)
  PY=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("py",""))' "$P" 2>>"$LOG") \
    || { log "could not parse pidfile (py)"; PY=""; }
  FF=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("ffmpeg",""))' "$P" 2>>"$LOG") \
    || { log "could not parse pidfile (ffmpeg)"; FF=""; }
  log "pidfile: py=${PY:-?} ffmpeg=${FF:-?}"
else
  log "no pidfile"
fi

# 1. the recorder named in the pidfile: SIGTERM, then wait for it to finalize
if is "$PY" stream.py; then
  kill -TERM "$PY" 2>>"$LOG" || log "SIGTERM to $PY failed"
  if wait_gone "$PY" stream.py "$WAIT_TENTHS"; then
    log "recorder $PY exited cleanly"
  else
    log "recorder $PY still alive after $((WAIT_TENTHS / 10))s; SIGKILL"
    kill -KILL "$PY" 2>>"$LOG" || log "SIGKILL to $PY failed"
  fi
elif [ -n "$PY" ]; then
  log "pidfile recorder $PY not running (stale pidfile)"
fi

# 2. orphans: any other recording stream.py (never --check/--recover runs)
for pid in $(pgrep -f 'ears/stream.py' 2>/dev/null); do
  [ "$pid" = "$PY" ] && continue
  cmd=$(ps -p "$pid" -o command= 2>/dev/null) || continue
  case "$cmd" in *--recover*|*--check*) continue ;; esac
  log "orphan recorder $pid ($cmd): SIGTERM"
  kill -TERM "$pid" 2>>"$LOG" || :
  wait_gone "$pid" stream.py 30 || { log "orphan $pid: SIGKILL"; kill -KILL "$pid" 2>>"$LOG" || :; }
done

# 3. belt and suspenders: whatever is still holding the microphone gets killed
if is "$FF" avfoundation; then
  log "ffmpeg $FF still holding the mic; SIGKILL"
  kill -KILL "$FF" 2>>"$LOG" || log "SIGKILL to ffmpeg $FF failed"
fi
for pid in $(pgrep -f 'ffmpeg.*avfoundation.*-i :0' 2>/dev/null); do
  ppid=$(ps -p "$pid" -o ppid= 2>/dev/null | tr -d ' ')
  if [ "$ppid" = "1" ]; then   # orphaned capture: its recorder is gone
    log "orphan ffmpeg $pid (ppid 1); SIGKILL"
    kill -KILL "$pid" 2>>"$LOG" || :
  fi
done

rm -f "$P" 2>>"$LOG" || log "could not remove pidfile"

if pgrep -f 'ffmpeg.*avfoundation.*-i :0' >/dev/null 2>&1 && ! pgrep -f 'ears/stream.py' >/dev/null 2>&1; then
  log "WARNING: an ffmpeg mic capture is still running with no recorder"
  echo "stop.sh: an ffmpeg mic capture is still running" >&2
  exit 3
fi
log "stopped"
exit 0
