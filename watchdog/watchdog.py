# Copyright (c) 2026 exnfachjan
# Licensed under the Apache License 2.0 with the Commons Clause - see LICENSE
# in the repository root. Selling this software is not permitted.
"""BRB failover for one streamer's OBS.

One watchdog runs per OBS instance (in multi-streamer mode: one per
streamer). Each tick it asks sls whether the phone is really sending - a
publisher exists AND its bitrate is above zero - and moves OBS between the
streamer's live scenes and BRB:

    live scene --ingest dead for DOWN_THRESHOLD_SEC--> BRB
    BRB --ingest healthy for UP_THRESHOLD_SEC--> restart Ingest --> live scene

Rules that matter on a real stream:

* Several scenes can count as "live" (wide, PiP, chat overlay...). The one
  you were on before the drop is the one you come back to.
* A scene that is neither live nor BRB (starting soon, intermission) belongs
  to the operator: the watchdog leaves it alone.
* If the connection bounces (the last live stretch was shorter than
  MIN_LIVE_DWELL_SEC), coming back needs three times the usual healthy time,
  so viewers get a steady BRB instead of flicker.
* The dashboard can pause switching (to build scenes while the phone is
  off). Only an explicit `false` pauses it - a missing or broken config file
  keeps the failsafe running.

The live-scene list and the pause switch are read from the dashboard's
config file on every tick, not over HTTP: a restarting dashboard must never
take the failsafe with it.

On connect it also creates whatever the stack expects in OBS (scenes LIVE and
BRB, the SRT Ingest source, BRB media/image sources), so a fresh OBS volume
configures itself. State is served as JSON on :8081.
"""

import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

from obsws import Client, OBSError

log = logging.getLogger("watchdog")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# Also into a file the dashboard's live log tails (data/logs on the host).
if os.environ.get("WATCHDOG_LOG"):
    from logging.handlers import RotatingFileHandler
    try:
        _fh = RotatingFileHandler(os.environ["WATCHDOG_LOG"], maxBytes=1_000_000, backupCount=1)
        _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logging.getLogger().addHandler(_fh)
    except OSError as e:
        log.warning("no log file %s (%s)", os.environ["WATCHDOG_LOG"], e)


def env_float(name, default):
    return float(os.environ.get(name, default))


OBS_HOST = os.environ.get("OBS_HOST", "obs")
OBS_PORT = int(os.environ.get("OBS_PORT", "4455"))
OBS_PASSWORD = os.environ["OBS_WS_PASSWORD"]
STATS_URL = os.environ.get("INGEST_STATS_URL", "http://ingest:8080")
PLAY_KEY = os.environ["PLAY_KEY"]
CONFIG_FILE = Path(os.environ.get("CONFIG_FILE", "/data/config.json"))

# OBS reads the phone's stream back from sls over the compose network. That
# hop has no loss and no jitter, so 200 ms (sls's latency_min) is plenty; the
# phone->server hop negotiates its own, larger latency.
READ_LATENCY_MS = int(os.environ.get("INGEST_READ_LATENCY_MS", "200"))
SRT_URL = os.environ.get(
    "SRT_READ_URL",
    f"srt://ingest:4000?streamid={PLAY_KEY}&latency={READ_LATENCY_MS * 1000}",
)

TICK = env_float("TICK_SEC", 0.5)
DOWN_AFTER = env_float("DOWN_THRESHOLD_SEC", 1.5)
UP_AFTER = env_float("UP_THRESHOLD_SEC", 3.0)
MIN_DWELL = env_float("MIN_LIVE_DWELL_SEC", 5.0)

# Names shared with the dashboard (dashboard/stack.py) - change both or neither.
LIVE = "LIVE"
BRB = "BRB"
INGEST = "Ingest"
BRB_MEDIA = "BRB Media"
BRB_IMAGE = "BRB Image"
OBS_DEFAULT_SCENE, STARTSCREEN = "Scene", "Startscreen"
# A fixed test scene: a moving test card with clock, A/V-sync beep and
# gratings, to check the whole chain to Twitch without a phone. Scenes and
# inputs share one namespace in OBS, hence the different source name.
TESTBILD, TESTBILD_SOURCE = "Testbild", "Testbild Browser"
TESTBILD_URL = os.environ.get("TESTBILD_URL", "http://dashboard:8000/testbild")
# Browser overlays live in one scene that the dashboard fills (dashboard/
# overlays.py); the watchdog nests it into every other scene, new ones too.
ALERTS = "Alerts"
# The camera feed is decoded on the iGPU (VAAPI) when one is passed in; on
# the CPU a 1080p60 H.264 stream costs a core or more. docker-compose.igpu.yml
# and the provisioner set HW_DECODE=1 next to the /dev/dri passthrough.
HW_DECODE = os.environ.get("HW_DECODE", "0") in ("1", "true", "yes")
# How often the watchdog checks that the test scene still exists. It cannot
# be protected from deletion in OBS, so it is put back instead.
ENSURE_EVERY = env_float("ENSURE_EVERY_SEC", 10.0)


# ------------------------------------------------------------------ state ---

class Status:
    """What the dashboard sees at :8081. Updated from the main loop only."""

    def __init__(self):
        self._lock = threading.Lock()
        self._d = {
            "scene": "unknown", "live_scenes": [LIVE], "last_live_scene": None,
            "failover_enabled": True, "ingest_healthy": False,
            "ingest_bitrate_kbps": 0, "obs_connected": False,
            "last_transition": None, "transitions": 0,
        }

    def set(self, **kw):
        with self._lock:
            self._d.update(kw)

    def transition(self, scene):
        with self._lock:
            self._d["scene"] = scene
            self._d["transitions"] += 1
            self._d["last_transition"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    def json(self):
        with self._lock:
            return json.dumps(self._d).encode()


status = Status()


def serve_status():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = status.json()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    ThreadingHTTPServer(("0.0.0.0", 8081), Handler).serve_forever()


# ----------------------------------------------------------------- inputs ---

def ingest_bitrate():
    """Current publisher bitrate in kbps, 0 when there is no live publisher."""
    try:
        r = requests.get(f"{STATS_URL}/stats/{PLAY_KEY}", timeout=2)
        info = r.json() if r.status_code == 200 else {}
    except (requests.RequestException, ValueError):
        return 0
    pub = info.get("publisher") if info.get("status") == "ok" else None
    return int(pub.get("bitrate") or 0) if isinstance(pub, dict) else 0


def read_config():
    """(live scenes, failover enabled), always landing on the safe side."""
    scenes, enabled = [], True
    try:
        cfg = json.loads(CONFIG_FILE.read_text())
        if isinstance(cfg.get("live_scenes"), list):
            scenes = [s for s in cfg["live_scenes"] if isinstance(s, str) and s]
        enabled = cfg.get("failover_enabled") is not False
    except (OSError, ValueError):
        pass
    # BRB as "live" would never end; the test card is never on air by itself.
    scenes = [s for s in scenes if s not in (BRB, TESTBILD, ALERTS)]
    if LIVE not in scenes:
        scenes.insert(0, LIVE)
    return scenes, enabled


# -------------------------------------------------------------- OBS setup ---

def connect():
    while True:
        try:
            cl = Client(OBS_HOST, OBS_PORT, OBS_PASSWORD)
            status.set(obs_connected=True)
            log.info("connected to OBS at %s:%s", OBS_HOST, OBS_PORT)
            return cl
        except Exception as e:
            status.set(obs_connected=False)
            log.warning("OBS not reachable (%s), retrying", e)
            time.sleep(3)


def fit(cl, scene, source):
    """Scale a source to fill the canvas, whatever resolution OBS runs at."""
    v = cl.call("GetVideoSettings")
    item = cl.call("GetSceneItemId", sceneName=scene, sourceName=source)["sceneItemId"]
    cl.call("SetSceneItemTransform", sceneName=scene, sceneItemId=item,
            sceneItemTransform={
                "boundsType": "OBS_BOUNDS_SCALE_INNER", "boundsAlignment": 0,
                "boundsWidth": v["baseWidth"], "boundsHeight": v["baseHeight"],
                "positionX": 0, "positionY": 0,
            })


def has_item(cl, scene, source):
    try:
        cl.call("GetSceneItemId", sceneName=scene, sourceName=source)
        return True
    except OBSError:
        return False


def wire_ingest(cl, scene):
    """Reference the one shared Ingest input into a live scene.

    Referenced, never duplicated: sls serves one player per stream id, so a
    second SRT source would simply fail to connect.
    """
    if has_item(cl, scene, INGEST):
        return
    cl.call("CreateSceneItem", sceneName=scene, sourceName=INGEST, sceneItemEnabled=True)
    try:
        fit(cl, scene, INGEST)
    except Exception as e:   # cosmetic; the operator may want a PiP anyway
        log.warning("could not fit %s in %s (%s)", INGEST, scene, e)
    log.info("wired %s into %s", INGEST, scene)


def ensure_testbild(cl):
    """Create the test scene and its browser source if either is missing.

    Called on connect and then every ENSURE_EVERY seconds, so deleting the
    scene or the source in OBS only lasts until the next check. Settings are
    only written on creation: a size or URL tweaked in OBS stays.
    """
    scenes = {s["sceneName"] for s in cl.call("GetSceneList")["scenes"]}
    if TESTBILD not in scenes:
        cl.call("CreateScene", sceneName=TESTBILD)
        log.info("created scene %s", TESTBILD)
    inputs = {i["inputName"] for i in cl.call("GetInputList")["inputs"]}
    if TESTBILD_SOURCE not in inputs:
        v = cl.call("GetVideoSettings")
        fps = round(v["fpsNumerator"] / max(1, v["fpsDenominator"]))
        cl.call("CreateInput", sceneName=TESTBILD, inputName=TESTBILD_SOURCE,
                inputKind="browser_source", sceneItemEnabled=True, inputSettings={
                    "url": TESTBILD_URL, "width": v["baseWidth"], "height": v["baseHeight"],
                    "fps_custom": True, "fps": fps,
                    # Sound into the OBS mix, so the sync beep reaches the stream.
                    "reroute_audio": True,
                    # Nothing rendered while the scene is not shown.
                    "shutdown": True, "restart_when_active": True,
                })
        fit(cl, TESTBILD, TESTBILD_SOURCE)
        log.info("created %s -> %s", TESTBILD_SOURCE, TESTBILD_URL)
    elif not has_item(cl, TESTBILD, TESTBILD_SOURCE):
        cl.call("CreateSceneItem", sceneName=TESTBILD, sourceName=TESTBILD_SOURCE,
                sceneItemEnabled=True)
        fit(cl, TESTBILD, TESTBILD_SOURCE)
        log.info("put %s back into %s", TESTBILD_SOURCE, TESTBILD)


def ensure_alerts(cl):
    """Nest the Alerts scene on top of every scene that lacks it.

    Only once the dashboard has created Alerts (first overlay added). Not
    into the test card, which should show the bare chain. A scene the
    operator creates in OBS gets it on the next check; removing it from one
    scene by hand does not stick - overlays are switched off in the panel.
    """
    scenes = [s["sceneName"] for s in cl.call("GetSceneList")["scenes"]]
    if ALERTS not in scenes:
        return
    for name in scenes:
        if name in (ALERTS, TESTBILD) or has_item(cl, name, ALERTS):
            continue
        # A new scene item lands on top: the overlays cover the scene.
        cl.call("CreateSceneItem", sceneName=name, sourceName=ALERTS, sceneItemEnabled=True)
        log.info("nested %s into %s", ALERTS, name)


def bootstrap(cl, live_scenes):
    scenes = {s["sceneName"] for s in cl.call("GetSceneList")["scenes"]}

    # OBS seeds a new collection with "Scene", which would show up in the
    # dashboard as a meaningless button. Renamed once, unless it is in use.
    if OBS_DEFAULT_SCENE in scenes and STARTSCREEN not in scenes \
            and OBS_DEFAULT_SCENE not in live_scenes:
        cl.call("SetSceneName", sceneName=OBS_DEFAULT_SCENE, newSceneName=STARTSCREEN)
        scenes = (scenes - {OBS_DEFAULT_SCENE}) | {STARTSCREEN}

    for name in (*live_scenes, BRB):
        if name not in scenes:
            cl.call("CreateScene", sceneName=name)
            log.info("created scene %s", name)

    inputs = {i["inputName"] for i in cl.call("GetInputList")["inputs"]}
    if INGEST not in inputs:
        cl.call("CreateInput", sceneName=LIVE, inputName=INGEST, inputKind="ffmpeg_source",
                sceneItemEnabled=True, inputSettings={
                    "input": SRT_URL, "is_local_file": False, "buffering_mb": 2,
                    "reconnect_delay_sec": 1, "restart_on_activate": False,
                    "clear_on_media_end": False, "hw_decode": HW_DECODE,
                })
        fit(cl, LIVE, INGEST)
        log.info("created %s -> %s", INGEST, SRT_URL)
    else:
        # An old OBS volume keeps the settings it was created with. Compared
        # first, because setting them restarts the source.
        have = cl.call("GetInputSettings", inputName=INGEST)["inputSettings"]
        want = {"input": SRT_URL, "hw_decode": HW_DECODE}
        if any(have.get(k) != v for k, v in want.items()):
            cl.call("SetInputSettings", inputName=INGEST, inputSettings=want, overlay=True)
            log.info("updated %s -> %s, hw_decode %s", INGEST, SRT_URL, HW_DECODE)

    if BRB_MEDIA not in inputs:
        cl.call("CreateInput", sceneName=BRB, inputName=BRB_MEDIA, inputKind="ffmpeg_source",
                sceneItemEnabled=True,
                inputSettings={"is_local_file": True, "local_file": "", "looping": True})
        fit(cl, BRB, BRB_MEDIA)
    if BRB_IMAGE not in inputs:
        cl.call("CreateInput", sceneName=BRB, inputName=BRB_IMAGE, inputKind="image_source",
                sceneItemEnabled=False, inputSettings={"file": ""})
        fit(cl, BRB, BRB_IMAGE)

    for name in live_scenes:
        wire_ingest(cl, name)

    try:
        ensure_testbild(cl)
    except OBSError as e:   # browser_source needs CEF (amd64 builds only)
        log.warning("could not create %s (%s)", TESTBILD, e)
    try:
        ensure_alerts(cl)
    except OBSError as e:
        log.warning("could not nest %s (%s)", ALERTS, e)

    current = cl.call("GetCurrentProgramScene")["currentProgramSceneName"]
    if current not in (*live_scenes, BRB):
        # Only right after a fresh start: a manual scene chosen later is respected.
        cl.call("SetCurrentProgramScene", sceneName=LIVE)
        current = LIVE
    status.set(scene=current, live_scenes=live_scenes)
    return current


# --------------------------------------------------------------- failover ---

class Failover:
    def __init__(self, cl):
        self.cl = cl
        self.live_scenes, self.enabled = read_config()
        status.set(failover_enabled=self.enabled)
        scene = bootstrap(cl, self.live_scenes)
        # Seeded from what OBS shows, so a restart mid-stream keeps the layout.
        self.return_to = scene if scene in self.live_scenes else LIVE
        self.down_since = self.up_since = None
        self.live_since = time.monotonic()
        self.need_up = UP_AFTER
        self.ensured_at = time.monotonic()
        self.perf_prev = None

    def perf(self):
        """OBS's own frame counters into the log, every ENSURE_EVERY seconds
        while streaming: the live log then says whether frames are lost in
        drawing (render lag) or in the encoder (encoding lag), and at what
        frame rate OBS really runs."""
        st = self.cl.call("GetStats")
        if not self.cl.call("GetStreamStatus").get("outputActive"):
            self.perf_prev = None
            return
        v = self.cl.call("GetVideoSettings")
        target = v["fpsNumerator"] / max(1, v["fpsDenominator"])
        cur = (st["renderSkippedFrames"], st["renderTotalFrames"],
               st["outputSkippedFrames"], st["outputTotalFrames"])
        prev, self.perf_prev = self.perf_prev, cur
        if prev is None:
            return
        rs, rt, es, et = (c - p for c, p in zip(cur, prev))
        fps = st["activeFps"]
        bad = fps < target * 0.95 or rs > 0 or es > 0
        (log.warning if bad else log.info)(
            "obs perf: %.1f of %.0f fps, frame drawn in %.1f ms, "
            "render lag %d of %d frames, encoding lag %d of %d frames, obs cpu %.0f%%",
            fps, target, st["averageFrameRenderTime"], rs, rt, es, et, st["cpuUsage"])

    def reset_timers(self):
        self.down_since = self.up_since = None

    def reload_config(self):
        scenes, enabled = read_config()
        if scenes != self.live_scenes:
            log.info("live scenes: %s -> %s", self.live_scenes, scenes)
            for name in set(scenes) - set(self.live_scenes):
                try:
                    wire_ingest(self.cl, name)
                except Exception as e:
                    log.warning("could not prepare %s (%s)", name, e)
            self.live_scenes = scenes
            if self.return_to not in scenes:
                self.return_to = LIVE
            status.set(live_scenes=scenes)
        if enabled != self.enabled:
            log.warning("failover %s", "resumed" if enabled else "PAUSED from the dashboard")
            self.enabled = enabled
            status.set(failover_enabled=enabled)

    def switch(self, scene):
        self.cl.call("SetCurrentProgramScene", sceneName=scene)
        status.transition(scene)

    def tick(self, healthy, now):
        self.reload_config()
        if now - self.ensured_at >= ENSURE_EVERY:
            self.ensured_at = now
            try:
                ensure_testbild(self.cl)
            except OBSError as e:
                log.warning("could not restore %s (%s)", TESTBILD, e)
            try:
                ensure_alerts(self.cl)
            except OBSError as e:
                log.warning("could not nest %s (%s)", ALERTS, e)
            try:
                self.perf()
            except (OBSError, KeyError) as e:
                log.debug("no stats (%s)", e)
        scene = self.cl.call("GetCurrentProgramScene")["currentProgramSceneName"]
        status.set(scene=scene, last_live_scene=self.return_to)

        # Paused, or the operator is on a manual scene: hands off. Timers are
        # dropped so nothing fires the instant control comes back.
        if not self.enabled or (scene not in self.live_scenes and scene != BRB):
            self.reset_timers()
            return

        if scene in self.live_scenes:
            self.return_to = scene
            self.up_since = None
            if healthy:
                self.down_since = None
                return
            self.down_since = self.down_since or now
            if now - self.down_since >= DOWN_AFTER:
                bouncing = now - self.live_since < MIN_DWELL
                self.need_up = UP_AFTER * (3 if bouncing else 1)
                log.warning("ingest down %.1fs -> BRB%s", now - self.down_since,
                            " (connection bouncing)" if bouncing else "")
                self.switch(BRB)
                self.down_since = None
            return

        # On BRB.
        self.down_since = None
        if not healthy:
            self.up_since = None
            return
        self.up_since = self.up_since or now
        if now - self.up_since >= self.need_up:
            target = self.return_to if self.return_to in self.live_scenes else LIVE
            log.info("ingest healthy %.1fs -> restart %s, back to %s",
                     now - self.up_since, INGEST, target)
            # Reopen the SRT session so OBS latches onto the new publisher.
            self.cl.call("TriggerMediaInputAction", inputName=INGEST,
                         mediaAction="OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART")
            time.sleep(1.0)
            self.switch(target)
            self.live_since = time.monotonic()
            self.up_since = None


def main():
    threading.Thread(target=serve_status, daemon=True).start()
    fo = Failover(connect())
    while True:
        time.sleep(TICK)
        kbps = ingest_bitrate()
        status.set(ingest_healthy=kbps > 0, ingest_bitrate_kbps=kbps)
        try:
            fo.tick(kbps > 0, time.monotonic())
        except Exception as e:
            log.error("OBS call failed (%s) - reconnecting", e)
            status.set(obs_connected=False)
            try:
                fo.cl.close()
            except Exception:
                pass
            fo = Failover(connect())


if __name__ == "__main__":
    main()
