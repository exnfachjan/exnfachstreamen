# Copyright (c) 2026 exnfachjan
# Licensed under the Apache License 2.0 with the Commons Clause - see LICENSE
# in the repository root. Selling this software is not permitted.
"""BRB clip player: a streamer's own Twitch clips, played on the BRB screen.

Per tenant: up to MAX_CLIPS clips in <media>/brb/clips, listed in index.json,
played by a browser source in that tenant's OBS (static/brb-player.html).

yt-dlp lists clips through Twitch's public site API, so no Twitch app or
token is needed. Twitch serves clips as HEVC only, and the Chromium inside
OBS has no software HEVC decoder, so every clip is converted to H.264 once.
"""

import json
import random
import subprocess
import threading
import time
from pathlib import Path

import stack

MAX_CLIPS = 20
ROTATE = 5            # "random": clips swapped for new ones per refresh
REFRESH_SEC = 1800
RANGE_DAYS = {"24hr": 1, "7d": 7, "30d": 30, "6m": 183, "1y": 365}
# Settings that decide which clips are on disk; changing one re-downloads.
SELECTION_KEYS = ("clips_channel", "clips_range", "clips_pick", "clips_max_len",
                  "clips_len_mode", "clips_exclude", "clips_creators")

_state = {}   # tid -> {"lock", "pending", "status", "events"}
_state_lock = threading.Lock()


def _st(tid):
    with _state_lock:
        if tid not in _state:
            _state[tid] = {
                "lock": threading.Lock(), "pending": threading.Event(),
                "status": {"count": 0, "updated": None, "error": None,
                           "busy": False, "progress": None},
                "events": [],
            }
        return _state[tid]


def status(tid):
    return dict(_st(tid)["status"])


def last_event(tid):
    ev = _st(tid)["events"]
    return ev[-1] if ev else None


def log_event(tid, msg):
    ev = _st(tid)["events"]
    ev.append(f"{time.strftime('%H:%M:%S')} {msg}")
    del ev[:-20]
    print(f"[brb-player:{tid}] {msg}", flush=True)


def index(t):
    try:
        return json.loads((t.clips_dir / "index.json").read_text())
    except (OSError, ValueError):
        return []


def _transcode(src, dest):
    tmp = dest.with_suffix(".part.mp4")
    subprocess.run(
        ["nice", "-n", "15", "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
         "-i", str(src), "-vf", "scale=-2:'min(720,ih)'",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
         "-movflags", "+faststart", str(tmp)],
        check=True, timeout=600,
    )
    tmp.replace(dest)


def _matches(p, listing):
    """Filter by date, length and title words, using only listing metadata."""
    cutoff = time.time() - RANGE_DAYS[p["clips_range"]] * 86400 \
        if p["clips_range"] in RANGE_DAYS else 0
    banned = [w.casefold() for w in p["clips_exclude"]]
    out = []
    for r in listing:
        if not r or not r.get("url") or (r.get("timestamp") or 0) < cutoff:
            continue
        if p["clips_max_len"] and p["clips_len_mode"] == "skip" \
                and (r.get("duration") or 0) > p["clips_max_len"]:
            continue
        title = (r.get("title") or "").casefold()
        if any(w in title for w in banned):
            continue
        out.append(r)
    return out


def refresh(t):
    """Bring the tenant's clip folder in line with its settings."""
    st = _st(t.id)
    p = stack.load_config(t)["brb_player"]
    if p["mode"] != "clips" or not p["clips_channel"]:
        return
    if not st["lock"].acquire(blocking=False):
        st["pending"].set()   # re-run with the newest settings afterwards
        return
    st["pending"].clear()
    s = st["status"]
    s.update(busy=True, error=None, progress="listing clips")
    try:
        from yt_dlp import YoutubeDL   # heavy, only when needed
        t.clips_dir.mkdir(parents=True, exist_ok=True)
        rng = p["clips_range"] if p["clips_range"] in ("24hr", "7d", "30d") else "all"
        url = f"https://www.twitch.tv/{p['clips_channel']}/clips?filter=clips&range={rng}"
        quiet = {"quiet": True, "no_warnings": True, "noprogress": True}
        with YoutubeDL({**quiet, "extract_flat": True}) as ydl:
            listing = (ydl.extract_info(url, download=False) or {}).get("entries") or []
        cands = _matches(p, list(listing))

        have = {c.get("id"): c for c in index(t)
                if c.get("id") and (t.clips_dir / c["file"]).exists()}
        if p["clips_pick"] == "top":
            ordered = sorted(cands, key=lambda r: r.get("view_count") or 0, reverse=True)
        else:
            old = [r for r in cands if r.get("id") in have]
            new = [r for r in cands if r.get("id") not in have]
            random.shuffle(old)
            random.shuffle(new)
            keep = max(0, MAX_CLIPS - ROTATE)
            ordered = old[:keep] + new + old[keep:]

        creators = {c.casefold() for c in p["clips_creators"]}
        clips, tried = [], 0
        opts = {**quiet, "format": "720/best[height<=720]/best",
                "outtmpl": str(t.clips_dir / "%(id)s.src.%(ext)s")}
        with YoutubeDL(opts) as ydl:
            for ref in ordered:
                if len(clips) >= MAX_CLIPS or tried >= MAX_CLIPS * 4:
                    break
                s["progress"] = f"clip {len(clips) + 1}/{MAX_CLIPS}"
                known = have.get(ref.get("id"))
                if known:
                    if not creators or known.get("clipper", "").casefold() in creators:
                        clips.append(known)
                    continue
                tried += 1
                try:
                    info = ydl.extract_info(ref["url"], download=False)
                    clipper = info.get("uploader") or ""
                    if creators and clipper.casefold() not in creators:
                        continue
                    if not _matches(p, [{**info, "url": ref["url"]}]):
                        continue
                    final = t.clips_dir / f"{info['id']}.mp4"
                    if not final.exists():
                        info = ydl.extract_info(ref["url"], download=True)
                        src = Path(ydl.prepare_filename(info))
                        try:
                            _transcode(src, final)
                        finally:
                            src.unlink(missing_ok=True)
                    clips.append({
                        "id": info["id"], "file": final.name,
                        "title": info.get("title") or "",
                        "duration": info.get("duration") or 0,
                        "timestamp": info.get("timestamp") or 0,
                        "views": info.get("view_count") or 0,
                        "clipper": clipper,
                        "game": (info.get("categories") or [""])[0] or "",
                    })
                except Exception:
                    continue   # one broken clip must not cost the rest

        if not clips:
            # Filters too strict, Twitch hiccup, rate limit: keep what plays.
            s.update(candidates=len(cands),
                     error="no clips match these settings - keeping the previous ones")
            return
        if p["clips_pick"] == "top":
            clips.sort(key=lambda c: c.get("views") or 0, reverse=True)
        keep = {c["file"] for c in clips} | {"index.json"}
        for f in t.clips_dir.iterdir():
            if f.name not in keep:
                f.unlink(missing_ok=True)
        (t.clips_dir / "index.json").write_text(json.dumps(clips))
        s.update(count=len(clips), updated=time.strftime("%H:%M"), candidates=len(cands))
    except Exception as e:
        s["error"] = str(e)[:200]
    finally:
        s.update(busy=False, progress=None)
        st["lock"].release()
    if st["pending"].is_set():
        refresh(t)


def refresh_async(t):
    threading.Thread(target=refresh, args=(t,), daemon=True).start()


def loop():
    """Periodic refresh for every tenant, one after another."""
    for t in stack.tenants():
        _st(t.id)["status"]["count"] = len(index(t))
    while True:
        for t in stack.tenants():
            refresh(t)
        time.sleep(REFRESH_SEC)


def apply_player(cl, t, player):
    """Create or update the browser source in the tenant's BRB scene.

    The page is transparent while it has nothing to play, so the BRB media
    stays visible beneath it; that media is muted while clips are on.
    """
    scenes = {s["sceneName"] for s in cl.call("GetSceneList")["scenes"]}
    if stack.SCENE_BRB not in scenes:
        raise RuntimeError("BRB scene not created yet")
    on = player["mode"] != "off"
    v = cl.call("GetVideoSettings")
    settings = {
        "url": t.player_url, "width": v["baseWidth"], "height": v["baseHeight"],
        "reroute_audio": True, "shutdown": True, "restart_when_active": True,
        "css": "body { background-color: rgba(0,0,0,0); margin: 0; overflow: hidden; }",
    }
    inputs = {i["inputName"] for i in cl.call("GetInputList")["inputs"]}
    if stack.SOURCE_BRB_PLAYER not in inputs:
        # browser_source exists only where OBS was built with CEF (amd64).
        cl.call("CreateInput", sceneName=stack.SCENE_BRB, inputName=stack.SOURCE_BRB_PLAYER,
                inputKind="browser_source", inputSettings=settings, sceneItemEnabled=on)
    else:
        cl.call("SetInputSettings", inputName=stack.SOURCE_BRB_PLAYER,
                inputSettings=settings, overlay=True)
        item = cl.call("GetSceneItemId", sceneName=stack.SCENE_BRB,
                       sourceName=stack.SOURCE_BRB_PLAYER)["sceneItemId"]
        cl.call("SetSceneItemEnabled", sceneName=stack.SCENE_BRB, sceneItemId=item,
                sceneItemEnabled=on)
        if on:
            cl.call("PressInputPropertiesButton", inputName=stack.SOURCE_BRB_PLAYER,
                    propertyName="refreshnocache")
    try:
        cl.call("SetInputMute", inputName=stack.SOURCE_BRB_MEDIA, inputMuted=on)
    except Exception:
        pass   # BRB media not created yet
