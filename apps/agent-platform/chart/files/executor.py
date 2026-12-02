#!/usr/bin/env python3
"""
Sandbox executor: the ONLY thing running inside each agent sandbox (Kata/Firecracker microVM
or runc container). It executes code the agent asked for and returns the result.

It holds no credentials, has no network egress (NetworkPolicy), and only the agent
controller may call it. Everything it runs is treated as hostile; the isolation comes from
the runtime (microVM), not from this program.

  POST /exec   {"language": "python"|"bash", "code": "...", "timeoutSeconds": 30}
            -> {"exitCode": 0, "stdout": "...", "stderr": "...", "durationMs": 12, "truncated": false}
  GET  /healthz
  GET  /info    kernel + runtime facts (handy for showing microVM vs container isolation)
"""
import json
import os
import platform
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("EXECUTOR_PORT", "8888"))
WORKDIR = os.environ.get("WORKDIR", "/workspace")
MAX_OUTPUT = int(os.environ.get("MAX_OUTPUT_BYTES", "32768"))
MAX_TIMEOUT = int(os.environ.get("MAX_TIMEOUT_SECONDS", "120"))
MAX_CODE = 64 * 1024
SLOTS = threading.BoundedSemaphore(int(os.environ.get("MAX_CONCURRENT_EXECS", "2")))
COUNTER = {"n": 0}
LOCK = threading.Lock()


def _cut(b):
    b = b or b""
    return b[:MAX_OUTPUT].decode("utf-8", "replace"), len(b) > MAX_OUTPUT


def run(language, code, timeout):
    with LOCK:
        COUNTER["n"] += 1
        n = COUNTER["n"]
    if language == "python":
        path = os.path.join(WORKDIR, f"step_{n}.py")
        with open(path, "w") as f:
            f.write(code)
        cmd = ["python3", path]
    elif language == "bash":
        cmd = ["bash", "-c", code]
    else:
        return {"exitCode": 2, "stdout": "", "stderr": f"unsupported language {language!r}",
                "durationMs": 0, "truncated": False}
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": WORKDIR, "LANG": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": "/tmp"}
    t0 = time.monotonic()
    try:
        p = subprocess.run(cmd, cwd=WORKDIR, env=env, capture_output=True, timeout=timeout)
        out, t1 = _cut(p.stdout)
        err, t2 = _cut(p.stderr)
        code_ = p.returncode
    except subprocess.TimeoutExpired as e:
        out, t1 = _cut(e.stdout)
        err, t2 = _cut(e.stderr)
        err += f"\n[executor] killed after {timeout}s timeout"
        code_ = 124
    return {"exitCode": code_, "stdout": out, "stderr": err,
            "durationMs": int((time.monotonic() - t0) * 1000), "truncated": t1 or t2}


def info():
    def read(p):
        try:
            return open(p).read().strip()
        except OSError:
            return None
    return {"kernel": platform.release(), "machine": platform.machine(),
            "cpus": os.cpu_count(), "memTotal": (read("/proc/meminfo") or "").split("\n")[0],
            "hostname": platform.node(), "uid": os.getuid(),
            "dmesgHint": "inside Kata the kernel above is the GUEST kernel, not the node's"}


class Handler(BaseHTTPRequestHandler):
    server_version = "sandbox-executor/1"

    def log_message(self, fmt, *args):  # one JSON line per request, no bodies (could hold secrets)
        print(json.dumps({"path": self.path, "status": args[1] if len(args) > 1 else "",
                          "ts": time.time()}), flush=True)

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            return self._send(200, {"ok": True})
        if self.path == "/info":
            return self._send(200, info())
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/exec":
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_CODE + 1024:
            return self._send(413, {"error": "body too large or empty"})
        try:
            req = json.loads(self.rfile.read(length))
            language, code = req["language"], req["code"]
            timeout = max(1, min(int(req.get("timeoutSeconds", 30)), MAX_TIMEOUT))
        except (ValueError, KeyError, TypeError) as e:
            return self._send(400, {"error": f"bad request: {e}"})
        if not SLOTS.acquire(timeout=5):
            return self._send(429, {"error": "executor busy"})
        try:
            self._send(200, run(language, code, timeout))
        finally:
            SLOTS.release()


if __name__ == "__main__":
    os.makedirs(WORKDIR, exist_ok=True)
    print(json.dumps({"msg": "executor listening", "port": PORT, **info()}), flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
