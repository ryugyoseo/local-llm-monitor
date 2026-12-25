import sys, os, json, re, time, ctypes as C, subprocess, webbrowser, math
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as HTTPServer
import threading

lock = threading.Lock()
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
import psutil

HOME = Path(__file__).resolve().parent
sys.path.insert(0, str(HOME))
from usage_history import History
import reasoning
from urllib.parse import parse_qs, urlsplit

ROOT = HOME.parent
PORT = 19437
URL = f"http://127.0.0.1:{PORT}"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


http = build_opener(ProxyHandler({}), NoRedirect())


# Only the collector reads this fixed set of configuration files.
_json_cache = {}


def read(path):
    st = path.stat()
    stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    cached = _json_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    _json_cache[path] = (stamp, value)
    return value


def metrics():
    key = (
        (Path(os.environ["LOCALAPPDATA"]) / "LLMBench/agent75.key").read_text().strip()
    )
    req = Request(
        "http://127.0.0.1:19436/metrics", headers={"Authorization": "Bearer " + key}
    )
    with http.open(req, timeout=0.8) as f:
        data = f.read(262144).decode()
    return {
        k: float(v)
        for k, v in re.findall(r"^llamacpp:(\w+)\s+([0-9.eE+-]+)", data, re.M)
        if math.isfinite(float(v))
    }


class Gpu:
    def __init__(self):
        self.lib = C.WinDLL(str(Path(os.environ["SystemRoot"]) / "System32/nvml.dll"))
        self.dev = C.c_void_p()
        if self.lib.nvmlInit_v2() or self.lib.nvmlDeviceGetHandleByIndex_v2(
            0, C.byref(self.dev)
        ):
            raise OSError()

    def get(self):
        g = self.lib
        d = self.dev
        u = (C.c_uint * 2)()
        m = (C.c_ulonglong * 3)()
        power = C.c_uint()
        temp = C.c_uint()
        r = {}
        if not g.nvmlDeviceGetUtilizationRates(d, C.byref(u)):
            r["gpu"] = u[0]
        if not g.nvmlDeviceGetMemoryInfo(d, C.byref(m)):
            r.update(vram=m[2] / 2**30, vmax=m[0] / 2**30)
        if not g.nvmlDeviceGetPowerUsage(d, C.byref(power)):
            r["watts"] = power.value / 1000
        if not g.nvmlDeviceGetTemperature(d, 0, C.byref(temp)):
            r["temp"] = temp.value
        return r


try:
    gpu = Gpu()
except Exception:
    gpu = None


class Tail:
    def __init__(self):
        self.offset = 0
        self.reset()

    def reset(self):
        self.rows = []
        self.current = None
        self.total = 0
        self.inp = 0
        self.out = 0

    def update(self, path):
        size = path.stat().st_size
        if size == self.offset:
            return
        if size < self.offset:
            self.offset = 0
            self.reset()
        with path.open("rb") as f:
            f.seek(self.offset)
            for raw in f:
                if not raw.endswith(b"\n"):
                    break
                self.offset += len(raw)
                line = raw.decode("utf8", "replace")
                if "ggml_cuda_init: found" in line:
                    self.reset()
                if "all slots are idle" in line:
                    self.current = None
                    continue
                m = re.search(r"task (\d+) \|\s+(.+)", line)
                if not m:
                    continue
                task, msg = m.groups()
                if msg.startswith("new prompt,"):
                    vals = re.search(r"n_ctx_slot = (\d+).*task.n_tokens = (\d+)", msg)
                    if vals:
                        self.current = dict(
                            id=int(task),
                            ctx=int(vals[1]),
                            tokens=int(vals[2]),
                            generated=0,
                            rate=None,
                        )
                r = self.current
                if not r or int(task) != r["id"]:
                    continue
                stream = re.search(r"n_gen =\s*(\d+).*tg_3s =\s*([0-9.]+)", msg)
                if stream:
                    r.update(generated=int(stream[1]), rate=float(stream[2]))
                timing = re.search(
                    r"^(prompt eval|eval|total) time =\s*([0-9.]+) ms /\s*(\d+) tokens",
                    msg,
                )
                if timing:
                    typ, ms, num = timing.groups()
                    num = int(num)
                    if typ == "prompt eval":
                        r["processed"] = num
                    elif typ == "eval":
                        rate = re.search(r"([0-9.]+) tokens per second", msg)
                        r.update(generated=num, rate=float(rate[1]) if rate else None)
                    else:
                        r["duration"] = float(ms) / 1000
                        self.rows = [r] + self.rows[:19]
                        self.current = None
                        self.inp += r.get("processed", 0)
                        self.out += r["generated"]
                        self.total += 1


class Monitor:
    def __init__(self):
        self.pid = None
        self.tail = Tail()
        self.proc = None
        self._disk_prev = None
        self._disk_time = None
        self._metrics = {}
        self._next_metrics = 0

    def _disk_rates(self):
        try:
            c = psutil.disk_io_counters()
        except Exception:
            return dict(ssd_read=0.0, ssd_write=0.0)
        now = time.time()
        out = dict(ssd_read=0.0, ssd_write=0.0)
        if self._disk_prev is not None:
            dt = now - self._disk_time
            if dt > 0:
                out["ssd_read"] = max(0.0, (c.read_bytes - self._disk_prev[0]) / dt / 2**20)
                out["ssd_write"] = max(0.0, (c.write_bytes - self._disk_prev[1]) / dt / 2**20)
        self._disk_prev = (c.read_bytes, c.write_bytes)
        self._disk_time = now
        return out

    def snapshot(self, visible=True):
        mem = psutil.virtual_memory()
        result = dict(
            cpu=psutil.cpu_percent(),
            coreUsage=psutil.cpu_percent(percpu=True),
            ram=(mem.total - mem.available) / 2**30,
            rmax=mem.total / 2**30,
            online=False,
            at=time.time(),
        )
        if gpu:
            result.update(gpu.get())
        result.update(self._disk_rates())
        try:
            info = read(ROOT / "agent75/service.json")
        except FileNotFoundError:
            return result
        profile = info.get("profile", "")
        result.update(stage=info.get("stage"), profile=profile)
        if info.get("stage") != "serving" or not re.fullmatch(
            "(?:[EF]75(?:-16K|-32K)?|E75-64K)", profile
        ):
            return result
        pid, started, args = read(ROOT / "owner.json")
        if pid != info.get("pid") or not psutil.pid_exists(pid):
            return result
        if self.pid != pid:
            p = psutil.Process(pid)
            if p.create_time() != started or p.name().lower() != "llama-server.exe":
                return result
            self.pid = pid
            self.proc = p
            self.tail = Tail()
            self._metrics = {}
            self._next_metrics = 0
            p.cpu_percent()
        if not self.proc.is_running():
            return result
        try:
            result['allowedCpus'] = self.proc.cpu_affinity()
        except (psutil.Error, OSError):
            result['allowedCpus'] = None
        t = self.tail
        before = t.total
        t.update(ROOT / "logs" / ("live-" + profile + ".log"))
        now = time.monotonic()
        # Follow the log every second. Refresh counters immediately on work.
        if visible and "--metrics" in args:
            if (t.current or t.total != before or now >= self._next_metrics
                    or self._metrics.get("requests_processing")
                    or self._metrics.get("requests_deferred")):
                try:
                    self._metrics = metrics()
                except Exception:
                    self._metrics = {}
                self._next_metrics = now + (5 if self._metrics else 1)
            m = self._metrics
        else:
            self._next_metrics = 0
            m = {}
        result.update(
            online=True,
            mode_control=info.get("mode_control", False),
            pid=pid,
            session=int(started),
            metrics=bool(m),
            threads=int(args[args.index("-t") + 1]),
            ctx=int(args[args.index("-c") + 1]),
            mtp="draft-mtp" in args,
            effort=args[args.index("--reasoning-effort") + 1],
            llmcpu=round(self.proc.cpu_percent() / psutil.cpu_count(), 1),
            rows=t.rows,
            current=t.current.copy() if t.current else None,
            done=t.total,
            active=m.get("requests_processing", int(bool(t.current))),
            queue=m.get("requests_deferred"),
            inp=m.get("prompt_tokens_total", t.inp),
            out=m.get("tokens_predicted_total", t.out),
            avg=m.get("predicted_tokens_seconds"),
            draft=m.get("spec_decode_num_draft_tokens_total"),
            accepted=m.get("spec_decode_num_accepted_tokens_total"),
        )
        if result["mode_control"]:
            try:
                previous = read(reasoning.LAST)
                if (
                    previous.get("pid") == pid
                    and previous.get("mode") in reasoning.MODES
                ):
                    result["last_mode"] = previous["mode"]
            except (OSError, ValueError):
                pass
        if visible:
            try:
                result["previous"] = read(HOME / "previous.json")
            except FileNotFoundError:
                result["previous"] = None
        return result


monitor = Monitor()


def collect(server):
    while True:
        start = time.monotonic()
        try:
            sample = monitor.snapshot(start - server.last_data < 5)
        except Exception:
            sample = dict(online=False, stage="error")
        with lock:
            server.data = sample
            try:
                server.history.add(sample)
                if not sample.get("online") or start - server.history.saved >= 15:
                    server.history.flush()
                server.storage_error = False
            except Exception:
                server.storage_error = True
        time.sleep(max(0.05, 1 - time.monotonic() + start))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if (
            self.path not in ("/mode", "/cancel")
            or self.headers.get("Host") != f"127.0.0.1:{PORT}"
            or self.headers.get("Origin") != URL
            or self.headers.get("X-LLM-Monitor") != "1"
            or self.headers.get_content_type() != "application/json"
        ):
            return self.send_error(403)
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 < n <= 100:
                return self.send_error(400)
            obj = json.loads(self.rfile.read(n))
            if self.path == "/cancel":
                if not self.server.data.get("mode_control"):
                    return self.send_error(409)
                key = (reasoning.STORE / "agent75.key").read_text().strip()
                req = Request(
                    "http://127.0.0.1:19436/_monitor/cancel",
                    b"{}",
                    headers={"Authorization": "Bearer " + key},
                )
                with http.open(req, timeout=3) as response:
                    data = response.read(256)
            else:
                reasoning.set_mode(obj["mode"])
                data = json.dumps({"mode": reasoning.get_mode()}).encode()
        except (KeyError, ValueError, TypeError):
            return self.send_error(400)
        except OSError:
            return self.send_error(503)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if (
            self.headers.get("Host") != f"127.0.0.1:{PORT}"
            or self.headers.get("Sec-Fetch-Site") == "cross-site"
        ):
            return self.send_error(403)
        url = urlsplit(self.path)
        if self.path == "/":
            data = (HOME / "index.html").read_bytes()
            mime = "text/html"
        elif self.path == "/data":
            self.server.last_data = time.monotonic()
            with lock:
                data = json.dumps(
                    self.server.data | {"selection": reasoning.get_mode()},
                    allow_nan=False,
                ).encode()
                mime = "application/json"
        elif url.path in ("/history", "/history.csv"):
            params = parse_qs(url.query)
            args = [params.get(k, ["all"])[0] for k in ("period", "scope", "profile")]
            csv = url.path.endswith(".csv")
            try:
                with lock:
                    if self.server.storage_error:
                        return self.send_error(503)
                    result = self.server.history.query(*args, export=csv)
                data = result if csv else json.dumps(result).encode()
                mime = "text/csv" if csv else "application/json"
            except KeyError:
                return self.send_error(400)
            except Exception:
                return self.send_error(503)
        elif self.path == "/identity":
            data = b"local-llm-dashboard-v1"
            mime = "text/plain"
        else:
            return self.send_error(404)
        self.server.seen = time.monotonic()
        self.send_response(200)
        if url.path == "/history.csv":
            self.send_header(
                "Content-Disposition", 'attachment; filename="llm-usage.csv"'
            )
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def show():
    if "--serve" in sys.argv:
        return
    edge = (
        Path(os.environ["ProgramFiles(x86)"]) / "Microsoft/Edge/Application/msedge.exe"
    )
    if edge.exists():
        subprocess.Popen([str(edge), "--app=" + URL, "--window-size=1180,850"])
    else:
        webbrowser.open(URL)


def _restart_manual_dashboard():
    # A manual shortcut reopens this app. Automatic server starts reuse it.
    for listener in psutil.net_connections(kind="tcp4"):
        if (listener.status != psutil.CONN_LISTEN or not listener.pid
                or listener.laddr != ("127.0.0.1", PORT)):
            continue
        try:
            proc = psutil.Process(listener.pid)
            args = proc.cmdline()
            if (len(args) < 2 or proc.name().lower() not in ("pythonw.exe", "python.exe")
                    or Path(args[1]).resolve() != Path(__file__).resolve()):
                continue
            with http.open(URL + "/identity", timeout=2) as r:
                if r.read(64) != b"local-llm-dashboard-v1":
                    continue
            with http.open(URL + "/history?period=hour", timeout=3) as r:
                r.read()
            proc.terminate()
            proc.wait(5)
        except (OSError, psutil.Error):
            pass


def main():
    if "--serve" not in sys.argv:
        _restart_manual_dashboard()
    try:
        HTTPServer.allow_reuse_address = False
        server = HTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        with http.open(URL + "/identity", timeout=3) as r:
            if r.read(64) != b"local-llm-dashboard-v1":
                raise RuntimeError("Port occupied")
        show()
        return
    server.seen = server.last_data = time.monotonic()
    server.history = History(
        Path(os.environ["LOCALAPPDATA"]) / "LLMBench/usage.sqlite3"
    )
    server.storage_error = False
    server.data = {}
    threading.Thread(target=collect, args=(server,), daemon=True).start()
    server.timeout = 2
    show()
    while time.monotonic() - server.seen < 180 or server.data.get("online"):
        server.handle_request()
    with lock:
        server.history.flush()
    server.server_close()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        if "--serve" in sys.argv:
            raise
        C.windll.user32.MessageBoxW(None, str(e), "LLM Monitor", 16)
