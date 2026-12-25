"""Local per-request reasoning control for agent75. No prompt or response storage."""

import http.client, http.server, json, os, secrets, threading, time, tempfile
import socket
from pathlib import Path

MODES = ("client", "off", "low", "high", "xhigh")
STORE = Path(os.environ["LOCALAPPDATA"]) / "LLMBench"
CONFIG = STORE / "reasoning-mode.json"
LAST = STORE / "reasoning-last.json"
BACKEND = 19438
PATHS = ("/v1/chat/completions", "/chat/completions")


def write(path, obj):
    with tempfile.NamedTemporaryFile(
        dir=path.parent, delete=False, mode="w", encoding="utf8"
    ) as f:
        json.dump(obj, f)
    try:
        for i in range(8):
            try:
                os.replace(f.name, path)
                return
            except PermissionError:
                if i == 7:
                    raise
                time.sleep(0.025)
    finally:
        Path(f.name).unlink(missing_ok=True)


def get_mode():
    try:
        val = json.loads(CONFIG.read_text())["mode"]
        if val in MODES:
            return val
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "client"


def set_mode(mode):
    if mode not in MODES:
        raise ValueError()
    write(CONFIG, dict(mode=mode))


def prepare(obj, mode):
    if not isinstance(obj, dict):
        raise ValueError()
    if mode == "client":
        val = obj.get("reasoning_effort") or "low"
        if (
            obj.get("reasoning")
            or obj.get("chat_template_kwargs")
            or "reasoning_budget" in obj
        ):
            return "client"
        if val == "none":
            return "off"
        return val if val in MODES else "client"
    obj["reasoning_effort"] = "none" if mode == "off" else mode
    obj.pop("reasoning_budget", None)
    obj.pop("enable_thinking", None)
    for key in ("reasoning", "chat_template_kwargs"):
        data = obj.get(key)
        if isinstance(data, dict):
            for k in (
                "effort",
                "reasoning_effort",
                "enable_thinking",
                "enabled",
                "budget_tokens",
            ):
                data.pop(k, None)
            if not data:
                obj.pop(key)
    return mode


class Relay(http.server.BaseHTTPRequestHandler):
    timeout = 30

    def log_message(self, *args):
        pass

    def body(self):
        limit = 16 * 1024 * 1024
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            data = bytearray()
            while True:
                size = int(self.rfile.readline(128).split(b";")[0], 16)
                if size < 0 or len(data) + size > limit:
                    raise ValueError()
                if size == 0:
                    break
                data.extend(self.rfile.read(size))
                if self.rfile.read(2) != b"\r\n":
                    raise ValueError()
            return bytes(data)
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 <= size <= limit:
            raise ValueError()
        return self.rfile.read(size)

    def fail(self, status):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(
            json.dumps({"error": {"message": self.responses[status][0]}}).encode()
        )

    def forward(self):
        path = self.path.partition("?")[0].rstrip("/")
        auth = self.headers.get("Authorization", "")
        if path != "/health" and not secrets.compare_digest(
            auth.encode(), self.server.auth
        ):
            return self.fail(401)
        if not self.path.startswith("/") or self.path.startswith("//"):
            return self.fail(400)
        if path == "/_monitor/cancel" and self.command == "POST":
            with self.server.guard:
                streams = list(self.server.streams.items())
                for sock, flag in streams:
                    flag.set()
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(dict(cancelled=len(streams))).encode())
            return
        body = None
        mode = None
        headers = {
            "Authorization": auth,
            "Content-Type": self.headers.get("Content-Type", "application/json"),
            "Accept": self.headers.get("Accept", "*/*"),
        }
        if self.command == "POST":
            try:
                body = self.body()
                if path in PATHS:
                    obj = json.loads(body)
                    mode = prepare(obj, get_mode())
                    body = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()
            except (TypeError, ValueError, RecursionError):
                return self.fail(400)
        conn = http.client.HTTPConnection("127.0.0.1", self.server.backend, timeout=600)
        sent = False
        upstream = None
        cancelled = threading.Event()
        try:
            if mode:
                conn.connect()
                upstream = conn.sock
                with self.server.guard:
                    self.server.streams[upstream] = cancelled
            conn.request(self.command, self.path, body, headers)
            with conn.getresponse() as response:
                if mode and response.status == 200:
                    try:
                        write(
                            LAST,
                            dict(
                                mode=mode, pid=self.server.engine, at=int(time.time())
                            ),
                        )
                    except OSError:
                        pass
                self.send_response(response.status)
                sent = True
                if mode:
                    self.send_header("X-LLM-Mode", mode)
                for h in (
                    "Content-Type",
                    "Content-Length",
                    "Cache-Control",
                    "Retry-After",
                ):
                    if response.getheader(h) is not None:
                        self.send_header(h, response.getheader(h))
                self.send_header("Connection", "close")
                self.end_headers()
                while not cancelled.is_set():
                    block = response.read1(65536)
                    if not block:
                        break
                    self.wfile.write(block)
        except (OSError, http.client.HTTPException):
            if not sent:
                self.fail(409 if cancelled.is_set() else 502)
        finally:
            if upstream is not None:
                with self.server.guard:
                    self.server.streams.pop(upstream, None)
            conn.close()

    do_GET = do_POST = forward


def start(key, pid, port=19436, backend=BACKEND):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), Relay)
    srv.backend = backend
    srv.auth = ("Bearer " + key).encode()
    srv.engine = pid
    srv.guard = threading.Lock()
    srv.streams = {}
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
