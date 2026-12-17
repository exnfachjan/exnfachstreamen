# Copyright (c) 2026 exnfachjan
# Licensed under the Apache License 2.0 with the Commons Clause - see LICENSE
# in the repository root. Selling this software is not permitted.
"""Logins, sessions and who may do what.

Two kinds of account:

* The bootstrap admin from .env (DASH_USER / DASH_PASS_HASH). Always there,
  always a server admin, password only changeable in .env - so a lost
  users.json can never lock the owner out of their own server.
* In multi mode, accounts created in the panel, stored in data/users.json
  (bcrypt hashes). A server admin flag, plus a role per streamer, kept in
  the streamer's record (stack.py, "members").

Roles per streamer, each including the ones before it:

    viewer    sees the control room (state, scenes, bitrate)
    operator  runs the show: start/stop, scenes, Auto-BRB, BRB media,
              clips, remote OBS, the encoder URLs (they contain the key)
    owner     Twitch destinations and the streamer's team
    admin     every streamer, plus streamers and accounts themselves

Sessions live in memory: a dashboard restart means signing in again, and
there is no session table to leak.
"""

import json
import os
import re
import secrets
import threading
import time

import bcrypt

import stack

ENV_USER = os.environ.get("DASH_USER", "admin").strip().lower()
ENV_HASH = os.environ.get("DASH_PASS_HASH", "")
USERS_FILE = stack.DATA / "users.json"
SESSION_TTL = 7 * 86400

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,31}$")
MIN_PASSWORD = 10

_lock = threading.RLock()
_sessions = {}   # token -> (username, expiry)
_DUMMY = bcrypt.hashpw(b"not-a-password", bcrypt.gensalt(rounds=12)).decode()


# ------------------------------------------------------------------ users ---

def _read():
    if stack.MODE != "multi":
        return {}
    try:
        return json.loads(USERS_FILE.read_text()).get("users") or {}
    except (OSError, ValueError):
        return {}


def _write(users):
    stack.atomic_write(USERS_FILE, json.dumps({"users": users}, indent=2), mode=0o600)


def _hash(password):
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode()


def exists(name):
    return name == ENV_USER or name in _read()


def is_admin(name):
    return name == ENV_USER or bool(_read().get(name, {}).get("admin"))


def list_users():
    out = [{"name": ENV_USER, "admin": True, "builtin": True}]
    out += [{"name": n, "admin": bool(u.get("admin")), "builtin": False}
            for n, u in sorted(_read().items())]
    return out


def check_password(password):
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"password needs at least {MIN_PASSWORD} characters")
    if len(password) > 128:
        raise ValueError("password too long")


def create_user(name, password, admin=False):
    name = name.strip().lower()
    if not USERNAME_RE.match(name):
        raise ValueError("user name: 2-32 characters, a-z 0-9 . _ -")
    check_password(password)
    with _lock:
        users = _read()
        if name == ENV_USER or name in users:
            raise ValueError(f"{name} already exists")
        users[name] = {"hash": _hash(password), "admin": bool(admin),
                       "created": int(time.time())}
        _write(users)
    return name


def set_password(name, password):
    check_password(password)
    with _lock:
        users = _read()
        if name not in users:
            raise ValueError("this account's password is set in .env")
        users[name]["hash"] = _hash(password)
        _write(users)
    end_sessions(name)


def set_admin(name, admin):
    with _lock:
        users = _read()
        if name not in users:
            raise ValueError("no such user")
        users[name]["admin"] = bool(admin)
        _write(users)


def delete_user(name):
    with _lock:
        users = _read()
        if name not in users:
            raise ValueError("no such user")
        users.pop(name)
        _write(users)
    stack.forget_user(name)
    end_sessions(name)


def verify(name, password):
    """True if the pair is valid. Always runs one bcrypt check, so timing
    does not reveal whether the user exists."""
    name = (name or "").strip().lower()
    if name == ENV_USER:
        stored = ENV_HASH
    else:
        stored = _read().get(name, {}).get("hash", "")
    # A dummy hash keeps the cost equal for unknown users.
    probe = stored or _DUMMY
    try:
        ok = bcrypt.checkpw(password.encode(), probe.encode())
    except ValueError:
        ok = False
    return bool(stored) and ok


# --------------------------------------------------------------- sessions ---

def start_session(name):
    now = time.time()
    token = secrets.token_urlsafe(32)
    with _lock:
        for t in [t for t, (_, exp) in _sessions.items() if exp < now]:
            _sessions.pop(t, None)
        _sessions[token] = (name, now + SESSION_TTL)
    return token


def session_user(token):
    if not token:
        return None
    with _lock:
        entry = _sessions.get(token)
        if not entry:
            return None
        name, exp = entry
        if exp < time.time() or not exists(name):
            _sessions.pop(token, None)
            return None
        return name


def end_session(token):
    with _lock:
        _sessions.pop(token, None)


def end_sessions(name):
    with _lock:
        for t in [t for t, (u, _) in _sessions.items() if u == name]:
            _sessions.pop(t, None)


# ------------------------------------------------------------------ roles ---

def role(name, tenant):
    if is_admin(name):
        return "admin"
    return tenant.members.get(name)


def allowed(name, tenant, needed):
    r = role(name, tenant)
    return r is not None and stack.RANK[r] >= stack.RANK[needed]


def visible_tenants(name):
    return [(t, role(name, t)) for t in stack.tenants() if role(name, t)]
