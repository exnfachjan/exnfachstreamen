"""Live log for the control room: one feed per streamer, merged from

    panel      what was done in the dashboard (start, stop, scene, errors)
    watchdog   failover decisions          data/logs/watchdog-<id>.log
    obs        OBS's own log               data/logs/obs-<id>/<newest>.txt
    twitch     ffmpeg relay per channel    data/logs/restream-<id>-<channel>.log
    camera     RTMP -> SRT bridge          data/logs/live-<publish key>.log

The files are written by the other containers into data/logs (bind mounts in
docker-compose.yml and the provisioner). A background thread tails them once
a second and stamps every new line with the time it arrived, which is what
makes sources without their own timestamps (ffmpeg) sortable at all.

ffmpeg's -stats lines are not log lines but a running status; the newest one
per source is kept aside and shown above the log (bitrate, speed).

Secrets - stream keys, the OBS password - are replaced before a line is
stored, so the feed is safe to show to operators.
"""

import os
import re
import threading
import time
from collections import deque

import stack

LOG_DIR = stack.DATA / "logs"
RING = 600                  # lines kept per streamer
FIRST_READ = 4096           # bytes read from a file that existed at boot
NEW_FILE_READ = 32768       # ... and from one that appeared later
TRUNCATE_AT = 5 * 1024 ** 2  # ffmpeg logs grow forever; the reader trims them

STATS_RE = re.compile(r"^\s*(frame=|size=)")
OBS_TIME_RE = re.compile(r"^\d\d:\d\d:\d\d\.\d{3}: ")
PY_TIME_RE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ (INFO|WARNING|ERROR) ")
ERR_RE = re.compile(r"error|fail|invalid|refused|unable|could not|cannot|denied|broken pipe", re.I)
DIGITS_RE = re.compile(r"\d+")
REPEAT_REPORT = 5.0         # seconds between "same message again" summaries
REPEAT_WINDOW = 1.0         # only lines this close together count as a flood
# OBS prints its whole log to stdout as well; in the console those lines are
# duplicates of the "obs" source. What stays: gpu/render checks, crash
# reports, and what FFmpeg/SRT print outside OBS's log.
CONSOLE_DUP_RE = re.compile(r"^(info|warning|error|debug): |^\t")
WARN_RE = re.compile(r"warn|retry|reconnect|timeout|-> BRB|dropp|lag", re.I)


class Feed:
    def __init__(self):
        self.lines = deque(maxlen=RING)
        self.seq = 0
        self.stats = {}
        self.lock = threading.Lock()
        # A message that only differs in its numbers (SRT's "No room to store
        # incoming packet seqno ..." comes hundreds of times a second) is kept
        # once, then summed up every few seconds instead of flooding the ring.
        self.last_key = None
        self.repeats = 0
        self.repeat_level = "info"
        self.repeat_at = 0.0
        self.last_at = 0.0

    def _append(self, source, text, level):
        self.seq += 1
        self.lines.append({"seq": self.seq, "ts": time.time(), "src": source,
                           "text": text[:500], "level": level})

    def _flush_repeats(self):
        if self.repeats:
            self._append(self.last_key[0], f"\u2191 same message {self.repeats} more times",
                         self.repeat_level)
            self.repeats = 0
        self.repeat_at = time.monotonic()

    def add(self, source, text, level=None):
        text = text.rstrip()
        if not text:
            return
        if level is None:
            level = "err" if ERR_RE.search(text) else "warn" if WARN_RE.search(text) else "info"
        key = (source, DIGITS_RE.sub("#", text))
        now = time.monotonic()
        with self.lock:
            fast, self.last_at = now - self.last_at < REPEAT_WINDOW, now
            if key == self.last_key and fast:
                self.repeats += 1
                self.repeat_level = level
                if time.monotonic() - self.repeat_at >= REPEAT_REPORT:
                    self._flush_repeats()
                return
            self._flush_repeats()
            self.last_key = key
            self._append(source, text, level)

    def since(self, seq):
        with self.lock:
            return self.seq, [x for x in self.lines if x["seq"] > seq], dict(self.stats)


_feeds = {}
_feeds_lock = threading.Lock()
_files = {}        # path -> [offset, partial line]
_booted = False


def feed(tid):
    with _feeds_lock:
        return _feeds.setdefault(tid, Feed())


def event(t, text, level=None):
    """Something done through the panel, shown as source 'panel'."""
    feed(t.id).add("panel", redact(t, text), level)


def redact(t, text):
    secrets = [stack_key for stack_key in (t.publish_key, t.play_key, t.restream_key,
                                           os.environ.get("OBS_WS_PASSWORD", "")) if stack_key]
    try:
        secrets += [c["key"] for c in stack.load_config(t)["twitch_channels"]]
        secrets += [o["url"].split("/")[-1] for o in stack.load_config(t)["overlays"]]
    except Exception:
        pass
    for s in secrets:
        if len(s) >= 6:
            text = text.replace(s, s[:3] + "…")
    return text


def _sources(t):
    """(label, path) for every file that belongs to streamer t right now."""
    out = [("watchdog", LOG_DIR / f"watchdog-{t.id}.log")]
    obs_dir = LOG_DIR / f"obs-{t.id}"
    # The container's console: the gpu check, crash reports, anything OBS
    # prints outside its own log file.
    out.append(("console", obs_dir / "console.log"))
    try:
        newest = max(obs_dir.glob("*.txt"), key=lambda p: p.stat().st_mtime)
        out.append(("obs", newest))
    except (ValueError, OSError):
        pass
    names = {}
    try:
        names = {c["id"]: c["name"] for c in stack.load_config(t)["twitch_channels"]}
    except Exception:
        pass
    for p in LOG_DIR.glob(f"restream-{t.id}-*.log"):
        cid = p.stem.rsplit("-", 1)[-1]
        out.append((f"twitch · {names.get(cid, cid)}", p))
    out.append(("camera", LOG_DIR / f"live-{t.publish_key}.log"))
    return out


def _clean(label, line):
    level = None
    if label == "console" and CONSOLE_DUP_RE.match(line):
        return None, None
    if label == "obs":
        line = OBS_TIME_RE.sub("", line)
    elif label == "watchdog":
        m = PY_TIME_RE.match(line)
        if m:
            level = {"ERROR": "err", "WARNING": "warn"}.get(m.group(1))
            line = line[m.end():]
    return line, level


def _stats(line):
    """'frame= 120 fps= 60 ... bitrate=6806.3kbits/s speed=0.493x' -> short."""
    kv = dict(re.findall(r"(\w+)=\s*(\S+)", line))
    parts = []
    if "bitrate" in kv and kv["bitrate"] != "N/A":
        try:
            parts.append(f"{float(kv['bitrate'].replace('kbits/s', '')) / 1000:.1f} Mb/s")
        except ValueError:
            pass
    if "speed" in kv:
        parts.append(f"speed {kv['speed']}")
    if "fps" in kv:
        parts.append(f"{kv['fps']} fps")
    return " · ".join(parts)


def _read(t, f, label, path):
    try:
        st = path.stat()
    except OSError:
        return
    state = _files.get(path)
    if state is None:
        start = max(0, st.st_size - (FIRST_READ if not _booted else NEW_FILE_READ))
        state = _files[path] = [start, ""]
        state.append(start > 0)        # first line read is a fragment
    if st.st_size < state[0]:          # truncated or replaced
        state[0], state[1] = 0, ""
    if st.st_size == state[0]:
        return
    try:
        with open(path, "rb") as fh:
            fh.seek(state[0])
            chunk = fh.read(256 * 1024)
    except OSError:
        return
    state[0] += len(chunk)
    text = state[1] + chunk.decode("utf-8", "replace")
    pieces = re.split(r"[\r\n]", text)
    state[1] = pieces.pop()            # unfinished last line
    if len(state) > 2 and pieces:      # fragment flag, set on first read
        if state.pop():
            pieces.pop(0)
    for line in pieces:
        if not line.strip():
            continue
        line = redact(t, line)
        if STATS_RE.match(line):
            summary = _stats(line)
            if summary:
                with f.lock:
                    f.stats[label] = {"text": summary, "ts": time.time()}
            continue
        line, level = _clean(label, line)
        if line is not None:
            f.add(label, line, level)
    # ffmpeg appends with O_APPEND, so trimming under it is safe.
    if label != "obs" and label != "watchdog" and state[0] > TRUNCATE_AT:
        try:
            os.truncate(path, 0)
            state[0], state[1] = 0, ""
        except OSError:
            pass


def _loop():
    global _booted
    while True:
        try:
            for t in stack.tenants():
                f = feed(t.id)
                for label, path in _sources(t):
                    _read(t, f, label, path)
            _booted = True
        except Exception:
            pass
        time.sleep(1)


def start():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=_loop, daemon=True, name="livelog").start()
