# Copyright (c) 2026 exnfachjan
# Licensed under the Apache License 2.0 with the Commons Clause - see LICENSE
# in the repository root. Selling this software is not permitted.
"""The panel's one login, and its sessions.

The account comes from .env (DASH_USER / DASH_PASS_HASH, a bcrypt hash);
its password is changed there, so nothing in the panel can lock the owner
out of their own server.

Sessions live in memory: a dashboard restart means signing in again, and
there is no session table to leak.
"""

import os
import secrets
import threading
import time

import bcrypt

ENV_USER = os.environ.get("DASH_USER", "admin").strip().lower()
ENV_HASH = os.environ.get("DASH_PASS_HASH", "")
SESSION_TTL = 7 * 86400

_lock = threading.Lock()
_sessions = {}   # token -> (username, expiry)
_DUMMY = bcrypt.hashpw(b"not-a-password", bcrypt.gensalt(rounds=12)).decode()


def verify(name, password):
    """True if the pair is valid. Always runs one bcrypt check, so timing
    does not reveal whether the user name was right."""
    name = (name or "").strip().lower()
    stored = ENV_HASH if name == ENV_USER else ""
    try:
        ok = bcrypt.checkpw(password.encode(), (stored or _DUMMY).encode())
    except ValueError:
        ok = False
    return bool(stored) and ok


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
        if exp < time.time() or name != ENV_USER:
            _sessions.pop(token, None)
            return None
        return name


def end_session(token):
    with _lock:
        _sessions.pop(token, None)
