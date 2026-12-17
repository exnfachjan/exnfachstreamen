"""Browser overlays (alerts, chat boxes, goals from StreamElements,
Streamlabs and the like), one set per streamer.

Every overlay is a browser source in one OBS scene, "Alerts". That scene is
nested on top of every other scene (the watchdog keeps it there, see
watchdog.ensure_alerts), so each overlay runs exactly once - an alert
never fires twice - and shows whatever scene is on air.

Each source is rendered at canvas size and its scene item is stretched to
the full canvas, so a 1920x1080 overlay lines up with a 1920x1080 stream
without any manual sizing in OBS.
"""

import re

import stack
from obsws import OBSError

PREFIX = "Alert · "          # OBS input names; scenes and inputs share a namespace
URL_RE = re.compile(r"^https?://[^\s\x00-\x1f\x7f]{1,2040}$")
MAX_OVERLAYS = 20


def input_name(o):
    return PREFIX + o["name"]


def canvas(cl):
    v = cl.call("GetVideoSettings")
    return v["baseWidth"], v["baseHeight"]


def _settings(o, w, h):
    return {
        "url": o["url"], "width": w, "height": h,
        # Alert sounds go into the stream mix, not just the browser.
        "reroute_audio": True,
        # Never unload: an alert that arrives while the source is hidden or
        # its scene is not on air would otherwise be lost.
        "shutdown": False, "restart_when_active": False,
    }


def _stretch(cl, scene, source, w, h):
    item = cl.call("GetSceneItemId", sceneName=scene, sourceName=source)["sceneItemId"]
    cl.call("SetSceneItemTransform", sceneName=scene, sceneItemId=item,
            sceneItemTransform={
                "boundsType": "OBS_BOUNDS_STRETCH", "boundsAlignment": 0,
                "boundsWidth": w, "boundsHeight": h,
                "positionX": 0, "positionY": 0, "rotation": 0,
                "cropLeft": 0, "cropRight": 0, "cropTop": 0, "cropBottom": 0,
            })
    return item


def apply(cl, overlays):
    """Make OBS match the overlay list: create, update, enable, remove.

    A source whose URL and size already match is left alone, because
    writing its settings reloads the page and drops queued alerts.
    """
    scenes = {s["sceneName"] for s in cl.call("GetSceneList")["scenes"]}
    if stack.SCENE_ALERTS not in scenes:
        if not overlays:
            return
        cl.call("CreateScene", sceneName=stack.SCENE_ALERTS)
    w, h = canvas(cl)
    inputs = {i["inputName"] for i in cl.call("GetInputList")["inputs"]}
    wanted = {input_name(o) for o in overlays}

    for o in overlays:
        name = input_name(o)
        settings = _settings(o, w, h)
        if name not in inputs:
            cl.call("CreateInput", sceneName=stack.SCENE_ALERTS, inputName=name,
                    inputKind="browser_source", inputSettings=settings,
                    sceneItemEnabled=o["enabled"])
        else:
            cur = cl.call("GetInputSettings", inputName=name)["inputSettings"]
            if any(cur.get(k) != settings[k] for k in ("url", "width", "height")):
                cl.call("SetInputSettings", inputName=name, inputSettings=settings, overlay=True)
            try:
                cl.call("GetSceneItemId", sceneName=stack.SCENE_ALERTS, sourceName=name)
            except OBSError:
                cl.call("CreateSceneItem", sceneName=stack.SCENE_ALERTS, sourceName=name,
                        sceneItemEnabled=o["enabled"])
        item = _stretch(cl, stack.SCENE_ALERTS, name, w, h)
        cl.call("SetSceneItemEnabled", sceneName=stack.SCENE_ALERTS, sceneItemId=item,
                sceneItemEnabled=o["enabled"])

    for name in inputs:
        if name.startswith(PREFIX) and name not in wanted:
            cl.call("RemoveInput", inputName=name)


def refresh(cl, o):
    cl.call("PressInputPropertiesButton", inputName=input_name(o), propertyName="refreshnocache")
