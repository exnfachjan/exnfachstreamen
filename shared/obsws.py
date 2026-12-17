# Copyright (c) 2026 exnfachjan
# Licensed under the Apache License 2.0 with the Commons Clause - see LICENSE
# in the repository root. Selling this software is not permitted.
"""Minimal synchronous obs-websocket 5.x client.

Written for this project instead of depending on obsws-python, which is
GPL-3.0-only: importing it would have put the dashboard and the watchdog under
the GPL too. The protocol subset needed here is small - Hello, Identify,
Request, RequestResponse - and is documented at
https://github.com/obsproject/obs-websocket/blob/master/docs/generated/protocol.md

No event subscriptions: both callers poll, so every frame that arrives after a
request is that request's response (anything else is skipped by requestId).

Usage:
    cl = Client("obs", 4455, "secret")
    cl.call("SetCurrentProgramScene", sceneName="LIVE")
    cl.call("GetSceneList")["currentProgramSceneName"]
"""

import base64
import hashlib
import json
import threading
import uuid

import websocket  # websocket-client, Apache-2.0

OP_HELLO, OP_IDENTIFY, OP_IDENTIFIED, OP_REQUEST, OP_RESPONSE = 0, 1, 2, 6, 7
RPC_VERSION = 1


class OBSError(Exception):
    """OBS answered, but the request failed (bad scene name, missing input...)."""

    def __init__(self, request_type, code, comment):
        super().__init__(f"{request_type} failed ({code}): {comment or 'no comment'}")
        self.code = code


class Client:
    def __init__(self, host, port, password, timeout=5.0):
        self.timeout = timeout
        self._lock = threading.Lock()
        self._ws = websocket.create_connection(
            f"ws://{host}:{port}", timeout=timeout,
            subprotocols=["obswebsocket.json"],
        )
        try:
            hello = self._recv()
            if hello.get("op") != OP_HELLO:
                raise ConnectionError("obs-websocket did not say Hello")
            ident = {"rpcVersion": RPC_VERSION, "eventSubscriptions": 0}
            auth = hello["d"].get("authentication")
            if auth:
                secret = _b64sha(password + auth["salt"])
                ident["authentication"] = _b64sha(secret + auth["challenge"])
            self._send(OP_IDENTIFY, ident)
            if self._recv().get("op") != OP_IDENTIFIED:
                raise ConnectionError("obs-websocket refused to identify (wrong password?)")
        except Exception:
            self.close()
            raise

    def _send(self, op, d):
        self._ws.send(json.dumps({"op": op, "d": d}))

    def _recv(self):
        return json.loads(self._ws.recv())

    def call(self, request_type, **data):
        """Send one request and return its responseData (a dict, maybe empty)."""
        rid = uuid.uuid4().hex
        with self._lock:
            self._send(OP_REQUEST, {"requestType": request_type, "requestId": rid,
                                    "requestData": data})
            while True:
                msg = self._recv()
                if msg.get("op") == OP_RESPONSE and msg["d"].get("requestId") == rid:
                    break
        d = msg["d"]
        status = d.get("requestStatus") or {}
        if not status.get("result"):
            raise OBSError(request_type, status.get("code"), status.get("comment"))
        return d.get("responseData") or {}

    def close(self):
        try:
            self._ws.close()
        except Exception:
            pass


def _b64sha(text):
    return base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()
