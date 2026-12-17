# Copyright (c) 2026 exnfachjan
# Licensed under the Apache License 2.0 with the Commons Clause - see LICENSE
# in the repository root. Selling this software is not permitted.
"""Creates and removes per-streamer containers in multi mode.

The only service with the Docker socket, so it does as little as possible:
on POST /apply it reads data/tenants.json, writes docker-compose.tenants.yml
(one obs-<id> and one watchdog-<id> per streamer) and runs docker compose on
exactly those services. It takes no instructions beyond "sync now": what
exists is decided by the file the dashboard writes, and every id is checked
against the same pattern the dashboard uses before it goes anywhere near a
command line.

Not reachable from outside: no published port, not routed by Caddy, and
every request needs PROVISION_TOKEN.

The repository is mounted at its real host path (STACK_DIR) so that the
relative bind mounts in the generated file mean the same thing to the Docker
daemon as they do in here.
"""

import json
import os
import re
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STACK = Path(os.environ["STACK_DIR"])
TOKEN = os.environ.get("PROVISION_TOKEN", "")
OUT = STACK / "docker-compose.tenants.yml"
TENANT_ID_RE = re.compile(r"^[a-z][a-z0-9]{1,15}$")
PLAY_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
OBS_IMAGE = os.environ.get("OBS_IMAGE", "exnfachstreamen-obs:local")
WATCHDOG_IMAGE = os.environ.get("WATCHDOG_IMAGE", "exnfachstreamen-watchdog:local")

_lock = threading.Lock()
_pending = threading.Event()
state = {"running": False, "last_run": None, "ok": None, "output": "", "tenants": []}


def env_file():
    out = {}
    try:
        for line in (STACK / ".env").read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def wanted():
    try:
        recs = json.loads((STACK / "data" / "tenants.json").read_text()).get("tenants") or {}
    except (OSError, ValueError):
        recs = {}
    return {tid: r for tid, r in recs.items()
            if tid != "main" and TENANT_ID_RE.match(tid)
            and PLAY_KEY_RE.match(str(r.get("play_key", "")))}


def render(tenants):
    igpu = "docker-compose.igpu.yml" in env_file().get("COMPOSE_FILE", "")
    services, volumes = {}, {}
    for tid, rec in sorted(tenants.items()):
        obs = {
            "image": OBS_IMAGE,
            "restart": "unless-stopped",
            "shm_size": "1g",
            "environment": {
                "OBS_WS_PASSWORD": "${OBS_WS_PASSWORD}",
                "ENABLE_SUNSHINE": "0",
                "OBS_PREVIEW": "${OBS_PREVIEW:-0}",
                "OBS_ENCODER": "${OBS_ENCODER:-auto}",
                "OBS_X264_PRESET": "${OBS_X264_PRESET:-veryfast}",
            },
            "volumes": [f"obs_config_{tid}:/config", f"./data/tenants/{tid}/media:/media",
                        f"./data/logs/obs-{tid}:/config/.config/obs-studio/logs"],
            "depends_on": ["ingest"],
        }
        if igpu:
            obs["devices"] = ["/dev/dri:/dev/dri"]
            obs["environment"]["VA_DRIVER"] = "${VA_DRIVER:-auto}"
            obs["environment"]["OBS_RENDER"] = "${OBS_RENDER:-auto}"
        services[f"obs-{tid}"] = obs
        services[f"watchdog-{tid}"] = wd = {
            "image": WATCHDOG_IMAGE,
            "restart": "unless-stopped",
            "environment": {
                "OBS_HOST": f"obs-{tid}",
                "OBS_WS_PASSWORD": "${OBS_WS_PASSWORD}",
                "INGEST_STATS_URL": "http://ingest:8080",
                "PLAY_KEY": rec["play_key"],
                "WATCHDOG_LOG": f"/logs/watchdog-{tid}.log",
            },
            "volumes": [f"./data/tenants/{tid}/config:/data:ro", "./data/logs:/logs"],
            "depends_on": [f"obs-{tid}"],
        }
        if igpu:
            wd["environment"]["HW_DECODE"] = "${HW_DECODE:-0}"
        volumes[f"obs_config_{tid}"] = {}
    # JSON is valid YAML; no YAML library needed.
    doc = {"services": services}
    if volumes:
        doc["volumes"] = volumes
    return doc


def current_services():
    try:
        return set((json.loads(OUT.read_text()).get("services") or {}).keys())
    except (OSError, ValueError):
        return set()


def compose(*args):
    r = subprocess.run(["docker", "compose", *args], cwd=STACK, capture_output=True,
                       text=True, timeout=900)
    return r.returncode, (r.stdout + r.stderr)[-4000:]


def apply():
    if not _lock.acquire(blocking=False):
        _pending.set()
        return
    _pending.clear()
    state["running"] = True
    log = []
    ok = True
    try:
        tenants = wanted()
        for tid in tenants:
            for sub in ("config", "media/brb"):
                (STACK / "data" / "tenants" / tid / sub).mkdir(parents=True, exist_ok=True)
        doc = render(tenants)
        new = set(doc["services"])
        gone = sorted(current_services() - new)
        if gone:
            code, out = compose("rm", "--stop", "--force", *gone)
            ok &= code == 0
            log.append(out)
        OUT.write_text(json.dumps(doc, indent=2) + "\n")
        if new:
            code, out = compose("up", "-d", "--no-deps", *sorted(new))
            ok &= code == 0
            log.append(out)
        state["tenants"] = sorted(tenants)
    except Exception as e:
        ok = False
        log.append(str(e))
    finally:
        state.update(running=False, ok=ok, output="\n".join(log)[-4000:],
                     last_run=time.strftime("%Y-%m-%d %H:%M:%S"))
        _lock.release()
    if _pending.is_set():
        apply()


class Handler(BaseHTTPRequestHandler):
    def _authorized(self):
        got = self.headers.get("X-Provision-Token", "")
        return bool(TOKEN) and secrets.compare_digest(got, TOKEN)

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path != "/status" or not self._authorized():
            return self._send(404, {"detail": "not found"})
        self._send(200, state)

    def do_POST(self):
        if self.path != "/apply" or not self._authorized():
            return self._send(404, {"detail": "not found"})
        threading.Thread(target=apply, daemon=True).start()
        self._send(202, {"ok": True})

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("PROVISION_TOKEN is not set - refusing to start")
    # Sync once at start, so containers match the file after a reboot or update.
    threading.Thread(target=apply, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8090), Handler).serve_forever()
