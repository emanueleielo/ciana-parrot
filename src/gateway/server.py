#!/usr/bin/env python3
"""Unified host gateway — runs on host, executes allowed commands for the Docker container."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import signal
import subprocess
import sys
import threading
import webbrowser
from http.cookies import CookieError, SimpleCookie
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

import queue

MAX_CONTENT_LENGTH = 1_048_576  # 1 MB
MAX_TIMEOUT = 600  # 10 minutes

# Path to avatar.html relative to this file (src/gateway/server.py → ../../static/avatar.html)
_REPO_ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", ".."))
_AVATAR_HTML = os.path.join(_REPO_ROOT, "static", "avatar.html")

# ── Avatar SSE relay ────────────────────────────────────────────
# Each connected avatar browser client gets its own queue.
# POST /avatar/emotion pushes to all queues; GET /avatar/events drains them.
_sse_clients: list[queue.Queue] = []
_sse_lock = threading.Lock()

# Build allowlists from config, with standalone fallback.
try:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    from src.config import load_config
    _cfg = load_config()
    HOST = _cfg.gateway.host
    PORT = _cfg.gateway.port
    TOKEN = _cfg.gateway.token or ""
    DEFAULT_TIMEOUT = _cfg.gateway.default_timeout
    _ALLOWLISTS: dict[str, set[str]] = {}
    _CWD_ALLOWLISTS: dict[str, list[str]] = {}
    for bridge_name, bdef in _cfg.gateway.bridges.items():
        _ALLOWLISTS[bridge_name] = set(bdef.allowed_commands)
        _CWD_ALLOWLISTS[bridge_name] = [
            os.path.realpath(os.path.expanduser(p)) for p in bdef.allowed_cwd
        ]
    _AVATAR_ENABLED = _cfg.avatar.enabled
except Exception as e:
    import traceback
    sys.stderr.write(f"[gateway] WARNING: Failed to load config ({e}), using env-var fallback\n")
    traceback.print_exc(file=sys.stderr)
    _cfg = None
    HOST = os.environ.get("GATEWAY_HOST", "0.0.0.0")
    PORT = int(os.environ.get("GATEWAY_PORT", os.environ.get("CC_BRIDGE_PORT", "9842")))
    TOKEN = os.environ.get("GATEWAY_TOKEN", os.environ.get("CC_BRIDGE_TOKEN", ""))
    DEFAULT_TIMEOUT = 30
    # Standalone fallback: only claude-code bridge with "claude" command
    _ALLOWLISTS = {"claude-code": {"claude"}}
    _CWD_ALLOWLISTS = {}
    _AVATAR_ENABLED = False


_AVATAR_COOKIE = "avatar_key"


def avatar_key(token: str) -> str:
    """Derive the read-only key that unlocks the avatar page and SSE stream.

    Browsers can't send an Authorization header with EventSource, so the
    avatar uses its own key (in the URL once, then an HttpOnly cookie). It
    is derived from the gateway token so it is stable across restarts, yet
    leaking it (browser history) does not reveal the token itself.
    """
    return hmac.new(token.encode(), b"ciana-parrot avatar view", hashlib.sha256).hexdigest()[:32]


def validate_request(data: dict, allowlists: dict[str, set[str]]) -> tuple[bool, int, str]:
    """Validate a request against bridge allowlists.

    Returns (ok, http_status, error_message). If ok is True, status/message are unused.
    """
    bridge = data.get("bridge")
    if not bridge:
        return False, 400, "missing 'bridge' field"

    if bridge not in allowlists:
        return False, 403, f"unknown bridge: {bridge}"

    cmd = data.get("cmd", [])
    if not cmd:
        return False, 400, "missing cmd"
    if not isinstance(cmd, list) or not all(isinstance(a, str) for a in cmd):
        return False, 400, "cmd must be a list of strings"

    # cmd[0] must match an allowlist entry exactly. Matching only the
    # basename would let a caller run any executable it can place on the
    # host (e.g. <repo>/workspace/spogo, written from the container) just
    # by giving it an allowlisted name. Bare names resolve via the host
    # PATH; list a full path in allowed_commands to pin a binary.
    if cmd[0] not in allowlists[bridge]:
        return False, 403, f"command '{cmd[0]}' not allowed for bridge '{bridge}'"

    return True, 0, ""


def validate_cwd(cwd: str | None, bridge: str, cwd_allowlists: dict[str, list[str]]) -> tuple[bool, str]:
    """Validate that cwd is under an allowed directory for the bridge.

    Returns (ok, error_message). If ok is True, error_message is unused.
    """
    allowed_dirs = cwd_allowlists.get(bridge, [])

    if not cwd:
        # A bridge restricted by allowed_cwd must not fall back to the
        # gateway's own working directory (the repo checkout).
        if allowed_dirs:
            return False, f"cwd is required for bridge '{bridge}' (allowed_cwd is configured)"
        return True, ""

    if not isinstance(cwd, str):
        return False, "cwd must be a string"

    if not allowed_dirs:
        return False, f"cwd not allowed for bridge '{bridge}' (no allowed_cwd configured)"

    real_cwd = os.path.realpath(cwd)
    for allowed in allowed_dirs:
        if real_cwd == allowed or real_cwd.startswith(allowed + os.sep):
            if not os.path.isdir(real_cwd):
                return False, f"cwd '{cwd}' is not an existing directory"
            return True, ""

    return False, f"cwd '{cwd}' is not under any allowed directory for bridge '{bridge}'"


class GatewayHandler(BaseHTTPRequestHandler):

    def do_OPTIONS(self):
        """CORS preflight for avatar endpoints (browser needs this)."""
        if self.path.startswith("/avatar/"):
            self.send_response(204)
            self._cors_headers()
            self.end_headers()
        else:
            self._respond(404, {"error": "not found"})

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            self._respond(200, {
                "status": "ok",
                "bridges": list(_ALLOWLISTS.keys()),
                "avatar": _AVATAR_ENABLED,
            })
        elif path == "/avatar":
            self._serve_avatar_page()
        elif path == "/avatar/events":
            self._handle_avatar_sse()
        else:
            self._respond(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/avatar/emotion":
            self._handle_avatar_emotion()
            return
        if self.path != "/execute":
            self._respond(404, {"error": "not found"})
            return
        if not self._check_auth():
            return

        data = self._read_json()
        if data is None:
            return
        if not isinstance(data, dict):
            self._respond(400, {"error": "request body must be a JSON object"})
            return

        # Validate bridge + command against allowlists
        ok, status, error = validate_request(data, _ALLOWLISTS)
        if not ok:
            self._respond(status, {"error": error})
            return

        cmd = data["cmd"]
        bridge = data["bridge"]
        cwd = data.get("cwd")
        timeout = data.get("timeout", 0)

        # Validate cwd against per-bridge allowlist
        cwd_ok, cwd_error = validate_cwd(cwd, bridge, _CWD_ALLOWLISTS)
        if not cwd_ok:
            self._respond(403, {"error": cwd_error})
            return

        # Validate and clamp timeout
        if not isinstance(timeout, (int, float)):
            timeout = 0
        if timeout < 0:
            timeout = 0
        if timeout > MAX_TIMEOUT:
            timeout = MAX_TIMEOUT

        env = os.environ.copy()
        env.pop("CLAUDE_CODE", None)
        env.pop("CLAUDECODE", None)
        effective_cwd = cwd if cwd and os.path.isdir(cwd) else None
        # timeout=0 means "no limit" (None disables subprocess timeout)
        effective_timeout = None if timeout == 0 else timeout

        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, errors="replace",
                cwd=effective_cwd, timeout=effective_timeout, env=env,
            )
            self._respond(200, {
                "stdout": result.stdout,
                "stderr": result.stderr,
                "returncode": result.returncode,
            })
        except FileNotFoundError:
            self._respond(200, {
                "stdout": "",
                "stderr": f"Command '{cmd[0]}' not found on host. Install it first.",
                "returncode": 127,
            })
        except subprocess.TimeoutExpired:
            self._respond(200, {
                "stdout": "", "stderr": "Command timed out", "returncode": -1,
            })
        except Exception as e:
            self._respond(500, {"error": str(e)})

    # --- Avatar ---

    def _serve_avatar_page(self):
        """Serve static/avatar.html — the 3D parrot avatar page."""
        key = self._avatar_key_from_request()
        if key is None:
            return
        if not os.path.isfile(_AVATAR_HTML):
            self._respond(404, {"error": "avatar.html not found"})
            return
        with open(_AVATAR_HTML, "rb") as f:
            content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        # Same-origin EventSource requests to /avatar/events carry this.
        self.send_header(
            "Set-Cookie",
            f"{_AVATAR_COOKIE}={key}; Path=/avatar; HttpOnly; SameSite=Strict",
        )
        self.end_headers()
        self.wfile.write(content)

    def _handle_avatar_sse(self):
        """SSE endpoint: streams emotion events to avatar browser clients."""
        if not _AVATAR_ENABLED:
            self._respond(404, {"error": "avatar not enabled"})
            return
        # The stream carries thoughts derived from the conversation; without
        # a key any web page open in the user's browser could read it.
        if self._avatar_key_from_request() is None:
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self._cors_headers()
        self.end_headers()

        q: queue.Queue = queue.Queue()
        with _sse_lock:
            _sse_clients.append(q)
        sys.stderr.write(f"[gateway] Avatar SSE client connected ({len(_sse_clients)} total)\n")

        try:
            # Send initial idle event
            self.wfile.write(b'data: {"action":"idle","text":"Ciao! Sono qui \\ud83d\\udc4b"}\n\n')
            self.wfile.flush()

            while True:
                try:
                    event = q.get(timeout=30)
                    self.wfile.write(f"data: {event}\n\n".encode())
                    self.wfile.flush()
                except queue.Empty:
                    # Heartbeat keeps the connection alive
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with _sse_lock:
                if q in _sse_clients:
                    _sse_clients.remove(q)
            sys.stderr.write(f"[gateway] Avatar SSE client disconnected ({len(_sse_clients)} remaining)\n")

    def _handle_avatar_emotion(self):
        """Receive an emotion event from Docker and relay to all SSE clients."""
        if not _AVATAR_ENABLED:
            self._respond(404, {"error": "avatar not enabled"})
            return
        if not self._check_auth():
            return

        data = self._read_json()
        if data is None:
            return

        action = data.get("action", "idle")
        text = data.get("text", "")
        event_json = json.dumps({"action": action, "text": text}, ensure_ascii=False)

        with _sse_lock:
            dead = []
            for q in _sse_clients:
                try:
                    q.put_nowait(event_json)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                _sse_clients.remove(q)

        sys.stderr.write(f"[gateway] Avatar emotion: {action} — {text} (→ {len(_sse_clients)} clients)\n")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self._cors_headers()
        body = b'{"status":"ok"}'
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _cors_headers(self):
        """Add CORS headers for avatar browser access."""
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")

    # --- Helpers ---

    def _avatar_key_from_request(self) -> str | None:
        """Return the valid avatar key from ?key= or the cookie, else respond 401."""
        expected = avatar_key(TOKEN) if TOKEN else None
        candidates = parse_qs(urlsplit(self.path).query).get("key", [])
        try:
            morsel = SimpleCookie(self.headers.get("Cookie", "")).get(_AVATAR_COOKIE)
        except CookieError:
            morsel = None
        if morsel is not None:
            candidates.append(morsel.value)
        if expected:
            for candidate in candidates:
                if hmac.compare_digest(candidate.encode(), expected.encode()):
                    return expected
        self._respond(401, {"error": "avatar key required (open the URL printed by the gateway)"})
        return None

    def _check_auth(self) -> bool:
        auth = self.headers.get("Authorization", "")
        expected = f"Bearer {TOKEN}"
        if hmac.compare_digest(auth, expected):
            return True
        self._respond(401, {"error": "unauthorized"})
        return False

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length < 0 or length > MAX_CONTENT_LENGTH:
                self._respond(413, {"error": f"request body too large (max {MAX_CONTENT_LENGTH} bytes)"})
                return None
            return json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            self._respond(400, {"error": "invalid JSON"})
            return None

    def _respond(self, code: int, data: dict):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        sys.stderr.write(f"[gateway] {format % args}\n")


if __name__ == "__main__":
    # Require authentication token
    if not TOKEN:
        sys.stderr.write("[gateway] FATAL: GATEWAY_TOKEN is not set. "
                         "The gateway requires authentication to prevent unauthorized access.\n")
        sys.exit(1)

    print(f"Host gateway on {HOST}:{PORT}")
    print(f"Bridges: {', '.join(_ALLOWLISTS.keys()) or '(none)'}")
    print(f"Avatar SSE: {'enabled' if _AVATAR_ENABLED else 'disabled'}")
    print("Auth: enabled")
    server = ThreadingHTTPServer((HOST, PORT), GatewayHandler)
    server.daemon_threads = True

    stop = threading.Event()

    def _shutdown(signum, _frame):
        print("\nShutting down gateway...")
        stop.set()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    # Auto-open avatar in browser when enabled
    if _AVATAR_ENABLED:
        avatar_url = f"http://localhost:{PORT}/avatar?key={avatar_key(TOKEN)}"
        print(f"Avatar: {avatar_url}")
        webbrowser.open(avatar_url)

    stop.wait()
    server.shutdown()
    server.server_close()
    print("Gateway stopped.")
