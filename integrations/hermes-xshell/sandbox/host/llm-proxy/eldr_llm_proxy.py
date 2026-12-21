#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""eldr-llm-proxy: credential-injecting proxy from the eldr-sandbox VM to the upstream LLM server.

The sandbox holds only a per-sandbox token. This proxy checks that token, drops every
request field it does not know, forces the model name, caps max_tokens, swaps in the real upstream key
and relays the upstream answer. Standard library only. Loopback only.
"""
import collections
import hmac
import http.client
import http.server
import json
import os
import re
import signal
import stat
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone

# ---- Config: constants, each overridable by an environment variable ---------------------
LISTEN_HOST = os.environ.get("LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "18899"))
UPSTREAM = os.environ.get("UPSTREAM", "http://127.0.0.1:8000")
MODEL = os.environ.get("MODEL", "local-model")
KEY_FILE = os.path.expanduser(os.environ.get("KEY_FILE", "~/.config/eldr-llm-proxy/spark.key"))
TOKEN_FILE = os.path.expanduser(os.environ.get("TOKEN_FILE", "~/.config/eldr-llm-proxy/sandbox.token"))
MAX_BODY = int(os.environ.get("MAX_BODY", "2_000_000"))
MAX_TOKENS_CAP = int(os.environ.get("MAX_TOKENS_CAP", "8192"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "1"))
QUEUE_WAIT_S = float(os.environ.get("QUEUE_WAIT_S", "900"))
RATE_PER_HOUR = int(os.environ.get("RATE_PER_HOUR", "240"))
UPSTREAM_TIMEOUT_S = float(os.environ.get("UPSTREAM_TIMEOUT_S", "1800"))

UPSTREAM_PATH = "/v1/chat/completions"
# The only top-level request fields passed upstream. Anything else is dropped.
ALLOWED_KEYS = frozenset({
    "messages", "tools", "tool_choice", "stream", "stream_options", "temperature", "top_p", "stop", "n",
    "presence_penalty", "frequency_penalty", "response_format", "seed", "parallel_tool_calls",
    "max_tokens", "max_completion_tokens", "model", "user",
})
_SECRET_RE = re.compile(r"[\x21-\x7e]+")  # a secret is one run of printable ASCII with no spaces

# State shared by all handler threads. TOKEN, UPSTREAM_KEY and UP_* are set once in main().
SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT)
TOKEN = b""
UPSTREAM_KEY = ""
UP_HOST, UP_PORT = "", 80
_log_lock = threading.Lock()


class RateLimiter:
    """Sliding window: at most `limit` accepted chat requests in any rolling hour."""

    def __init__(self, limit):
        self.limit = limit
        self.hits = collections.deque()
        self.lock = threading.Lock()

    def allow(self):
        now = time.monotonic()
        with self.lock:
            while self.hits and now - self.hits[0] >= 3600:
                self.hits.popleft()
            if len(self.hits) >= self.limit:
                return False
            self.hits.append(now)
            return True


RATE = RateLimiter(RATE_PER_HOUR)


def log(**fields):
    """One JSON line to stderr (journald). Callers pass metadata only: never bodies, headers, tokens or keys."""
    fields["ts"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    line = json.dumps(fields, separators=(",", ":")) + "\n"
    with _log_lock:
        sys.stderr.write(line)
        sys.stderr.flush()


def fatal(reason):
    log(event="fatal", reason=reason)
    sys.exit(1)


def load_secret(path, name):
    """Read a one-line secret file. Refuses missing, non-regular, empty or not-600 files."""
    try:
        st = os.lstat(path)
    except OSError:
        fatal(f"{name} file missing: {path}")
    if not stat.S_ISREG(st.st_mode):
        fatal(f"{name} file is not a regular file: {path}")
    if stat.S_IMODE(st.st_mode) != 0o600:
        fatal(f"{name} file must have mode 600 (has {oct(stat.S_IMODE(st.st_mode))}): {path}")
    try:
        with open(path, "rb") as f:
            value = f.read(4096).strip().decode("ascii")
    except (OSError, UnicodeDecodeError):
        fatal(f"{name} file unreadable or not ASCII: {path}")
    if not _SECRET_RE.fullmatch(value):
        fatal(f"{name} file is empty or contains whitespace inside: {path}")
    return value


def sanitize(body):
    """Build the upstream request body from the client's JSON object. Returns (body, None) or (None, reason)."""
    out = {k: v for k, v in body.items() if k in ALLOWED_KEYS}
    out["model"] = MODEL                                  # always override the client's model name
    if out.get("max_tokens") is None:                     # missing or null: use the cap
        out["max_tokens"] = MAX_TOKENS_CAP
    if "max_completion_tokens" in out and out["max_completion_tokens"] is None:
        del out["max_completion_tokens"]
    for key in ("max_tokens", "max_completion_tokens"):
        if key in out:
            v = out[key]
            if type(v) is not int or v < 1:               # bools, floats and strings are rejected
                return None, "invalid " + key
            out[key] = min(v, MAX_TOKENS_CAP)
    if "n" in out:
        out["n"] = 1
    return out, None


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "eldr-llm-proxy"
    timeout = 60  # socket timeout for client reads and writes; upstream waits use UPSTREAM_TIMEOUT_S

    def log_message(self, format, *args):
        pass  # the default access log prints request paths; log() replaces it

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def __getattr__(self, name):
        # PUT, DELETE and the rest also go through routing, so they get 404 rather than 501.
        if name.startswith("do_"):
            return lambda: self._route(name[3:])
        raise AttributeError(name)

    # ---- plumbing -------------------------------------------------------------------------
    def _route(self, method):
        t0 = time.monotonic()
        self._status, self._req_bytes, self._resp_bytes = 0, 0, 0
        self._stream, self._queued_ms, self._error = False, 0, None
        self._headers_sent = False
        self._body_unread = self._has_body()
        try:
            self._dispatch(method)
        except OSError as e:          # client went away or timed out: nothing more to send
            self._error = type(e).__name__
            self.close_connection = True
        except Exception as e:        # a bug must not leak details to the client
            self._error = type(e).__name__
            self.close_connection = True
            if not self._headers_sent:
                try:
                    self._json(500, {"error": "internal error"})
                except OSError:
                    pass
        finally:
            fields = {"event": "request", "method": method, "path": self.path[:200], "status": self._status,
                      "req_bytes": self._req_bytes, "resp_bytes": self._resp_bytes,
                      "ms": round((time.monotonic() - t0) * 1000), "stream": self._stream,
                      "queued_ms": self._queued_ms}
            if self._error:
                fields["error"] = self._error
            log(**fields)

    def _has_body(self):
        cl = self.headers.get("Content-Length")
        return bool(self.headers.get("Transfer-Encoding")) or cl not in (None, "0")

    def _authorized(self):
        scheme, _, cred = (self.headers.get("Authorization") or "").partition(" ")
        if scheme.lower() != "bearer" or not cred:
            return False
        return hmac.compare_digest(cred.encode("utf-8"), TOKEN)  # the header value is never logged

    def _start(self, status, headers):
        """Send status and headers. If the request body was not read, the connection is closed afterwards."""
        self._status = status
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        if self._body_unread:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self._headers_sent = True

    def _json(self, status, obj):
        data = json.dumps(obj).encode()
        self._start(status, [("Content-Type", "application/json"), ("Content-Length", str(len(data)))])
        if self.command != "HEAD":
            self.wfile.write(data)
            self._resp_bytes = len(data)

    # ---- routing --------------------------------------------------------------------------
    def _dispatch(self, method):
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        if method == "GET" and self.path == "/v1/models":   # answered locally, not forwarded
            return self._json(200, {"object": "list",
                                    "data": [{"id": MODEL, "object": "model", "owned_by": "upstream"}]})
        if method == "POST" and self.path == "/v1/chat/completions":
            return self._chat()
        return self._json(404, {"error": "not found"})

    def _chat(self):
        cl = self.headers.get("Content-Length")
        if cl is None or self.headers.get("Transfer-Encoding"):
            return self._json(411, {"error": "content-length required"})
        if not re.fullmatch(r"[0-9]{1,12}", cl):
            return self._json(400, {"error": "bad content-length"})
        length = int(cl)
        self._req_bytes = length
        if length > MAX_BODY:
            return self._json(413, {"error": "body too large"})
        if not RATE.allow():
            return self._json(429, {"error": "rate limit exceeded"})
        raw = self.rfile.read(length)
        self._body_unread = False
        if len(raw) != length:
            return self._json(400, {"error": "incomplete body"})
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            return self._json(400, {"error": "invalid json"})
        if not isinstance(body, dict):
            return self._json(400, {"error": "body must be a JSON object"})
        upstream_body, reason = sanitize(body)
        if reason:
            return self._json(400, {"error": reason})
        t_q = time.monotonic()
        got = SLOTS.acquire(timeout=QUEUE_WAIT_S)
        self._queued_ms = round((time.monotonic() - t_q) * 1000)
        if not got:
            return self._json(503, {"error": "busy, retry later"})
        try:  # the slot is held for the whole upstream call
            self._forward(upstream_body, body.get("stream") is True)
        finally:
            SLOTS.release()

    # ---- upstream -------------------------------------------------------------------------
    def _forward(self, upstream_body, stream_req):
        data = json.dumps(upstream_body).encode()
        headers = {  # only these go upstream; no other client header is copied
            "Authorization": "Bearer " + UPSTREAM_KEY,
            "Content-Type": "application/json",
            "Accept": self.headers.get("Accept", "*/*"),
            "Content-Length": str(len(data)),
        }
        conn = http.client.HTTPConnection(UP_HOST, UP_PORT, timeout=UPSTREAM_TIMEOUT_S)
        try:
            conn.request("POST", UPSTREAM_PATH, body=data, headers=headers)
            resp = conn.getresponse()
            ctype = resp.getheader("Content-Type") or "application/json"  # the only upstream header passed on
            if resp.status == 200 and (stream_req or ctype.lower().startswith("text/event-stream")):
                self._stream = True
                self._start(200, [("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache"),
                                  ("Transfer-Encoding", "chunked")])
                self._relay(resp)
                return
            blob = resp.read()
        except (OSError, http.client.HTTPException):
            if self._headers_sent:            # too late for a 502: drop the connection
                self.close_connection = True
            else:
                self._json(502, {"error": "upstream unavailable"})
            return
        finally:
            conn.close()
        self._start(resp.status, [("Content-Type", ctype), ("Content-Length", str(len(blob)))])
        self.wfile.write(blob)
        self._resp_bytes = len(blob)

    def _relay(self, resp):
        """Copy the upstream event stream to the client as HTTP/1.1 chunks."""
        while True:
            try:
                piece = resp.read1(65536)
            except (OSError, http.client.HTTPException):
                # Upstream died mid-stream. Omit the terminal chunk so the client sees the cut.
                self.close_connection = True
                return
            if not piece:
                break
            self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
            self.wfile.flush()
            self._resp_bytes += len(piece)
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


def main():
    global TOKEN, UPSTREAM_KEY, UP_HOST, UP_PORT
    if LISTEN_HOST != "127.0.0.1":
        fatal("LISTEN_HOST must be 127.0.0.1")
    try:
        up = urllib.parse.urlsplit(UPSTREAM)
        UP_HOST, UP_PORT = up.hostname or "", up.port or 80
    except ValueError:
        fatal("UPSTREAM is not a valid URL")
    if up.scheme != "http" or not UP_HOST:
        fatal("UPSTREAM must look like http://host:port")
    UPSTREAM_KEY = load_secret(KEY_FILE, "upstream key")
    TOKEN = load_secret(TOKEN_FILE, "sandbox token").encode("ascii")
    try:
        httpd = Server((LISTEN_HOST, LISTEN_PORT), Handler)
    except OSError as e:
        fatal(f"cannot bind {LISTEN_HOST}:{LISTEN_PORT}: {e.strerror}")

    def on_signal(signum, frame):
        # shutdown() blocks until serve_forever() returns, so it runs on another thread.
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    log(event="start", listen=f"{LISTEN_HOST}:{LISTEN_PORT}", model=MODEL)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
    log(event="stopped")


if __name__ == "__main__":
    main()
