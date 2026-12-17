# Copyright (c) 2026 exnfachjan
# Licensed under the Apache License 2.0 with the Commons Clause - see LICENSE
# in the repository root. Selling this software is not permitted.
"""exnfachstreamen control panel: HTTP API and static pages.

    stack.py     streamers, their keys, paths, OBS connections, restream files
    accounts.py  logins, sessions, roles
    clips.py     the BRB clip player

Every streamer-specific route lives under /api/t/{tenant}/ and checks the
caller's role for that streamer first (see accounts.py for the role ladder).
Caddy sends every request except /login and /api/login through /auth/verify
first, so an anonymous request never reaches these handlers at all; the
checks here are what keeps one streamer's team out of another's stream.
"""

import hashlib
import json
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import accounts
import clips
import livelog
import overlays
import stack
from obsws import OBSError

app = FastAPI(title="exnfachstreamen", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def no_stale_pages(request: Request, call_next):
    """Panel files must never come from a cache after an update: a new
    index.html with an old app.js silently breaks new views. no-cache still
    lets the browser keep its copy, it just asks first (a cheap 304 via
    ETag); Cloudflare does not cache what is marked no-cache at all."""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path == "/login" or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response

MAX_BRB_BYTES = 512 * 1024 * 1024   # a full disk stops sls, nginx and OBS
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".ts", ".flv"}
TWITCH_LOGIN_RE = re.compile(r"^[A-Za-z0-9_]{3,25}$")
CLIPPER_RE = re.compile(r"^[A-Za-z0-9_]{2,25}$")
STATIC = Path(__file__).parent / "static"


@app.exception_handler(stack.OBSUnavailable)
def _obs_down(_, exc):
    return JSONResponse({"detail": str(exc)}, status_code=503)


@app.exception_handler(OBSError)
def _obs_refused(_, exc):
    return JSONResponse({"detail": str(exc)}, status_code=409)


def bad(msg, code=400):
    raise HTTPException(status_code=code, detail=msg)


# ------------------------------------------------------------------ guard ---

def current_user(request):
    user = accounts.session_user(request.cookies.get("session"))
    if not user:
        bad("not signed in", 401)
    return user


def guard(request, tid, needed):
    """(user, tenant) if the caller holds at least `needed` on that tenant.
    An unknown tenant and a forbidden one answer the same 404, so team
    members cannot probe which streamers exist."""
    user = current_user(request)
    t = stack.get_tenant(tid)
    if not t or not accounts.role(user, t):
        bad("no such streamer", 404)
    if not accounts.allowed(user, t, needed):
        bad("your role on this streamer does not allow that", 403)
    return user, t


def admin_only(request):
    user = current_user(request)
    if stack.MODE != "multi":
        bad("only available in multi-user mode", 404)
    if not accounts.is_admin(user):
        bad("server admins only", 403)
    return user


# ------------------------------------------------------------------- boot ---

def prepare(t):
    """Everything a tenant needs outside its own containers. Idempotent."""
    with stack._cfg_lock:
        stack.save_config(t, stack.load_config(t))   # watchdog reads the file
    t.media_dir.mkdir(parents=True, exist_ok=True)
    t.clips_dir.mkdir(parents=True, exist_ok=True)
    stack.write_restream(t, stack.load_config(t)["twitch_channels"])


def wire_obs(tid, attempts=200):
    """Point the tenant's OBS at its restream app and set up the clip
    player source. OBS (and the watchdog's BRB scene) may come up long
    after the dashboard, hence the patient retry."""
    for _ in range(attempts):
        t = stack.get_tenant(tid)
        if t is None:
            return
        try:
            stack.sls_register(t)
            stack.point_obs_at_restream(t)
            cfg = stack.load_config(t)
            stack.obs(t, lambda cl: clips.apply_player(cl, t, cfg["brb_player"]))
            stack.obs(t, lambda cl: overlays.apply(cl, cfg["overlays"]))
            return
        except Exception:
            time.sleep(6)


def wire_obs_async(tid):
    threading.Thread(target=wire_obs, args=(tid,), daemon=True).start()


@app.on_event("startup")
def boot():
    for t in stack.tenants():
        prepare(t)
        wire_obs_async(t.id)
    threading.Thread(target=clips.loop, daemon=True).start()
    livelog.start()


# ------------------------------------------------------------------- auth ---

class Login(BaseModel):
    username: str
    password: str


def _page(name):
    """An HTML page with its CSS/JS addresses stamped with a content hash.

    A changed file gets a new address, so no cache - browser or Cloudflare,
    which keeps .js and .css for hours by default - can pair a new page with
    an old script. The pages themselves are no-cache (no_stale_pages)."""
    html = (STATIC / name).read_text(encoding="utf-8")
    for asset in ("app.css", "app.js"):
        digest = hashlib.sha256((STATIC / asset).read_bytes()).hexdigest()[:10]
        html = html.replace(f"/static/{asset}\"", f"/static/{asset}?v={digest}\"")
    return Response(html, media_type="text/html; charset=utf-8")


@app.get("/login")
def login_page():
    return _page("login.html")


@app.post("/api/login")
def login(body: Login, response: Response):
    if not accounts.verify(body.username, body.password):
        time.sleep(0.5)   # blunt brute-force damper
        bad("wrong user name or password", 401)
    token = accounts.start_session(body.username.strip().lower())
    response.set_cookie("session", token, max_age=accounts.SESSION_TTL,
                        httponly=True, secure=True, samesite="lax")
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    accounts.end_session(request.cookies.get("session"))
    response.delete_cookie("session")
    return {"ok": True}


OBS_PATH_RE = re.compile(r"^/obs/([a-z][a-z0-9]{1,15})/")


@app.get("/auth/verify")
def auth_verify(request: Request):
    """Caddy's forward_auth. For the remote desktop (/obs/<tenant>/...) the
    caller must also be an operator of that streamer."""
    user = accounts.session_user(request.cookies.get("session"))
    if not user:
        return RedirectResponse("/login", status_code=302)
    m = OBS_PATH_RE.match(request.headers.get("X-Forwarded-Uri", ""))
    if m:
        t = stack.get_tenant(m.group(1))
        if not t or not accounts.allowed(user, t, "operator"):
            return Response("forbidden", status_code=403)
    return Response(status_code=204)


class PasswordChange(BaseModel):
    current: str
    new: str


@app.get("/api/me")
def me(request: Request):
    user = current_user(request)
    return {
        "user": user,
        "admin": accounts.is_admin(user),
        "builtin": user == accounts.ENV_USER,
        "mode": stack.MODE,
        "tenants": [{**t.public(), "role": r} for t, r in accounts.visible_tenants(user)],
    }


@app.post("/api/me/password")
def change_my_password(body: PasswordChange, request: Request):
    user = current_user(request)
    if user == accounts.ENV_USER:
        bad("this account's password lives in .env (DASH_PASS_HASH)")
    if not accounts.verify(user, body.current):
        time.sleep(0.5)
        bad("current password is wrong", 403)
    try:
        accounts.set_password(user, body.new)
    except ValueError as e:
        bad(str(e))
    return {"ok": True, "signed_out": True}


# ---------------------------------------------------- RTMP auth callbacks ---
# nginx on_publish (ingest/conf/nginx.conf). Reached over the compose network.

async def _form_name(request):
    form = await request.form()
    return str(form.get("name") or "").strip()


@app.post("/rtmp/auth/publish")
async def rtmp_publish(request: Request):
    ok = stack.tenant_by_publish_key(await _form_name(request)) is not None
    return Response("ok" if ok else "forbidden", status_code=200 if ok else 403)


@app.post("/rtmp/auth/restream/{tid}")
async def rtmp_restream(tid: str, request: Request):
    t = stack.get_tenant(tid)
    name = await _form_name(request)
    ok = bool(t and name and secrets.compare_digest(name, t.restream_key))
    return Response("ok" if ok else "forbidden", status_code=200 if ok else 403)


# --------------------------------------------------------------- overview ---

def _summary(t, role):
    wd = stack.watchdog_state(t) or {}
    return {**t.public(), "role": role,
            "reachable": bool(wd.get("obs_connected")),
            "ingest": bool(wd.get("ingest_healthy")),
            "scene": wd.get("scene")}


@app.get("/api/overview")
def overview(request: Request):
    """One line per visible streamer for the switcher - from the watchdogs
    only, which answer in milliseconds, instead of opening every OBS."""
    user = current_user(request)
    pairs = accounts.visible_tenants(user)
    with ThreadPoolExecutor(max_workers=8) as ex:
        return {"tenants": list(ex.map(lambda p: _summary(*p), pairs))}


# ---------------------------------------------------------- control room ---

@app.get("/api/t/{tid}/status")
def status(tid: str, request: Request):
    user, t = guard(request, tid, "viewer")
    out = {"role": accounts.role(user, t), "watchdog": stack.watchdog_state(t),
           "obs": None, "scenes": None}

    def read(cl):
        s = cl.call("GetStreamStatus")
        sc = cl.call("GetSceneList")
        try:
            muted = cl.call("GetInputMute", inputName=stack.SOURCE_INGEST)["inputMuted"]
        except OBSError:
            muted = None   # watchdog has not created the source yet
        return s, sc, muted

    muted = None
    try:
        s, sc, muted = stack.obs(t, read)
        out["obs"] = {"streaming": s["outputActive"], "duration_ms": s["outputDuration"],
                      "dropped_frames": s["outputSkippedFrames"],
                      "total_frames": s["outputTotalFrames"]}
        # OBS lists scenes bottom-up; the panel shows them as OBS's dock does.
        out["scenes"] = {"current": sc["currentProgramSceneName"],
                         "all": [x["sceneName"] for x in reversed(sc["scenes"])]}
    except (stack.OBSUnavailable, OBSError):
        pass
    out["ingest"] = {**stack.ingest_stats(t), "muted": muted}
    cfg = stack.load_config(t)
    out["live_scenes"] = cfg["live_scenes"]
    out["failover_enabled"] = cfg["failover_enabled"]
    out["brb_file"] = cfg["brb_file"]
    out["twitch_channels"] = [{"id": c["id"], "name": c["name"]} for c in cfg["twitch_channels"]]
    return out


@app.get("/api/t/{tid}/connection")
def connection(tid: str, request: Request):
    _, t = guard(request, tid, "operator")
    return stack.connection_info(t)


@app.post("/api/t/{tid}/stream/{action}")
def stream(tid: str, action: str, request: Request):
    _, t = guard(request, tid, "operator")
    if action not in ("start", "stop"):
        bad("unknown action", 404)
    user = current_user(request)
    if action == "stop":
        stack.obs(t, lambda cl: cl.call("StopStream"))
        livelog.event(t, f"{user} stopped the stream")
        return {"ok": True}

    livelog.event(t, f"{user} started the stream")
    stack.obs(t, lambda cl: cl.call("StartStream"))
    # StartStream only says OBS accepted the request; whether the output
    # really runs (encoder opened, RTMP connected) shows a moment later.
    lost = False
    for _ in range(16):
        time.sleep(0.5)
        try:
            if stack.obs(t, lambda cl: cl.call("GetStreamStatus"))["outputActive"]:
                livelog.event(t, "OBS is streaming")
                return {"ok": True}
        except OBSError:
            pass
        except Exception:
            lost = True    # connection gone: OBS died right after the start
    if lost:
        livelog.event(t, "OBS crashed when the stream started - usually the encoder. "
                         "Set OBS_ENCODER=x264 in .env to rule it out", "err")
        bad("OBS crashed when the stream started. The live log shows the last lines before it.", 502)
    livelog.event(t, "OBS did not start streaming within 8 s - see the OBS lines above", "err")
    bad("OBS did not start the stream. The live log shows why.", 502)


class Name(BaseModel):
    name: str


@app.post("/api/t/{tid}/scene")
def set_scene(tid: str, body: Name, request: Request):
    _, t = guard(request, tid, "operator")
    stack.obs(t, lambda cl: cl.call("SetCurrentProgramScene", sceneName=body.name))
    livelog.event(t, f"{current_user(request)} switched to {body.name}")
    return {"ok": True}


class Toggle(BaseModel):
    enabled: bool


@app.post("/api/t/{tid}/failover")
def set_failover(tid: str, body: Toggle, request: Request):
    """Pause/resume automatic BRB switching. Persisted, because the watchdog
    reads the file and a dashboard restart must not silently flip it."""
    _, t = guard(request, tid, "operator")
    stack.update_config(t, lambda c: c.__setitem__("failover_enabled", body.enabled))
    livelog.event(t, f"{current_user(request)} {'resumed' if body.enabled else 'paused'} Auto-BRB",
                  None if body.enabled else "warn")
    return {"ok": True, "failover_enabled": body.enabled}


@app.post("/api/t/{tid}/live-scenes")
def add_live_scene(tid: str, body: Name, request: Request):
    """Make a scene count as on air: create it in OBS if needed and reference
    the shared Ingest source into it (never a copy - sls serves one player
    per stream id). The layout itself is arranged in OBS."""
    _, t = guard(request, tid, "operator")
    name = body.name.strip()
    if not stack.LABEL_RE.match(name):
        bad("scene name: 1-64 characters, no control characters")
    if name == stack.SCENE_BRB:
        bad("BRB is the failsafe screen and cannot also be live")
    if name in (stack.SCENE_TESTBILD, stack.SCENE_ALERTS):
        bad(f"{name} is managed by the stack and cannot be a live scene")
    if name in stack.load_config(t)["live_scenes"]:
        bad(f"{name} is already a live scene", 409)

    def setup(cl):
        if name not in {s["sceneName"] for s in cl.call("GetSceneList")["scenes"]}:
            cl.call("CreateScene", sceneName=name)
        try:
            cl.call("GetSceneItemId", sceneName=name, sourceName=stack.SOURCE_INGEST)
        except OBSError:
            cl.call("CreateSceneItem", sceneName=name, sourceName=stack.SOURCE_INGEST,
                    sceneItemEnabled=True)

    stack.obs(t, setup)
    cfg = stack.update_config(
        t, lambda c: name in c["live_scenes"] or c["live_scenes"].append(name))
    return {"ok": True, "live_scenes": cfg["live_scenes"]}


@app.delete("/api/t/{tid}/live-scenes/{name}")
def remove_live_scene(tid: str, name: str, request: Request):
    """Stop counting a scene as live. The scene and its layout stay in OBS."""
    _, t = guard(request, tid, "operator")
    if name == stack.SCENE_LIVE:
        bad(f"{stack.SCENE_LIVE} is the fallback scene and stays")
    if name not in stack.load_config(t)["live_scenes"]:
        bad(f"{name} is not a live scene", 404)
    cfg = stack.update_config(
        t, lambda c: c.__setitem__("live_scenes", [s for s in c["live_scenes"] if s != name]))
    return {"ok": True, "live_scenes": cfg["live_scenes"]}


@app.post("/api/t/{tid}/ingest/fix")
def fix_ingest(tid: str, request: Request):
    """Restart the shared SRT source: fresh buffers, picture and sound back in
    sync. 1-2 s of black on screen; the Twitch output keeps running."""
    _, t = guard(request, tid, "operator")
    stack.obs(t, lambda cl: cl.call(
        "TriggerMediaInputAction", inputName=stack.SOURCE_INGEST,
        mediaAction="OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART"))
    return {"ok": True}


@app.post("/api/t/{tid}/ingest/mute")
def mute_ingest(tid: str, request: Request):
    _, t = guard(request, tid, "operator")
    muted = stack.obs(t, lambda cl: cl.call(
        "ToggleInputMute", inputName=stack.SOURCE_INGEST)["inputMuted"])
    return {"ok": True, "muted": muted}


# ---------------------------------------------------------------- Twitch ---

class Channel(BaseModel):
    name: str
    key: str


@app.get("/api/t/{tid}/twitch")
def list_twitch(tid: str, request: Request):
    _, t = guard(request, tid, "owner")
    return {"channels": [{"id": c["id"], "name": c["name"], "key_tail": c["key"][-4:]}
                         for c in stack.load_config(t)["twitch_channels"]]}


@app.post("/api/t/{tid}/twitch")
def add_twitch(tid: str, body: Channel, request: Request):
    _, t = guard(request, tid, "owner")
    name, key = body.name.strip(), body.key.strip()
    if not stack.LABEL_RE.match(name):
        bad("label: 1-64 characters, no control characters")
    if not stack.STREAM_KEY_RE.match(key):
        bad("stream key may only contain letters, digits, _ and -")

    def add(c):
        c["twitch_channels"].append({"id": secrets.token_hex(4), "name": name, "key": key})

    with stack._cfg_lock:
        cfg = stack.update_config(t, add)
        stack.write_restream(t, cfg["twitch_channels"])
    return {"ok": True}


@app.delete("/api/t/{tid}/twitch/{cid}")
def remove_twitch(tid: str, cid: str, request: Request):
    _, t = guard(request, tid, "owner")
    with stack._cfg_lock:
        before = len(stack.load_config(t)["twitch_channels"])
        cfg = stack.update_config(t, lambda c: c.__setitem__(
            "twitch_channels", [x for x in c["twitch_channels"] if x["id"] != cid]))
        if len(cfg["twitch_channels"]) == before:
            bad("no such channel", 404)
        stack.write_restream(t, cfg["twitch_channels"])
    return {"ok": True}


# ------------------------------------------------------------- live log ---

@app.get("/api/t/{tid}/log")
def live_log(tid: str, request: Request, since: int = 0):
    _, t = guard(request, tid, "operator")
    seq, lines, stats = livelog.feed(t.id).since(since)
    return {"seq": seq, "lines": lines, "stats": stats}


# --------------------------------------------------------------- alerts ---
# Overlay URLs carry the streamer's secret StreamElements/Streamlabs token,
# so the list is operator+ like the stream key.

class Overlay(BaseModel):
    name: str
    url: str


class OverlayPatch(BaseModel):
    name: str | None = None
    url: str | None = None
    enabled: bool | None = None


def _check_overlay(name, url):
    if not stack.LABEL_RE.match(name):
        bad("name: 1-64 characters, no control characters")
    if not overlays.URL_RE.match(url):
        bad("URL must start with http:// or https:// and contain no spaces")


def _sync_overlays(t, cfg):
    """Push the list to OBS. The config is saved either way; an OBS that is
    down picks it up when the dashboard wires it on its next start."""
    try:
        stack.obs(t, lambda cl: overlays.apply(cl, cfg["overlays"]))
        return {"ok": True, "applied": True}
    except Exception as e:
        return {"ok": True, "applied": False, "warning": f"saved, but OBS did not take it yet ({e})"}


@app.get("/api/t/{tid}/overlays")
def list_overlays(tid: str, request: Request):
    _, t = guard(request, tid, "operator")
    out = {"overlays": stack.load_config(t)["overlays"], "canvas": None}
    try:
        out["canvas"] = list(stack.obs(t, overlays.canvas))
    except Exception:
        pass
    return out


@app.post("/api/t/{tid}/overlays")
def add_overlay(tid: str, body: Overlay, request: Request):
    _, t = guard(request, tid, "operator")
    name, url = body.name.strip(), body.url.strip()
    _check_overlay(name, url)

    def add(c):
        if len(c["overlays"]) >= overlays.MAX_OVERLAYS:
            bad(f"at most {overlays.MAX_OVERLAYS} overlays")
        if any(o["name"] == name for o in c["overlays"]):
            bad(f"an overlay named {name} already exists", 409)
        c["overlays"].append({"id": secrets.token_hex(4), "name": name, "url": url,
                              "enabled": True})

    with stack._cfg_lock:
        cfg = stack.update_config(t, add)
    return _sync_overlays(t, cfg)


@app.patch("/api/t/{tid}/overlays/{oid}")
def edit_overlay(tid: str, oid: str, body: OverlayPatch, request: Request):
    _, t = guard(request, tid, "operator")

    def change(c):
        o = next((x for x in c["overlays"] if x["id"] == oid), None)
        if not o:
            bad("no such overlay", 404)
        name = body.name.strip() if body.name is not None else o["name"]
        url = body.url.strip() if body.url is not None else o["url"]
        _check_overlay(name, url)
        if any(x["name"] == name and x["id"] != oid for x in c["overlays"]):
            bad(f"an overlay named {name} already exists", 409)
        o.update(name=name, url=url)
        if body.enabled is not None:
            o["enabled"] = body.enabled

    with stack._cfg_lock:
        cfg = stack.update_config(t, change)
    return _sync_overlays(t, cfg)


@app.delete("/api/t/{tid}/overlays/{oid}")
def remove_overlay(tid: str, oid: str, request: Request):
    _, t = guard(request, tid, "operator")
    with stack._cfg_lock:
        before = len(stack.load_config(t)["overlays"])
        cfg = stack.update_config(t, lambda c: c.__setitem__(
            "overlays", [x for x in c["overlays"] if x["id"] != oid]))
        if len(cfg["overlays"]) == before:
            bad("no such overlay", 404)
    return _sync_overlays(t, cfg)


@app.post("/api/t/{tid}/overlays/{oid}/refresh")
def refresh_overlay(tid: str, oid: str, request: Request):
    _, t = guard(request, tid, "operator")
    o = next((x for x in stack.load_config(t)["overlays"] if x["id"] == oid), None)
    if not o:
        bad("no such overlay", 404)
    stack.obs(t, lambda cl: overlays.refresh(cl, o))
    return {"ok": True}


# ------------------------------------------------------------------- BRB ---

@app.post("/api/t/{tid}/brb")
async def upload_brb(tid: str, file: UploadFile, request: Request):
    _, t = guard(request, tid, "operator")
    ext = Path(file.filename or "brb").suffix.lower()
    if ext not in IMAGE_EXTS | VIDEO_EXTS:
        bad(f"unsupported file type {ext or '(none)'}")
    t.media_dir.mkdir(parents=True, exist_ok=True)
    dest = t.media_dir / f"brb{ext}"
    part = dest.with_suffix(ext + ".part")
    written = 0
    try:
        with part.open("wb") as f:
            while chunk := await file.read(1024 * 1024):
                written += len(chunk)
                if written > MAX_BRB_BYTES:
                    bad(f"file larger than {MAX_BRB_BYTES // 2**20} MB", 413)
                f.write(chunk)
        part.replace(dest)
    finally:
        part.unlink(missing_ok=True)

    image = ext in IMAGE_EXTS
    path = t.obs_path(dest)

    def apply(cl):
        if image:
            cl.call("SetInputSettings", inputName=stack.SOURCE_BRB_IMAGE,
                    inputSettings={"file": path}, overlay=True)
        else:
            cl.call("SetInputSettings", inputName=stack.SOURCE_BRB_MEDIA, overlay=True,
                    inputSettings={"is_local_file": True, "local_file": path, "looping": True})
        for src, on in ((stack.SOURCE_BRB_IMAGE, image), (stack.SOURCE_BRB_MEDIA, not image)):
            item = cl.call("GetSceneItemId", sceneName=stack.SCENE_BRB,
                           sourceName=src)["sceneItemId"]
            cl.call("SetSceneItemEnabled", sceneName=stack.SCENE_BRB,
                    sceneItemId=item, sceneItemEnabled=on)

    stack.obs(t, apply)
    stack.update_config(t, lambda c: c.__setitem__("brb_file", dest.name))
    return {"ok": True, "file": dest.name}


class PlayerSettings(BaseModel):
    mode: str
    clips_channel: str = ""
    clips_range: str = "7d"
    clips_pick: str = "top"
    clips_max_len: int = 0
    clips_len_mode: str = "skip"
    clips_exclude: str = ""
    clips_creators: str = ""
    overlay_info: bool = True
    overlay_timer: bool = False
    shuffle: bool = True
    volume: int = 60


@app.get("/api/t/{tid}/brb-player")
def get_player(tid: str, request: Request):
    _, t = guard(request, tid, "viewer")
    return {**stack.load_config(t)["brb_player"], "clips": clips.status(t.id),
            "last_event": clips.last_event(t.id)}


@app.post("/api/t/{tid}/brb-player")
def set_player(tid: str, body: PlayerSettings, request: Request):
    _, t = guard(request, tid, "operator")
    if body.mode not in ("off", "clips"):
        bad("unknown mode")
    if body.clips_range not in stack.CLIP_RANGES:
        bad("unknown clip range")
    if body.clips_pick not in stack.CLIP_PICKS:
        bad("unknown clip order")
    if body.clips_max_len not in stack.CLIP_MAX_LENS:
        bad("unknown clip length")
    exclude = [w.strip() for w in body.clips_exclude.split(",") if w.strip()][:30]
    if any(len(w) > 40 for w in exclude):
        bad("skip words: 40 characters each at most")
    creators = [c.strip().lstrip("@") for c in body.clips_creators.split(",") if c.strip()][:30]
    if any(not CLIPPER_RE.match(c) for c in creators):
        bad("clippers: Twitch user names, comma separated")
    channel = body.clips_channel.strip().lstrip("@").lower()
    if "twitch.tv/" in channel:
        channel = channel.split("twitch.tv/")[-1].split("/")[0].split("?")[0]
    if channel and not TWITCH_LOGIN_RE.match(channel):
        bad("not a Twitch channel name")
    if body.mode == "clips" and not channel:
        bad("Twitch channel required")

    new = {
        "mode": body.mode, "clips_channel": channel,
        "clips_range": body.clips_range, "clips_pick": body.clips_pick,
        "clips_max_len": body.clips_max_len,
        "clips_len_mode": "cut" if body.clips_len_mode == "cut" else "skip",
        "clips_exclude": exclude, "clips_creators": creators,
        "overlay_info": body.overlay_info, "overlay_timer": body.overlay_timer,
        "shuffle": body.shuffle, "volume": max(0, min(100, body.volume)),
    }
    old = stack.load_config(t)["brb_player"]
    stack.update_config(t, lambda c: c.__setitem__("brb_player", new))
    if any(new[k] != old[k] for k in clips.SELECTION_KEYS) or not clips.index(t):
        clips.refresh_async(t)
    stack.obs(t, lambda cl: clips.apply_player(cl, t, new))
    return {**new, "clips": clips.status(t.id)}


@app.post("/api/t/{tid}/brb-player/refresh")
def refresh_clips(tid: str, request: Request):
    _, t = guard(request, tid, "operator")
    clips.refresh_async(t)
    return {"ok": True}


# The clip player page and its data. OBS loads these directly over the
# compose network (dashboard:8000), so no login; from outside they sit
# behind Caddy's login like everything else.

def _tenant_or_404(tid):
    t = stack.get_tenant(tid)
    if not t:
        bad("no such streamer", 404)
    return t


@app.get("/brb/{tid}/player")
def player_page(tid: str):
    _tenant_or_404(tid)
    return FileResponse(STATIC / "brb-player.html")


@app.get("/brb/{tid}/player/state")
def player_state(tid: str):
    t = _tenant_or_404(tid)
    p = stack.load_config(t)["brb_player"]
    listed = clips.index(t) if p["mode"] == "clips" else []
    return {
        "mode": p["mode"], "shuffle": p["shuffle"], "volume": p["volume"],
        "overlay_info": p["overlay_info"], "overlay_timer": p["overlay_timer"],
        "cut_at": p["clips_max_len"] if p["clips_len_mode"] == "cut" else 0,
        "clips": [{"src": f"/brb/{t.id}/clips/{c['file']}", "title": c.get("title", ""),
                   "duration": c.get("duration", 0), "clipper": c.get("clipper", ""),
                   "game": c.get("game", ""), "timestamp": c.get("timestamp", 0)}
                  for c in listed],
    }


@app.post("/brb/{tid}/player/log")
async def player_log(tid: str, request: Request):
    t = _tenant_or_404(tid)
    clips.log_event(t.id, (await request.body()).decode("utf-8", "replace")[:300])
    return {"ok": True}


@app.get("/testbild")
def testbild():
    """The test card for the watchdog's fixed Testbild scene (all streamers)."""
    return FileResponse(STATIC / "testbild.html")


@app.get("/brb/{tid}/clips/{name}")
def clip_file(tid: str, name: str):
    t = _tenant_or_404(tid)
    if not re.match(r"^[A-Za-z0-9_-]{1,80}\.mp4$", name):
        bad("not found", 404)
    path = t.clips_dir / name
    if not path.is_file():
        bad("not found", 404)
    return FileResponse(path, media_type="video/mp4")


# ------------------------------------------------------------------ team ---

class Member(BaseModel):
    user: str
    role: str


@app.get("/api/t/{tid}/members")
def list_members(tid: str, request: Request):
    _, t = guard(request, tid, "owner")
    if stack.MODE != "multi":
        bad("only available in multi-user mode", 404)
    return {"members": [{"user": u, "role": r} for u, r in sorted(t.members.items())],
            "users": [u["name"] for u in accounts.list_users()]
            if accounts.is_admin(current_user(request)) else None}


@app.post("/api/t/{tid}/members")
def put_member(tid: str, body: Member, request: Request):
    user, t = guard(request, tid, "owner")
    if stack.MODE != "multi":
        bad("only available in multi-user mode", 404)
    name = body.user.strip().lower()
    if body.role not in stack.ROLES:
        bad("role must be viewer, operator or owner")
    if not accounts.exists(name):
        bad("no account with that name - a server admin creates accounts", 404)
    if name == user and not accounts.is_admin(user) and body.role != "owner":
        bad("you cannot lower your own role")
    stack.set_member(t.id, name, body.role)
    return {"ok": True}


@app.delete("/api/t/{tid}/members/{name}")
def remove_member(tid: str, name: str, request: Request):
    user, t = guard(request, tid, "owner")
    if stack.MODE != "multi":
        bad("only available in multi-user mode", 404)
    if name == user and not accounts.is_admin(user):
        bad("you cannot remove yourself")
    stack.set_member(t.id, name, None)
    return {"ok": True}


# ----------------------------------------------------------------- admin ---

class NewUser(BaseModel):
    name: str
    password: str
    admin: bool = False


class NewPassword(BaseModel):
    password: str


class NewTenant(BaseModel):
    id: str
    name: str
    owner: str = ""


@app.get("/api/admin/users")
def admin_users(request: Request):
    admin_only(request)
    return {"users": accounts.list_users()}


@app.post("/api/admin/users")
def admin_create_user(body: NewUser, request: Request):
    admin_only(request)
    try:
        return {"ok": True, "name": accounts.create_user(body.name, body.password, body.admin)}
    except ValueError as e:
        bad(str(e))


@app.post("/api/admin/users/{name}/password")
def admin_set_password(name: str, body: NewPassword, request: Request):
    admin_only(request)
    try:
        accounts.set_password(name, body.password)
    except ValueError as e:
        bad(str(e))
    return {"ok": True}


@app.post("/api/admin/users/{name}/admin")
def admin_set_admin(name: str, body: Toggle, request: Request):
    me_ = admin_only(request)
    if name == me_:
        bad("you cannot change your own admin flag")
    try:
        accounts.set_admin(name, body.enabled)
    except ValueError as e:
        bad(str(e))
    return {"ok": True}


@app.delete("/api/admin/users/{name}")
def admin_delete_user(name: str, request: Request):
    me_ = admin_only(request)
    if name == me_:
        bad("you cannot delete yourself")
    try:
        accounts.delete_user(name)
    except ValueError as e:
        bad(str(e))
    return {"ok": True}


@app.get("/api/admin/tenants")
def admin_tenants(request: Request):
    admin_only(request)
    return {"tenants": [{**t.public(), "members": len(t.members)} for t in stack.tenants()],
            "provisioner": stack.provisioner_status()}


@app.post("/api/admin/tenants")
def admin_create_tenant(body: NewTenant, request: Request):
    admin_only(request)
    tid = body.id.strip().lower()
    name = body.name.strip()
    owner = body.owner.strip().lower()
    if not stack.TENANT_ID_RE.match(tid):
        bad("id: 2-16 characters, a-z and 0-9, starting with a letter")
    if not stack.LABEL_RE.match(name):
        bad("name: 1-64 characters")
    if owner and not accounts.exists(owner):
        bad(f"no account named {owner}")
    try:
        t = stack.create_tenant(tid, name, owner or None)
    except ValueError as e:
        bad(str(e), 409)
    prepare(t)
    stack.sls_register(t)
    started = stack.provision()
    wire_obs_async(t.id)
    return {"ok": True, "id": t.id, "provisioning": started}


@app.patch("/api/admin/tenants/{tid}")
def admin_rename_tenant(tid: str, body: Name, request: Request):
    admin_only(request)
    if not stack.get_tenant(tid):
        bad("no such streamer", 404)
    if not stack.LABEL_RE.match(body.name.strip()):
        bad("name: 1-64 characters")
    stack.rename_tenant(tid, body.name.strip())
    return {"ok": True}


@app.delete("/api/admin/tenants/{tid}")
def admin_delete_tenant(tid: str, request: Request):
    """Removes the streamer's containers, keys and restream app. Their files
    under data/tenants/<id>/ and the OBS config volume stay on disk, so a
    mistaken click does not destroy hand-built scenes."""
    admin_only(request)
    if tid == stack.MAIN:
        bad("the main streamer cannot be deleted")
    rec = stack.delete_tenant(tid)
    if not rec:
        bad("no such streamer", 404)
    stack.drop_client(tid)
    stack.remove_restream(tid)
    stack.sls_unregister(rec.get("play_key", ""))
    return {"ok": True, "provisioning": stack.provision()}


# ------------------------------------------------------------ open source ---

@app.get("/api/open-source")
def open_source():
    return json.loads((STATIC / "opensource.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- static ---

@app.get("/")
def index():
    return _page("index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
