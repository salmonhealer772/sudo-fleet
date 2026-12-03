#!/usr/bin/env python3
"""stream.py — live dictation via growing-window (utterance) transcription. v3.

Records the Mac microphone continuously through ffmpeg. While speech is active,
it re-transcribes the current utterance from its start every REFRESH seconds and
emits `partial` lines, so text appears LIVE while the person is still speaking.
An utterance is finalized (committed) when whisper reports silence (no_speech)
or when it exceeds MAX_UTT; seams between utterances land on natural silence.

JSON output (one object per line, flushed) — the recorder contract:
  {"type":"status","message":"...","state":"starting|recording|..."}
  {"type":"partial","seq":N,"text":"<growing utterance text>"}   # REPLACES prior partial
  {"type":"final","seq":N,"text":"<utterance>","full":"<committed transcript>"}
  {"type":"heartbeat","elapsed":S,"segments":N}                  # every ~5s; ignorable
  {"type":"error","message":"..."}
  {"type":"done","text":"<full final transcript>","reason":"stop|signal|timeout|eof|error|recovered"}

Modes:
  stream.py [--session ID] [--refresh R] [--maxutt S] [--maxdur S] [--minrms X]
            [--file PATH] [--whisper URL]          record (default)
  stream.py --recover ID                           replay a saved session's transcript
                                                   (finals + trailing partial + done)
  stream.py --check                                health check: python, ffmpeg, whisper,
                                                   mic devices, stale recorders

v3 (2026-12-03):
  * stops on EOF from stdin, as the recorder contract requires. v2 deliberately
    ignored EOF, so a client whose stop command was missing or failed waited out
    its full done-timeout and then SIGKILLed the recorder, losing the trailing
    utterance. EOF with no audio yet inside EOF_START_GRACE_S is still ignored,
    so a dead-on-arrival stdin (cron, /dev/null) cannot insta-stop a session.
  * EOF only counts when fd 0 is a pipe or socket — the channel the client
    actually opened. /dev/null, a tty, a regular file and an already-closed fd
    are never a stop (see stdin_is_pipe), which is a TYPE test rather than the
    old timing/audio heuristic: with --file the audio arrives instantly, so
    `stream.py --file x.wav < /dev/null` used to stop 0.1s in.

v2 (2026-12-02):
  * every failure is caught and logged to ears/logs/stream.log (rotating)
  * the transcript is saved to ears/transcripts/<session>.json as it grows, so a
    dropped ssh link loses nothing: the client re-reads it with --recover
  * `status state=recording` is emitted only once real audio arrives from the mic
  * a whisper failure no longer silently drops the utterance (it is retried), and
    a down whisper server is kick-started via launchd
  * a stale recorder from an earlier session (hot mic) is stopped at startup
  * ffmpeg's stderr is captured, so a mic-permission failure is reported, not silent

Stopping: SIGTERM/SIGINT/SIGHUP finalize the transcript and exit, and so does a
`stop` line on stdin and EOF on a PIPED stdin (recorder contract §5). EOF counts
only when fd 0 is a pipe/socket the client opened; on /dev/null, a tty or a
closed fd it means nothing and is ignored. EOF on a pipe within
EOF_START_GRACE_S of startup with no audio yet is ignored too: a dead-on-arrival
stdin is not the operator saying stop.
"""
import getpass
import io
import json
import logging
import logging.handlers
import os
import re
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import wave

# ffmpeg lives under /opt/homebrew/bin, which is NOT on the non-interactive ssh PATH.
os.environ["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "")

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
TRANSCRIPT_DIR = os.path.join(HERE, "transcripts")
KEEP_TRANSCRIPTS = 100

BPS = 32000  # bytes/sec: 16000 Hz * 1 ch * 2 bytes
WHISPER = "http://127.0.0.1:8080/v1/audio/transcriptions"
# launchd label of the whisper server restart_whisper() kicks. It is
# MACHINE-specific, and this file is the canonical copy shipped in a public
# repo, so the name is derived from the login user (com.<user>.whisper-server)
# instead of being baked in — a hardcoded person's label here would put a user
# name in the repository. Override with EARS_WHISPER_LABEL when the server's
# label does not follow that convention.
WHISPER_LAUNCHD_LABEL = (os.environ.get("EARS_WHISPER_LABEL")
                         or "com.%s.whisper-server" % getpass.getuser())
PIDFILE = "/tmp/ears-live.pids"

REFRESH = 1.5
MAX_UTT = 30.0
MAXDUR = 0.0     # 0 (or negative) = no session limit; --maxdur S reinstates a cap
MINRMS = 0.0004
NO_SPEECH = 0.55
FILE = None
SESSION = None
MODE = "record"  # record | recover | check
RECOVER_ID = None

HEARTBEAT_S = 5.0
NO_AUDIO_WARN_S = 8.0
# When the client's ssh pipe is gone we keep recording this long (a link blip;
# the client can still stop us and --recover the saved transcript), then stop:
# a recorder nobody is reading must never leave the mic hot.
ORPHAN_GRACE_S = 120.0
# EOF on stdin is a stop (recorder contract §5), but a stdin that was DEAD ON
# ARRIVAL (/dev/null, a closed fd, an ssh whose input chain gave out before the
# mic opened) must not insta-stop a session the operator just began. Inside this
# window, EOF with no audio yet is logged and ignored. Once audio has arrived,
# EOF stops immediately — that is the operator finishing.
EOF_START_GRACE_S = 2.0


def stdin_is_pipe():
    """True only when fd 0 is a pipe or socket — the channel the CLIENT opened.

    Shape A spawns the recorder with a PIPE; shape B goes through ssh, whose
    stdin is a pipe as well. Those are the only invocations where closing stdin
    means "the operator is done". /dev/null, a TTY, a regular file and an
    already-closed fd are NOT that channel: EOF on them carries no meaning, and
    treating it as a stop would end a session the instant it began
    (`stream.py --file x.wav < /dev/null` must still play the whole file).
    A type check is the only reliable test here — timing cannot tell a
    dead-on-arrival /dev/null from a client that hung up after a short session,
    and the audio heuristic is useless for --file, where audio is instant.
    """
    try:
        mode = os.fstat(sys.stdin.fileno()).st_mode
    except (OSError, ValueError, AttributeError):
        return False
    return stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)


def _stdin_kind():
    """Short name for fd 0's type — for the log line only, never the protocol."""
    try:
        mode = os.fstat(sys.stdin.fileno()).st_mode
    except (OSError, ValueError, AttributeError):
        return "absent"
    if stat.S_ISFIFO(mode):
        return "a pipe"
    if stat.S_ISSOCK(mode):
        return "a socket"
    if stat.S_ISCHR(mode):
        return "a tty" if os.isatty(0) else "a character device (/dev/null)"
    if stat.S_ISREG(mode):
        return "a regular file"
    return "not a pipe"

log = logging.getLogger("ears.stream")
_stdout_broken = False
_stdout_broken_at = 0.0
_emit_lock = threading.Lock()


# ---------------------------------------------------------------------------
# logging
# ---------------------------------------------------------------------------

def setup_logging():
    log.setLevel(logging.DEBUG)
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s pid=%(process)d sid=%(sid)s %(message)s")

    class SidFilter(logging.Filter):
        def filter(self, record):
            record.sid = SESSION or "-"
            return True

    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        h = logging.handlers.RotatingFileHandler(
            os.path.join(LOG_DIR, "stream.log"), maxBytes=2_000_000, backupCount=5)
        h.setLevel(logging.INFO)
        h.setFormatter(fmt)
        h.addFilter(SidFilter())
        log.addHandler(h)
    except Exception as exc:  # logging must never stop a recording
        sys.stderr.write("stream.py: file logging unavailable: %r\n" % (exc,))
        try:
            h = logging.StreamHandler(sys.stderr)
            h.setLevel(logging.WARNING)
            h.setFormatter(fmt)
            h.addFilter(SidFilter())
            log.addHandler(h)
        except Exception:
            pass

    def thread_hook(args):
        try:
            log.error("uncaught exception in thread %s: %s",
                      getattr(args.thread, "name", "?"),
                      "".join(traceback.format_exception(
                          args.exc_type, args.exc_value, args.exc_traceback)))
        except Exception:
            pass

    threading.excepthook = thread_hook


def emit(obj):
    """Write one protocol line. A dead ssh pipe never crashes the recorder: the
    transcript is also on disk, so the client can --recover it."""
    global _stdout_broken, _stdout_broken_at
    t = obj.get("type")
    try:
        if t in ("status", "final", "done", "error"):
            log.info("emit %s", json.dumps(obj)[:500])
    except Exception:
        pass
    if _stdout_broken:
        return
    try:
        with _emit_lock:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()
    except (BrokenPipeError, OSError, ValueError) as exc:
        _stdout_broken = True
        _stdout_broken_at = time.time()
        try:
            log.warning("stdout is gone (%r); continuing — transcript is saved to disk", exc)
        except Exception:
            pass


def status(message, state=None):
    obj = {"type": "status", "message": message}
    if state:
        obj["state"] = state
    emit(obj)


# ---------------------------------------------------------------------------
# args
# ---------------------------------------------------------------------------

def parse_args():
    global REFRESH, MAX_UTT, MAXDUR, MINRMS, NO_SPEECH, FILE, WHISPER, SESSION, MODE, RECOVER_ID
    a = sys.argv[1:]
    i = 0
    while i < len(a):
        k = a[i]
        try:
            if k == "--refresh": REFRESH = float(a[i + 1]); i += 2
            elif k == "--maxutt": MAX_UTT = float(a[i + 1]); i += 2
            elif k == "--maxdur": MAXDUR = float(a[i + 1]); i += 2
            elif k == "--minrms": MINRMS = float(a[i + 1]); i += 2
            elif k == "--nospeech": NO_SPEECH = float(a[i + 1]); i += 2
            elif k == "--file": FILE = a[i + 1]; i += 2
            elif k == "--whisper": WHISPER = a[i + 1]; i += 2
            elif k == "--session": SESSION = safe_id(a[i + 1]); i += 2
            elif k == "--recover": MODE = "recover"; RECOVER_ID = safe_id(a[i + 1]); i += 2
            elif k == "--check": MODE = "check"; i += 1
            else:
                log.warning("unknown arg %s", k)
                status("unknown arg %s" % k)
                i += 1
        except (IndexError, ValueError) as exc:
            log.warning("bad value for %s: %r", k, exc)
            status("bad value for %s" % k)
            i += 2


def safe_id(raw):
    s = re.sub(r"[^A-Za-z0-9._-]", "", str(raw or ""))[:80]
    return s or None


# ---------------------------------------------------------------------------
# transcript persistence (the recovery path)
# ---------------------------------------------------------------------------

class Store:
    def __init__(self, sid):
        self.sid = sid
        self.path = os.path.join(TRANSCRIPT_DIR, "%s.json" % sid) if sid else None
        self.failed = False

    def save(self, finals, partial, state, reason=None):
        if not self.path:
            return
        try:
            os.makedirs(TRANSCRIPT_DIR, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"session": self.sid, "pid": os.getpid(), "state": state,
                           "reason": reason, "updated": time.time(),
                           "finals": list(finals), "partial": partial}, f)
            os.replace(tmp, self.path)
            self.failed = False
        except Exception:
            if not self.failed:  # log once per failure streak, not every partial
                log.exception("could not save transcript to %s", self.path)
            self.failed = True


def prune_transcripts():
    try:
        if not os.path.isdir(TRANSCRIPT_DIR):
            return
        files = [os.path.join(TRANSCRIPT_DIR, n) for n in os.listdir(TRANSCRIPT_DIR)
                 if n.endswith(".json")]
        files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for p in files[KEEP_TRANSCRIPTS:]:
            try:
                os.unlink(p)
            except OSError:
                log.warning("could not prune %s", p)
    except Exception:
        log.exception("transcript prune failed")


def recover(sid):
    """Replay a saved session in protocol form; the client parses it like a live run."""
    if not sid:
        emit({"type": "error", "message": "--recover needs a session id"})
        return 2
    path = os.path.join(TRANSCRIPT_DIR, "%s.json" % sid)
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        log.warning("recover: no saved transcript for %s", sid)
        emit({"type": "error", "message": "no saved transcript for session %s" % sid})
        emit({"type": "done", "text": "", "reason": "recovered"})
        return 1
    except Exception as exc:
        log.exception("recover: unreadable %s", path)
        emit({"type": "error", "message": "saved transcript unreadable: %s" % exc})
        emit({"type": "done", "text": "", "reason": "recovered"})
        return 1
    finals = [str(t) for t in data.get("finals") or [] if str(t).strip()]
    status("recovered session %s (state=%s, %d segment(s))"
           % (sid, data.get("state"), len(finals)), state="recovered")
    for n, t in enumerate(finals, 1):
        emit({"type": "final", "seq": n, "text": t, "full": " ".join(finals[:n])})
    partial = str(data.get("partial") or "").strip()
    if partial:
        emit({"type": "partial", "seq": len(finals) + 1, "text": partial})
    emit({"type": "done", "text": " ".join(finals), "reason": "recovered",
          "state": data.get("state")})
    return 0


# ---------------------------------------------------------------------------
# whisper
# ---------------------------------------------------------------------------

def whisper_base():
    m = re.match(r"^(https?://[^/]+)", WHISPER)
    return m.group(1) if m else "http://127.0.0.1:8080"


def whisper_alive(timeout=3.0):
    try:
        with urllib.request.urlopen(whisper_base() + "/", timeout=timeout) as r:
            return 200 <= r.status < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500  # it answered; the root path just may not exist
    except Exception as exc:
        log.info("whisper not answering at %s: %r", whisper_base(), exc)
        return False


def kick_whisper():
    """Best effort: restart the launchd-managed whisper server."""
    try:
        uid = os.getuid()
        r = subprocess.run(["launchctl", "kickstart", "-k",
                            "gui/%d/%s" % (uid, WHISPER_LAUNCHD_LABEL)],
                           capture_output=True, text=True, timeout=10)
        log.warning("whisper kickstart exit=%s err=%s", r.returncode, r.stderr.strip()[:300])
        return r.returncode == 0
    except Exception:
        log.exception("whisper kickstart failed")
        return False


def ensure_whisper_async():
    def run():
        try:
            if whisper_alive():
                return
            status("whisper server not answering — restarting it", state="whisper-down")
            kick_whisper()
            deadline = time.time() + 30
            while time.time() < deadline:
                if whisper_alive():
                    status("whisper server is back", state="whisper-up")
                    return
                time.sleep(1)
            emit({"type": "error",
                  "message": "whisper server at %s is down; audio is still being "
                             "recorded and will be transcribed if it comes back" % whisper_base()})
        except Exception:
            log.exception("ensure_whisper failed")
    threading.Thread(target=run, name="whisper-check", daemon=True).start()


def transcribe(pcm: bytes):
    """Returns the whisper result dict, or None when the call itself failed (so the
    caller keeps the audio and retries instead of treating it as silence)."""
    tmp = "/tmp/ears-live-%d-%d.wav" % (os.getpid(), threading.get_ident())
    try:
        buf = io.BytesIO()
        w = wave.open(buf, "wb")
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
        w.close()
        with open(tmp, "wb") as f:
            f.write(buf.getvalue())
        r = subprocess.run(
            ["curl", "-sS", "--max-time", "90", WHISPER,
             "-F", "file=@%s" % tmp, "-F", "model=whisper-1",
             "-F", "response_format=verbose_json"],
            capture_output=True, text=True, timeout=100)
        if r.returncode != 0 or not r.stdout:
            log.warning("whisper call failed: exit=%s err=%s", r.returncode, r.stderr.strip()[:300])
            return None
        try:
            return json.loads(r.stdout)
        except json.JSONDecodeError:
            log.warning("whisper returned non-JSON: %r", r.stdout[:300])
            return None
    except subprocess.TimeoutExpired:
        log.warning("whisper call timed out")
        return None
    except Exception:
        log.exception("transcribe failed")
        return None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# whisper's non-speech annotations: *cough*, [BLANK_AUDIO], (music), ♪ ... ♪
_ANNOT = re.compile(r"\*[^*]{0,40}\*|\[[^\]]{0,40}\]|\([^)]{0,40}\)|[♪♫]+")


def clean_text(t):
    s = _ANNOT.sub(" ", str(t or ""))
    return " ".join(s.split())


def interpret(result):
    """Return (text, is_speech)."""
    try:
        segs = result.get("segments", []) if isinstance(result, dict) else []
        if not segs:
            return "", False
        text = clean_text(result.get("text", ""))
        nsps = [s.get("no_speech_prob", 0.0) for s in segs if isinstance(s, dict)]
        if nsps and min(nsps) > NO_SPEECH:
            return "", False
        if not text:
            return "", False
        return text, True
    except Exception:
        log.exception("interpret failed on %r", str(result)[:300])
        return "", False


def rms_of(pcm: bytes) -> float:
    try:
        n = len(pcm) // 2
        if n == 0:
            return 0.0
        pcm = pcm[:n * 2]
        vals = struct.unpack("<%dh" % n, pcm)
        step = max(1, n // 16000)
        vals = vals[::step]
        return (sum(v * v for v in vals) / len(vals)) ** 0.5 / 32768.0
    except Exception:
        log.exception("rms failed")
        return 1.0  # unknown loudness: let whisper decide rather than drop it


# ---------------------------------------------------------------------------
# stale recorders (one microphone, one recorder)
# ---------------------------------------------------------------------------

def proc_cmd(pid):
    try:
        r = subprocess.run(["ps", "-p", str(int(pid)), "-o", "command="],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip()
    except Exception:
        return ""


def stop_stale_recorder():
    try:
        with open(PIDFILE) as f:
            old = json.load(f)
    except FileNotFoundError:
        return
    except Exception:
        log.exception("unreadable pidfile %s; removing", PIDFILE)
        try:
            os.unlink(PIDFILE)
        except OSError:
            pass
        return
    try:
        py, ff = old.get("py"), old.get("ffmpeg")
        if py and int(py) != os.getpid() and "stream.py" in proc_cmd(py):
            log.warning("stopping a previous recorder still running (pid %s)", py)
            status("stopping a previous recorder that was still running (pid %s)" % py)
            try:
                os.kill(int(py), signal.SIGTERM)
            except ProcessLookupError:
                pass
            for _ in range(80):
                if "stream.py" not in proc_cmd(py):
                    break
                time.sleep(0.1)
            if "stream.py" in proc_cmd(py):
                log.warning("previous recorder %s ignored SIGTERM; killing", py)
                try:
                    os.kill(int(py), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if ff and "avfoundation" in proc_cmd(ff):
            log.warning("killing leftover ffmpeg %s holding the mic", ff)
            try:
                os.kill(int(ff), signal.SIGKILL)
            except ProcessLookupError:
                pass
    except Exception:
        log.exception("stale recorder cleanup failed")


# ---------------------------------------------------------------------------
# audio sources
# ---------------------------------------------------------------------------

class MicSource:
    def __init__(self):
        self.proc = None
        self.err_tail = []

    def start(self):
        self.proc = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error",
             "-f", "avfoundation", "-i", ":0",
             "-f", "s16le", "-ar", "16000", "-ac", "1", "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def drain():
            try:
                for raw in self.proc.stderr:
                    line = raw.decode("utf-8", "replace").rstrip()
                    if line:
                        self.err_tail = (self.err_tail + [line])[-10:]
                        log.warning("ffmpeg: %s", line)
            except Exception:
                log.exception("ffmpeg stderr drain failed")

        threading.Thread(target=drain, name="ffmpeg-stderr", daemon=True).start()
        log.info("ffmpeg started pid=%s", self.proc.pid)
        return self.proc.pid

    def read(self):
        try:
            return self.proc.stdout.read(BPS // 2)
        except Exception:
            log.exception("mic read failed")
            return b""

    def describe_failure(self):
        code = self.proc.poll() if self.proc else None
        tail = " | ".join(self.err_tail[-3:])
        return "ffmpeg exit %s%s" % (code, (": " + tail) if tail else "")

    def stop(self):
        try:
            if self.proc and self.proc.poll() is None:
                try:
                    self.proc.terminate()
                except Exception:
                    log.exception("ffmpeg terminate failed")
                time.sleep(0.2)
                if self.proc.poll() is None:
                    try:
                        self.proc.kill()
                    except Exception:
                        log.exception("ffmpeg kill failed")
                try:
                    self.proc.wait(timeout=3)
                except Exception:
                    log.exception("ffmpeg wait failed")
        except Exception:
            log.exception("MicSource.stop failed")


class FileSource:
    def __init__(self, path):
        self.path = path
        self.data = b""
        self.pos = 0

    def start(self):
        w = wave.open(self.path, "rb")
        try:
            if w.getframerate() != 16000 or w.getnchannels() != 1 or w.getsampwidth() != 2:
                raise ValueError("file must be 16kHz mono 16-bit")
            self.data = w.readframes(w.getnframes())
        finally:
            w.close()
        return 0

    def read(self):
        if self.pos >= len(self.data):
            return b""
        chunk = self.data[self.pos:self.pos + BPS // 2]
        self.pos += len(chunk)
        return chunk

    def describe_failure(self):
        return "file source ended"

    def stop(self):
        pass


# ---------------------------------------------------------------------------
# health check
# ---------------------------------------------------------------------------

def check():
    ok = True
    status("python %s at %s" % (sys.version.split()[0], sys.executable))
    try:
        r = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=10)
        status("ffmpeg: %s" % (r.stdout.splitlines()[0] if r.stdout else "exit %s" % r.returncode))
    except Exception as exc:
        ok = False
        log.exception("check: ffmpeg missing")
        emit({"type": "error", "message": "ffmpeg not runnable: %s" % exc})
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-f", "avfoundation",
                            "-list_devices", "true", "-i", ""],
                           capture_output=True, text=True, timeout=15)
        audio, on = [], False
        for line in r.stderr.splitlines():
            if "audio devices" in line.lower():
                on = True
                continue
            if on:
                m = re.search(r"\[(\d+)\]\s+(.*)$", line)
                if m:
                    audio.append("%s=%s" % (m.group(1), m.group(2)))
        status("mic devices: %s (recording uses :0)" % (", ".join(audio) or "none found"))
        if not audio:
            ok = False
            emit({"type": "error", "message": "no audio input devices visible to ffmpeg"})
    except Exception as exc:
        log.exception("check: device list failed")
        status("could not list mic devices: %s" % exc)
    if whisper_alive():
        status("whisper: up at %s" % whisper_base())
    else:
        ok = False
        emit({"type": "error", "message": "whisper not answering at %s" % whisper_base()})
    try:
        with open(PIDFILE) as f:
            old = json.load(f)
        alive = "stream.py" in proc_cmd(old.get("py") or 0)
        status("recorder pidfile: %s (%s)" % (old, "RUNNING" if alive else "stale"))
    except FileNotFoundError:
        status("recorder: none running")
    except Exception as exc:
        status("recorder pidfile unreadable: %s" % exc)
    status("logs: %s   transcripts: %s" % (LOG_DIR, TRANSCRIPT_DIR))
    emit({"type": "done", "text": "", "reason": "check", "ok": ok})
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# recording
# ---------------------------------------------------------------------------

def record():
    if not SESSION:
        globals()["SESSION"] = time.strftime("s%Y%m%d-%H%M%S-") + str(os.getpid())
    store = Store(SESSION)
    prune_transcripts()
    stop_stale_recorder()

    committed = []       # finalized utterance texts
    state = {"partial": "", "reason": "eof"}
    start_t = time.time()  # stdin-EOF grace window is measured from here (see stdin_watch)

    status("starting recorder (session %s)" % SESSION, state="starting")
    if not FILE:
        ensure_whisper_async()

    src = FileSource(FILE) if FILE else MicSource()
    try:
        ffmpeg_pid = src.start()
    except Exception as exc:
        log.exception("audio source failed to start")
        emit({"type": "error", "message": "could not start audio capture: %s" % exc})
        store.save(committed, "", "failed", "error")
        emit({"type": "done", "text": "", "reason": "error"})
        return 1

    try:
        with open(PIDFILE, "w") as f:
            json.dump({"py": os.getpid(), "ffmpeg": ffmpeg_pid, "session": SESSION}, f)
    except OSError:
        log.exception("could not write pidfile %s", PIDFILE)

    buf = bytearray()
    buf_start = [0.0]
    eof = [False]
    stop = [False]
    input_stop = [False]
    got_audio = [False]
    lock = threading.Lock()

    def reader():
        try:
            while True:
                data = src.read()
                if not data:
                    eof[0] = True
                    break
                with lock:
                    buf.extend(data)
                if not got_audio[0]:
                    got_audio[0] = True
                    status("🎙 mic live — recording (refresh=%.1fs maxutt=%.0fs maxdur=%s)" % (
                        REFRESH, MAX_UTT, "off" if MAXDUR <= 0 else "%.0fs" % MAXDUR),
                        state="recording")
        except Exception:
            log.exception("reader thread crashed")
            eof[0] = True

    threading.Thread(target=reader, name="reader", daemon=True).start()

    def total():
        with lock:
            return buf_start[0] + len(buf) / BPS

    def window(a, b):
        with lock:
            i = int((a - buf_start[0]) * BPS)
            j = int((b - buf_start[0]) * BPS)
            return bytes(buf[max(i, 0):min(j, len(buf))])

    def trim(utt_start):
        keep_from = max(utt_start, total() - (MAX_UTT + 5))
        with lock:
            d = int((keep_from - buf_start[0]) * BPS)
            d -= d % 2
            if d > 0:
                del buf[:d]
                buf_start[0] += d / BPS

    def on_signal(signum, frame):
        log.info("signal %s received; finalizing", signum)
        stop[0] = True

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(s, on_signal)
        except Exception:
            log.exception("could not install handler for %s", s)

    def stdin_watch():
        try:
            if sys.stdin is None:
                return
            for line in sys.stdin:
                if line.strip().lower() == "stop":
                    log.info("stop line on stdin")
                    input_stop[0] = True
                    stop[0] = True
                    return
            # EOF on our stdin. The client (the dictation mod) closes the pipe
            # after writing `stop\n`, so a clean EOF here means the client is
            # done with us even if the line never arrived (a client killed
            # mid-write, a `sh -c "ssh …"` wrapper whose stdin chain broke).
            # The recorder contract (§5) requires EOF to stop us: without this
            # the client waits out its whole done-timeout and then SIGKILLs us,
            # losing the trailing utterance.
            #
            # But only a PIPE can carry that meaning. /dev/null, a closed fd, a
            # TTY or a regular file all sit at EOF from the first instant, and
            # stopping on those would end a session the operator just began —
            # so the channel is checked by TYPE, not by any timing heuristic
            # (`--file … < /dev/null` has audio immediately and must still run).
            if not stdin_is_pipe():
                log.info("stdin is not a pipe (fd 0 is %s) — EOF is not a stop",
                         _stdin_kind())
                return
            waited = time.time() - start_t
            if not got_audio[0] and waited < EOF_START_GRACE_S:
                # The pipe was dead on arrival (cron, an ssh that got EOF
                # before the mic opened): that is NOT the operator saying stop.
                log.info("stdin closed %.2fs after start (no audio yet) — not treating as stop",
                         waited)
                return
            log.info("EOF on stdin after %.1fs; finalizing", waited)
            input_stop[0] = True
            stop[0] = True
        except (OSError, ValueError):
            return
        except Exception:
            log.exception("stdin watcher failed")

    if sys.stdin is not None:
        threading.Thread(target=stdin_watch, name="stdin", daemon=True).start()

    seq = [0]

    def commit(text):
        committed.append(text)
        seq[0] += 1
        state["partial"] = ""
        emit({"type": "final", "seq": seq[0], "text": text, "full": " ".join(committed)})
        store.save(committed, "", "recording")

    utt_start = 0.0
    t0 = time.time()
    last_refresh = 0.0
    last_beat = t0
    whisper_fail_streak = 0
    warned_no_audio = False
    store.save(committed, "", "recording")

    try:
        while not stop[0]:
            now = time.time()
            if now - last_beat >= HEARTBEAT_S:
                last_beat = now
                emit({"type": "heartbeat", "elapsed": round(now - t0, 1),
                      "segments": len(committed), "audio": got_audio[0]})
            if not got_audio[0] and not warned_no_audio and now - t0 > NO_AUDIO_WARN_S and not FILE:
                warned_no_audio = True
                emit({"type": "error",
                      "message": "no audio from the microphone after %ds (%s). If this is a "
                                 "permissions problem: System Settings › Privacy & Security › "
                                 "Microphone must allow the ssh/terminal app." % (
                                     NO_AUDIO_WARN_S, src.describe_failure())})
            if _stdout_broken and now - _stdout_broken_at >= ORPHAN_GRACE_S:
                log.warning("client gone for %.0fs; finalizing so the mic is not left hot",
                            now - _stdout_broken_at)
                state["reason"] = "orphaned"
                break
            if MAXDUR > 0 and now - t0 >= MAXDUR:
                state["reason"] = "timeout"
                break
            cur = total()
            if eof[0] and cur - utt_start < 0.5:
                state["reason"] = "eof"
                break
            if cur - utt_start < 0.5:
                time.sleep(0.05)
                continue
            if (now - last_refresh) < REFRESH and not eof[0]:
                time.sleep(0.05)
                continue

            pcm = window(utt_start, cur)
            if len(pcm) / BPS < 0.4:
                trim(utt_start)
                continue

            if rms_of(pcm) < MINRMS:
                if cur - utt_start > 2.0:
                    utt_start = cur
                last_refresh = now
                trim(utt_start)
                continue

            res = transcribe(pcm)
            last_refresh = time.time()
            if res is None:
                # whisper failed: keep the audio and retry next refresh — never treat
                # a failed call as silence (v1 dropped the utterance here).
                whisper_fail_streak += 1
                if whisper_fail_streak in (1, 5, 20):
                    emit({"type": "error",
                          "message": "transcription failed %d time(s) in a row; still "
                                     "recording, retrying" % whisper_fail_streak})
                if whisper_fail_streak == 3:
                    ensure_whisper_async()
                if cur - utt_start > MAX_UTT:
                    log.error("dropping %.1fs of untranscribed audio after repeated whisper failures",
                              cur - utt_start)
                    utt_start = cur - MAX_UTT / 2
                time.sleep(min(5.0, 0.5 * whisper_fail_streak))
                continue
            if whisper_fail_streak:
                status("transcription recovered after %d failure(s)" % whisper_fail_streak)
                whisper_fail_streak = 0

            text, is_speech = interpret(res)
            if is_speech:
                seq[0] += 1
                state["partial"] = text
                emit({"type": "partial", "seq": seq[0], "text": text})
                store.save(committed, text, "recording")

            dur = cur - utt_start
            if (dur > 2.0 and not is_speech) or dur > MAX_UTT:
                if text:
                    commit(text)
                elif state["partial"]:
                    # silence after speech: whisper said "no speech" for the full window,
                    # but the last partial was real — keep it rather than lose it
                    commit(state["partial"])
                utt_start = cur
            trim(utt_start)

            if eof[0]:
                state["reason"] = "eof"
                break
    except Exception as exc:
        log.exception("recording loop crashed")
        emit({"type": "error", "message": "recorder crashed: %s (transcript so far is kept)" % exc})
        state["reason"] = "error"

    # final flush: commit any pending utterance
    try:
        cur = total()
        if cur - utt_start >= 0.5:
            pcm = window(utt_start, cur)
            if rms_of(pcm) >= MINRMS:
                res = transcribe(pcm)
                text, _ = interpret(res) if res is not None else ("", False)
                if text:
                    commit(text)
                elif state["partial"]:
                    commit(state["partial"])
            elif state["partial"]:
                commit(state["partial"])
        elif state["partial"]:
            commit(state["partial"])
    except Exception:
        log.exception("final flush failed")
        if state["partial"]:
            try:
                commit(state["partial"])
            except Exception:
                log.exception("committing the last partial failed")

    if not got_audio[0] and not FILE:
        emit({"type": "error", "message": "the microphone never produced audio (%s)" % src.describe_failure()})

    src.stop()
    try:
        with open(PIDFILE) as f:
            mine = json.load(f).get("py") == os.getpid()
        if mine:
            os.unlink(PIDFILE)
    except FileNotFoundError:
        pass
    except Exception:
        log.exception("pidfile cleanup failed")

    reason = state["reason"]
    if input_stop[0]:
        reason = "stop"
    elif reason == "eof" and stop[0]:
        reason = "signal"
    store.save(committed, "", "done", reason)
    log.info("session done: reason=%s segments=%d chars=%d elapsed=%.1fs",
             reason, len(committed), len(" ".join(committed)), time.time() - t0)
    emit({"type": "done", "text": " ".join(committed), "reason": reason, "session": SESSION})
    return 0


def main():
    setup_logging()
    parse_args()
    log.info("start mode=%s argv=%s", MODE, sys.argv[1:])
    if MODE == "recover":
        return recover(RECOVER_ID)
    if MODE == "check":
        return check()
    return record()


if __name__ == "__main__":
    try:
        code = main()
    except SystemExit:
        raise
    except BaseException as exc:
        try:
            log.exception("fatal")
        except Exception:
            pass
        emit({"type": "error", "message": "recorder failed: %s" % exc})
        emit({"type": "done", "text": "", "reason": "error"})
        code = 1
    try:
        sys.stdout.flush()
    except Exception:
        pass
    sys.exit(code or 0)
