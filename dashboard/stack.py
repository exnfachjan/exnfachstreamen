# Copyright (c) 2026 exnfachjan
# Licensed under the Apache License 2.0 with the Commons Clause - see LICENSE
# in the repository root. Selling this software is not permitted.
"""The streamer's pipeline and everything the panel keeps about it.

One stack, one streamer: an ingest key pair in sls (registered by the ingest
container from .env), the OBS instance with its watchdog, a restream
application in nginx with the Twitch targets, a config file and a media
folder.

The nginx application is still called restream-main and the logs live in
data/logs/obs-main and *-main.log: names from earlier versions, kept so
existing installs need no migration.
"""

import json
import os
import re
import secrets
import shlex
import threading
from pathlib import Path

import requests

from obsws import Client

OBS_PORT = int(os.environ.get("OBS_PORT", "4455"))
OBS_PASSWORD = os.environ["OBS_WS_PASSWORD"]
STATS_URL = os.environ.get("INGEST_STATS_URL", "http://ingest:8080")

PUBLIC_HOST = os.environ.get("PUBLIC_HOST", "")
SRTLA_PORT = os.environ.get("SRTLA_PORT", "5000")
SRT_PORT = os.environ.get("SRT_PORT", "4001")
RTMP_PORT = os.environ.get("RTMP_PORT", "1935")

DATA = Path(os.environ.get("DATA_DIR", "/srv/data"))
RESTREAM_DIR = Path(os.environ.get("RESTREAM_DIR", "/restream.d"))
# Printable, short. Rendered as text everywhere, never as HTML.
LABEL_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,64}$")
# Twitch stream keys go into an nginx config as a command argument. Quoting
# for nginx and for a shell at the same time is easy to get wrong, so the
# charset is restricted instead - nothing here can break out of a token.
STREAM_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")

# Shared with watchdog/watchdog.py - change both or neither.
SCENE_LIVE = "LIVE"
SCENE_BRB = "BRB"
SOURCE_INGEST = "Ingest"
SOURCE_BRB_MEDIA = "BRB Media"
SOURCE_BRB_IMAGE = "BRB Image"
SOURCE_BRB_PLAYER = "BRB Player"
SCENE_TESTBILD = "Testbild"   # created and kept by the watchdog
SCENE_ALERTS = "Alerts"       # browser overlays; nested into every scene by the watchdog

TWITCH_HOST, TWITCH_APP = "live.twitch.tv", "app"


def atomic_write(path, text, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    if mode is not None:
        os.chmod(tmp, mode)
    tmp.replace(path)


# --------------------------------------------------------------- streamer ---

class Streamer:
    """Keys from .env, paths under data/, names inside the compose network."""

    id = "main"

    def __init__(self):
        self.publish_key = os.environ["PUBLISH_KEY"]
        self.play_key = os.environ["PLAY_KEY"]
        self.restream_key = os.environ["RESTREAM_KEY"]

    root = DATA
    config_file = DATA / "config" / "config.json"
    media_dir = DATA / "media" / "brb"
    clips_dir = media_dir / "clips"

    # The same media folder as OBS sees it.
    def obs_path(self, path):
        return "/media/brb/" + str(path.relative_to(self.media_dir)).replace(os.sep, "/")

    obs_host = "obs"
    watchdog_url = "http://watchdog:8081"
    restream_app = "restream-main"
    player_url = "http://dashboard:8000/brb/player"


STREAMER = Streamer()


def is_publish_key(key):
    return bool(key) and secrets.compare_digest(key, STREAMER.publish_key)


# ----------------------------------------------------------------- config ---
# config.json. The watchdog reads the same file (live_scenes,
# failover_enabled), so missing keys are written back on boot.

CLIP_RANGES = ("24hr", "7d", "30d", "6m", "1y", "all")
CLIP_PICKS = ("top", "random")
CLIP_MAX_LENS = (0, 15, 20, 30, 45, 60)

_cfg_lock = threading.RLock()


def _pick(value, allowed, default):
    return value if value in allowed else default


def load_config(t):
    try:
        raw = json.loads(t.config_file.read_text())
    except (OSError, ValueError):
        raw = {}
    p = raw.get("brb_player") if isinstance(raw.get("brb_player"), dict) else {}
    words = lambda v: [w for w in (v or []) if isinstance(w, str)][:30]
    live = [s for s in raw.get("live_scenes") or [] if isinstance(s, str) and s
            and s not in (SCENE_BRB, SCENE_LIVE, SCENE_TESTBILD, SCENE_ALERTS)]
    try:
        volume = max(0, min(100, int(p.get("volume", 60))))
    except (TypeError, ValueError):
        volume = 60
    return {
        "twitch_channels": [c for c in raw.get("twitch_channels") or []
                            if isinstance(c, dict) and {"id", "name", "key"} <= c.keys()],
        "brb_file": raw.get("brb_file"),
        "brb_player": {
            "mode": "clips" if p.get("mode") in ("clips", "both") else "off",
            "clips_channel": p.get("clips_channel") or "",
            "clips_range": _pick(p.get("clips_range"), CLIP_RANGES, "7d"),
            "clips_pick": _pick(p.get("clips_pick"), CLIP_PICKS, "top"),
            "clips_max_len": _pick(p.get("clips_max_len"), CLIP_MAX_LENS, 0),
            "clips_len_mode": "cut" if p.get("clips_len_mode") == "cut" else "skip",
            "clips_exclude": words(p.get("clips_exclude")),
            "clips_creators": words(p.get("clips_creators")),
            "overlay_info": p.get("overlay_info") is not False,
            "overlay_timer": bool(p.get("overlay_timer", False)),
            "shuffle": bool(p.get("shuffle", True)),
            "volume": volume,
        },
        "overlays": [{"id": o["id"], "name": o["name"], "url": o["url"],
                      "enabled": o.get("enabled") is not False}
                     for o in raw.get("overlays") or []
                     if isinstance(o, dict) and {"id", "name", "url"} <= o.keys()],
        # LIVE is the floor the watchdog falls back to: always present, first.
        "live_scenes": [SCENE_LIVE] + live,
        # Only an explicit false pauses failover (same rule as the watchdog).
        "failover_enabled": raw.get("failover_enabled") is not False,
    }


def save_config(t, cfg):
    atomic_write(t.config_file, json.dumps(cfg, indent=2))


def update_config(t, fn):
    """Read-modify-write under the lock; fn mutates the dict in place."""
    with _cfg_lock:
        cfg = load_config(t)
        fn(cfg)
        save_config(t, cfg)
        return cfg


# --------------------------------------------------------------- restream ---

def write_restream(t, channels):
    """One nginx-rtmp application: OBS pushes into it, and one
    ffmpeg relay per Twitch channel pushes out of it (ingest/conf/
    push-to-rtmp.sh). ffmpeg rather than nginx's own `push`, which crashes the
    whole worker when a target resolves to an unreachable IPv6 address.
    ingest/conf/reload-watcher.sh reloads nginx when this folder changes."""
    lines = [
        f"application {t.restream_app} {{",
        "    live on;",
        "    record off;",
        "    notify_method post;",
        "    on_publish http://dashboard:8000/rtmp/auth/restream;",
    ]
    for c in channels:
        if not STREAM_KEY_RE.match(c["key"]) or not re.match(r"^[0-9a-f]{8}$", c["id"]):
            continue   # validated on input already; never let a bad one through
        lines.append(
            "    exec_push /usr/local/bin/push-to-rtmp.sh $name "
            f"{shlex.quote(TWITCH_HOST)} {shlex.quote(TWITCH_APP)} {c['key']} $app "
            f">>/var/log/exnfach/restream-{t.id}-{c['id']}.log 2>&1;")
    lines.append("}")
    # Historical file name, kept on purpose: a second file with the
    # same application name would stop nginx from loading either.
    atomic_write(RESTREAM_DIR / f"tenant-{t.id}.conf", "\n".join(lines) + "\n")


# ----------------------------------------------------------------- ingest ---

def ingest_stats(t):
    try:
        r = requests.get(f"{STATS_URL}/stats/{t.play_key}", timeout=2)
        info = r.json() if r.status_code == 200 else {}
    except (requests.RequestException, ValueError):
        info = {}
    pub = info.get("publisher") if info.get("status") == "ok" else None
    if not isinstance(pub, dict):
        return {"online": False, "bitrate_kbps": 0}
    return {
        "online": True,
        "bitrate_kbps": int(pub.get("bitrate") or 0),
        "rtt_ms": pub.get("rtt"),
        "dropped_pkts": pub.get("dropped_pkts"),
        "peers": len(pub.get("peers") or []),   # >1 = bonded SRTLA links
    }


def connection_info(t):
    host = PUBLIC_HOST or "<server-ip-or-domain>"
    k = t.publish_key
    return {
        "srtla": f"srtla://{host}:{SRTLA_PORT}?streamid={k}",
        "srt": f"srt://{host}:{SRT_PORT}?streamid={k}",
        "rtmp": f"rtmp://{host}:{RTMP_PORT}/live/{k}",
        "rtmp_server": f"rtmp://{host}:{RTMP_PORT}/live",
        "key": k,
    }


# -------------------------------------------------------------------- OBS ---

class OBSUnavailable(Exception):
    pass


_obs_lock = threading.Lock()
_obs = {}


def _client(t):
    with _obs_lock:
        cl = _obs.get(t.id)
        if cl is None:
            try:
                cl = Client(t.obs_host, OBS_PORT, OBS_PASSWORD, timeout=5)
            except Exception as e:
                raise OBSUnavailable(f"OBS is not reachable ({e})")
            _obs[t.id] = cl
        return cl


def drop_client(tid):
    with _obs_lock:
        cl = _obs.pop(tid, None)
    if cl:
        cl.close()


def obs(t, fn):
    """fn(client) with one reconnect on a broken connection.

    OBSError (OBS answered "no") is passed through untouched; only transport
    failures trigger the reconnect.
    """
    from obsws import OBSError
    for attempt in (1, 2):
        cl = _client(t)
        try:
            return fn(cl)
        except OBSError:
            raise
        except Exception as e:
            drop_client(t.id)
            if attempt == 2:
                raise OBSUnavailable(f"OBS: {e}")


def point_obs_at_restream(t):
    """OBS streams once, into its own restream app; nginx fans out."""
    obs(t, lambda cl: cl.call(
        "SetStreamServiceSettings", streamServiceType="rtmp_custom",
        streamServiceSettings={"server": f"rtmp://ingest:1935/{t.restream_app}",
                               "key": t.restream_key, "use_auth": False}))


def watchdog_state(t):
    try:
        return requests.get(t.watchdog_url, timeout=1.5).json()
    except (requests.RequestException, ValueError):
        return None
