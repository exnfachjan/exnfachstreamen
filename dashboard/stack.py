# Copyright (c) 2026 exnfachjan
# Licensed under the Apache License 2.0 with the Commons Clause - see LICENSE
# in the repository root. Selling this software is not permitted.
"""Streamers ("tenants") and everything the stack keeps per streamer.

A tenant is one streamer's complete pipeline: an ingest key pair in sls, an
OBS instance with its own watchdog, a restream application in nginx with its
Twitch targets, a config file and a media folder.

`main` always exists. Its keys come from .env (PUBLISH_KEY, PLAY_KEY,
RESTREAM_KEY) and its OBS/watchdog are the `obs` and `watchdog` services in
docker-compose.yml, reachable as obs-main / watchdog-main through network
aliases - so single mode is simply "only main", and an existing install keeps
its data where it was (data/config, data/media).

Further tenants exist only in multi mode. Their keys are generated here and
stored in data/tenants.json; their containers are created by the provisioner
service (provisioner/provisioner.py) from that same file.
"""

import json
import os
import re
import secrets
import shlex
import threading
import time
from pathlib import Path

import requests

from obsws import Client

MODE = "multi" if os.environ.get("STACK_MODE", "single").strip().lower() == "multi" else "single"

OBS_PORT = int(os.environ.get("OBS_PORT", "4455"))
OBS_PASSWORD = os.environ["OBS_WS_PASSWORD"]
STATS_URL = os.environ.get("INGEST_STATS_URL", "http://ingest:8080")
SLS_KEY_FILE = Path(os.environ.get("SLS_API_KEY_FILE", "/sls/api_key"))
PROVISIONER_URL = os.environ.get("PROVISIONER_URL", "http://provisioner:8090")
PROVISION_TOKEN = os.environ.get("PROVISION_TOKEN", "")

PUBLIC_HOST = os.environ.get("PUBLIC_HOST", "")
SRTLA_PORT = os.environ.get("SRTLA_PORT", "5000")
SRT_PORT = os.environ.get("SRT_PORT", "4001")
RTMP_PORT = os.environ.get("RTMP_PORT", "1935")

DATA = Path(os.environ.get("DATA_DIR", "/srv/data"))
RESTREAM_DIR = Path(os.environ.get("RESTREAM_DIR", "/restream.d"))
TENANTS_FILE = DATA / "tenants.json"

MAIN = "main"
TENANT_ID_RE = re.compile(r"^[a-z][a-z0-9]{1,15}$")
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

ROLES = ("viewer", "operator", "owner")
RANK = {"viewer": 1, "operator": 2, "owner": 3, "admin": 4}


def atomic_write(path, text, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    if mode is not None:
        os.chmod(tmp, mode)
    tmp.replace(path)


# ---------------------------------------------------------------- tenants ---

class Tenant:
    def __init__(self, tid, rec):
        self.id = tid
        self.name = rec.get("name") or tid
        self.members = {u: r for u, r in (rec.get("members") or {}).items() if r in ROLES}
        if tid == MAIN:
            self.publish_key = os.environ["PUBLISH_KEY"]
            self.play_key = os.environ["PLAY_KEY"]
            self.restream_key = os.environ["RESTREAM_KEY"]
        else:
            self.publish_key = rec["publish_key"]
            self.play_key = rec["play_key"]
            self.restream_key = rec["restream_key"]

    # Paths as the dashboard sees them. main keeps the pre-multi layout.
    @property
    def root(self):
        return DATA if self.id == MAIN else DATA / "tenants" / self.id

    @property
    def config_file(self):
        return self.root / "config" / "config.json"

    @property
    def media_dir(self):
        return self.root / "media" / "brb"

    @property
    def clips_dir(self):
        return self.media_dir / "clips"

    # The same media folder as the tenant's OBS sees it.
    def obs_path(self, path):
        return "/media/brb/" + str(path.relative_to(self.media_dir)).replace(os.sep, "/")

    @property
    def obs_host(self):
        return f"obs-{self.id}"

    @property
    def watchdog_url(self):
        return f"http://watchdog-{self.id}:8081"

    @property
    def restream_app(self):
        return f"restream-{self.id}"

    @property
    def player_url(self):
        return f"http://dashboard:8000/brb/{self.id}/player"

    def public(self):
        return {"id": self.id, "name": self.name}


_tenants_lock = threading.RLock()


def _read_tenants_file():
    try:
        return json.loads(TENANTS_FILE.read_text()).get("tenants") or {}
    except (OSError, ValueError):
        return {}


def _write_tenants_file(recs):
    atomic_write(TENANTS_FILE, json.dumps({"tenants": recs}, indent=2), mode=0o600)


def tenants():
    """All tenants, main first. In single mode that is main alone."""
    recs = _read_tenants_file()
    out = [Tenant(MAIN, recs.get(MAIN) or {"name": "Main"})]
    if MODE == "multi":
        for tid in sorted(recs):
            if tid != MAIN and TENANT_ID_RE.match(tid):
                try:
                    out.append(Tenant(tid, recs[tid]))
                except KeyError:
                    pass   # half-written record; ignored rather than fatal
    return out


def get_tenant(tid):
    for t in tenants():
        if t.id == tid:
            return t
    return None


def create_tenant(tid, name, owner=None):
    with _tenants_lock:
        recs = _read_tenants_file()
        if tid == MAIN or tid in recs:
            raise ValueError(f"{tid} already exists")
        recs[tid] = {
            "name": name,
            "publish_key": secrets.token_hex(16),
            # The play key is only ever used inside the compose network, but
            # it has to be unique per streamer in sls.
            "play_key": f"play-{tid}-{secrets.token_hex(4)}",
            "restream_key": secrets.token_hex(16),
            "members": {owner: "owner"} if owner else {},
            "created": int(time.time()),
        }
        _write_tenants_file(recs)
    return get_tenant(tid)


def delete_tenant(tid):
    with _tenants_lock:
        recs = _read_tenants_file()
        rec = recs.pop(tid, None)
        _write_tenants_file(recs)
    return rec


def rename_tenant(tid, name):
    with _tenants_lock:
        recs = _read_tenants_file()
        recs.setdefault(tid, {})["name"] = name
        _write_tenants_file(recs)


def set_member(tid, user, role):
    """role None removes the user from the tenant."""
    with _tenants_lock:
        recs = _read_tenants_file()
        rec = recs.setdefault(tid, {"name": "Main"} if tid == MAIN else {})
        members = rec.setdefault("members", {})
        if role is None:
            members.pop(user, None)
        else:
            members[user] = role
        _write_tenants_file(recs)


def forget_user(user):
    with _tenants_lock:
        recs = _read_tenants_file()
        for rec in recs.values():
            (rec.get("members") or {}).pop(user, None)
        _write_tenants_file(recs)


def tenant_by_publish_key(key):
    for t in tenants():
        if key and secrets.compare_digest(key, t.publish_key):
            return t
    return None


# ----------------------------------------------------------------- config ---
# Per-tenant config.json. The watchdog reads the same file (live_scenes,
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
    """One nginx-rtmp application per tenant: OBS pushes into it, and one
    ffmpeg relay per Twitch channel pushes out of it (ingest/conf/
    push-to-rtmp.sh). ffmpeg rather than nginx's own `push`, which crashes the
    whole worker when a target resolves to an unreachable IPv6 address.
    ingest/conf/reload-watcher.sh reloads nginx when this folder changes."""
    lines = [
        f"application {t.restream_app} {{",
        "    live on;",
        "    record off;",
        "    notify_method post;",
        f"    on_publish http://dashboard:8000/rtmp/auth/restream/{t.id};",
    ]
    for c in channels:
        if not STREAM_KEY_RE.match(c["key"]) or not re.match(r"^[0-9a-f]{8}$", c["id"]):
            continue   # validated on input already; never let a bad one through
        lines.append(
            "    exec_push /usr/local/bin/push-to-rtmp.sh $name "
            f"{shlex.quote(TWITCH_HOST)} {shlex.quote(TWITCH_APP)} {c['key']} $app "
            f">>/var/log/exnfach/restream-{t.id}-{c['id']}.log 2>&1;")
    lines.append("}")
    atomic_write(RESTREAM_DIR / f"tenant-{t.id}.conf", "\n".join(lines) + "\n")


def remove_restream(tid):
    (RESTREAM_DIR / f"tenant-{tid}.conf").unlink(missing_ok=True)


# -------------------------------------------------------------------- sls ---

def sls_register(t):
    """Register the tenant's publish/play pair in sls. main is registered by
    the ingest container itself from .env. Repeating it is harmless."""
    if t.id == MAIN:
        return True
    try:
        key = SLS_KEY_FILE.read_text().strip()
        r = requests.post(f"{STATS_URL}/api/stream-ids", timeout=5,
                          headers={"Authorization": f"Bearer {key}"},
                          json={"publisher": t.publish_key, "player": t.play_key,
                                "description": t.id})
        return r.status_code < 500
    except (OSError, requests.RequestException):
        return False


def sls_unregister(play_key):
    """Best effort. Even if sls keeps the pair, RTMP is gated by the
    dashboard, and the deleted tenant has no OBS left to read it."""
    try:
        key = SLS_KEY_FILE.read_text().strip()
        requests.delete(f"{STATS_URL}/api/stream-ids/{play_key}", timeout=5,
                        headers={"Authorization": f"Bearer {key}"})
    except (OSError, requests.RequestException):
        pass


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
                raise OBSUnavailable(f"OBS of {t.name} is not reachable ({e})")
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
                raise OBSUnavailable(f"OBS of {t.name}: {e}")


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


# ------------------------------------------------------------ provisioner ---

def provision():
    """Ask the provisioner to bring containers in line with tenants.json.
    Returns immediately; the provisioner works in the background."""
    if MODE != "multi":
        return False
    try:
        r = requests.post(f"{PROVISIONER_URL}/apply", timeout=5,
                          headers={"X-Provision-Token": PROVISION_TOKEN})
        return r.status_code == 202
    except requests.RequestException:
        return False


def provisioner_status():
    try:
        return requests.get(f"{PROVISIONER_URL}/status", timeout=3,
                            headers={"X-Provision-Token": PROVISION_TOKEN}).json()
    except (requests.RequestException, ValueError):
        return None
