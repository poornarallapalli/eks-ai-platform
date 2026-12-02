#!/usr/bin/env python3
"""
AgentRun controller: on-demand AI agents, each in its own disposable sandbox.

    kubectl apply -f - <<EOF
    apiVersion: agents.lab.io/v1alpha1
    kind: AgentRun
    metadata: { generateName: run- }
    spec: { task: "How many primes are below 1,000,000? Compute it.", runtime: kata-fc }
    EOF

For every AgentRun this controller:
  1. Pending       queue it (per-controller concurrency limit = admission control)
  2. Provisioning  claim a pre-booted sandbox from the warm pool of the chosen runtime
                   (agent-sandbox SandboxClaim, with a hard expiry as a safety net)
  3. Running       run the agent loop: the MODEL (via the LLM gateway, tenant key "agents")
                   decides, the SANDBOX executes. The brain is outside, the hands are inside:
                   the sandbox never holds the model key or any credential.
  4. Succeeded / Failed   record result + timings, destroy the sandbox (never reused)
  5. TTL           delete the AgentRun after ttlSecondsAfterFinished

Reliability properties
  - Level-triggered reconcile: desired state lives in the AgentRun, not in memory, so a crash
    or failover resumes work (the transcript is checkpointed in .status after every step).
  - Leader election (coordination.k8s.io Lease): run 2 replicas, exactly one acts.
  - Idempotent: deterministic claim names; "already exists" is success.
  - Garbage collection of orphaned claims; claims also self-expire (shutdownTime).
  - Prometheus metrics for SLOs: sandbox ready latency, run outcomes, durations, gateway errors.

Standard library only (urllib against the Kubernetes and gateway APIs).
"""
import datetime as dt
import json
import os
import random
import ssl
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ------------------------------------------------------------------ configuration
NS = os.environ.get("POD_NAMESPACE", "agents")
SANDBOX_NS = os.environ.get("SANDBOX_NAMESPACE", "agent-sandboxes")
POD = os.environ.get("POD_NAME", f"local-{os.getpid()}")
GATEWAY = os.environ.get("GATEWAY_URL", "http://litellm.llm-gateway.svc.cluster.local:4000/v1").rstrip("/")
GATEWAY_KEY = os.environ.get("GATEWAY_KEY", "")
WARM_POOLS = json.loads(os.environ.get("WARM_POOLS", '{"kata-fc": "agent-exec-kata-fc", "runc": "agent-exec-runc"}'))
MAX_ACTIVE = int(os.environ.get("MAX_ACTIVE_RUNS", "4"))
EXEC_PORT = int(os.environ.get("EXECUTOR_PORT", "8888"))
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9090"))
INTERVAL = float(os.environ.get("RECONCILE_INTERVAL_SECONDS", "2"))
LEASE_NAME = os.environ.get("LEASE_NAME", "agent-controller")
LEASE_SECONDS = int(os.environ.get("LEASE_SECONDS", "15"))
K8S = os.environ.get("K8S_API", "https://kubernetes.default.svc")
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
GROUP, VERSION, PLURAL = "agents.lab.io", "v1alpha1", "agentruns"
CLAIMS = "/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{ns}/sandboxclaims"
RUN_LABEL = "agents.lab.io/run"
TERMINAL = ("Succeeded", "Failed")
MAX_TOOL_OUTPUT = 3000

SYSTEM_PROMPT = (
    "You are an autonomous software agent working inside an isolated Linux sandbox "
    "(Python 3.12, bash, no internet access, no credentials). Solve the user's task step by step. "
    "When computation, data processing or verification helps, call a tool: run_python(code) or "
    "run_shell(command). Call at most one tool per reply and wait for its result. Print the values "
    "you need to see. When you are done, reply with the final answer in plain text and no tool call."
)
TOOLS = [
    {"type": "function", "function": {
        "name": "run_python", "description": "Run a Python 3 program in the sandbox; returns stdout, stderr, exit code.",
        "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}},
    {"type": "function", "function": {
        "name": "run_shell", "description": "Run a bash command in the sandbox; returns stdout, stderr, exit code.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
]


def log(**kw):
    print(json.dumps({"ts": now_iso(), **kw}, default=str), flush=True)


def now():
    return dt.datetime.now(dt.timezone.utc)


def now_iso(t=None):
    return (t or now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc) if s else None


# ------------------------------------------------------------------ metrics (Prometheus text format)
class Metrics:
    BUCKETS = (0.1, 0.25, 0.5, 1, 2, 3, 5, 10, 20, 30, 60, 120, 300, 600)

    def __init__(self):
        self.lock = threading.Lock()
        self.counters = {}
        self.hists = {}
        self.gauges = {}

    def inc(self, name, value=1, **labels):
        k = (name, tuple(sorted(labels.items())))
        with self.lock:
            self.counters[k] = self.counters.get(k, 0) + value

    def set(self, name, value, **labels):
        with self.lock:
            self.gauges[(name, tuple(sorted(labels.items())))] = value

    def observe(self, name, value, **labels):
        k = (name, tuple(sorted(labels.items())))
        with self.lock:
            h = self.hists.setdefault(k, {"b": [0] * len(self.BUCKETS), "sum": 0.0, "count": 0})
            for i, b in enumerate(self.BUCKETS):
                if value <= b:
                    h["b"][i] += 1
            h["sum"] += value
            h["count"] += 1

    @staticmethod
    def _l(labels, extra=None):
        items = list(labels) + (extra or [])
        return "{" + ",".join(f'{k}="{v}"' for k, v in items) + "}" if items else ""

    def render(self):
        out = []
        with self.lock:
            for (n, l), v in sorted(self.counters.items()):
                out.append(f"{n}{self._l(l)} {v}")
            for (n, l), v in sorted(self.gauges.items()):
                out.append(f"{n}{self._l(l)} {v}")
            for (n, l), h in sorted(self.hists.items()):
                for b, c in zip(self.BUCKETS, h["b"]):
                    out.append(f"{n}_bucket{self._l(l, [('le', b)])} {c}")
                out.append(f"{n}_bucket{self._l(l, [('le', '+Inf')])} {h['count']}")
                out.append(f"{n}_sum{self._l(l)} {h['sum']}")
                out.append(f"{n}_count{self._l(l)} {h['count']}")
        return "\n".join(out) + "\n"


M = Metrics()


# ------------------------------------------------------------------ HTTP helpers
def http(method, url, body=None, headers=None, timeout=30, context=None, content_type="application/json"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=dict(headers or {}))
    if data is not None:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {}), dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = {"raw": raw.decode(errors="replace")[:500]}
        return e.code, obj, dict(e.headers or {})


class Kube:
    def __init__(self):
        cafile = os.environ.get("K8S_CA", f"{SA_DIR}/ca.crt")
        self.ctx = ssl.create_default_context(cafile=cafile) if K8S.startswith("https") else None
        self.token_file = os.environ.get("K8S_TOKEN_FILE", f"{SA_DIR}/token")

    def req(self, method, path, body=None, content_type="application/json"):
        token = open(self.token_file).read().strip()   # re-read: projected tokens rotate
        code, obj, _ = http(method, K8S + path, body, {"Authorization": f"Bearer {token}"},
                            context=self.ctx, content_type=content_type)
        return code, obj

    def runs_path(self, name=""):
        p = f"/apis/{GROUP}/{VERSION}/namespaces/{NS}/{PLURAL}"
        return f"{p}/{name}" if name else p

    def patch_status(self, name, status):
        code, obj = self.req("PATCH", self.runs_path(name) + "/status", {"status": status},
                             "application/merge-patch+json")
        if code != 200:
            raise RuntimeError(f"patch status {name}: HTTP {code} {obj}")
        return obj


KUBE = None


# ------------------------------------------------------------------ leader election
class Leader(threading.Thread):
    """coordination.k8s.io/v1 Lease; optimistic concurrency via resourceVersion."""

    def __init__(self):
        super().__init__(daemon=True)
        self.is_leader = threading.Event()
        self.path = f"/apis/coordination.k8s.io/v1/namespaces/{NS}/leases/{LEASE_NAME}"

    def _lease(self, rv=None):
        spec = {"holderIdentity": POD, "leaseDurationSeconds": LEASE_SECONDS,
                "renewTime": now().strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
        meta = {"name": LEASE_NAME, "namespace": NS}
        if rv:
            meta["resourceVersion"] = rv
        return {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "metadata": meta, "spec": spec}

    def step(self):
        code, lease = KUBE.req("GET", self.path)
        if code == 404:
            code, _ = KUBE.req("POST", self.path.rsplit("/", 1)[0], self._lease())
            return code == 201
        if code != 200:
            return False
        spec = lease.get("spec", {})
        holder = spec.get("holderIdentity")
        renew = spec.get("renewTime")
        expired = True
        if renew:
            t = dt.datetime.strptime(renew[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
            expired = (now() - t).total_seconds() > spec.get("leaseDurationSeconds", LEASE_SECONDS)
        if holder == POD or expired:
            code, _ = KUBE.req("PUT", self.path, self._lease(lease["metadata"]["resourceVersion"]))
            return code == 200
        return False

    def run(self):
        while True:
            try:
                leading = self.step()
            except Exception as e:  # noqa: BLE001
                log(level="warn", msg="leader election error", error=str(e))
                leading = False
            if leading and not self.is_leader.is_set():
                log(msg="became leader", pod=POD)
            if not leading and self.is_leader.is_set():
                log(level="warn", msg="lost leadership", pod=POD)
            (self.is_leader.set if leading else self.is_leader.clear)()
            M.set("agent_controller_is_leader", 1 if leading else 0)
            time.sleep(LEASE_SECONDS / 3)


LEADER = None


# ------------------------------------------------------------------ the agent loop (one thread per run)
class GatewayError(Exception):
    pass


def call_model(model, messages, deadline):
    body = {"model": model, "messages": messages, "tools": TOOLS, "tool_choice": "auto",
            "parallel_tool_calls": False, "temperature": 0, "max_tokens": 1024}
    attempt = 0
    while True:
        attempt += 1
        t0 = time.monotonic()
        code, obj, headers = http("POST", f"{GATEWAY}/chat/completions", body,
                                  {"Authorization": f"Bearer {GATEWAY_KEY}"}, timeout=300)
        M.observe("agent_model_call_seconds", time.monotonic() - t0)
        if code == 200:
            return obj
        M.inc("agent_gateway_errors_total", code=code)
        retryable = code in (429, 500, 502, 503, 504)
        if not retryable or attempt >= 6:
            raise GatewayError(f"gateway HTTP {code}: {str(obj)[:300]}")
        # rate limited or overloaded: honour Retry-After, else exponential backoff with jitter
        wait = float(headers.get("Retry-After") or headers.get("retry-after") or min(30, 2 ** attempt))
        wait = wait + random.uniform(0, 1)
        if time.time() + wait > deadline:
            raise GatewayError(f"gateway HTTP {code}, no time left to retry")
        log(msg="gateway retry", code=code, wait=round(wait, 1))
        time.sleep(wait)


def extract_tool_call(msg):
    """OpenAI tool_calls, or Llama's raw JSON in content as a fallback."""
    calls = msg.get("tool_calls") or []
    if calls:
        c = calls[0]
        fn = c.get("function", {})
        args = fn.get("arguments") or "{}"
        try:
            args = json.loads(args) if isinstance(args, str) else args
        except ValueError:
            args = {"code": args}
        return {"id": c.get("id") or f"call_{random.randrange(1 << 30)}", "name": fn.get("name"), "args": args}
    content = (msg.get("content") or "").strip().replace("<|python_tag|>", "").strip()
    if content.startswith("{") and '"name"' in content:
        try:
            j = json.loads(content)
            if j.get("name") in ("run_python", "run_shell"):
                return {"id": f"call_{random.randrange(1 << 30)}", "name": j["name"],
                        "args": j.get("parameters") or j.get("arguments") or {}}
        except ValueError:
            pass
    return None


def sandbox_exec(ip, tool, args, timeout):
    if tool == "run_python":
        req = {"language": "python", "code": str(args.get("code", ""))}
    elif tool == "run_shell":
        req = {"language": "bash", "code": str(args.get("command", ""))}
    else:
        return {"exitCode": 2, "stdout": "", "stderr": f"unknown tool {tool}", "durationMs": 0}
    req["timeoutSeconds"] = max(1, min(60, int(timeout)))
    code, obj, _ = http("POST", f"http://{ip}:{EXEC_PORT}/exec", req, timeout=req["timeoutSeconds"] + 15)
    if code != 200:
        return {"exitCode": 1, "stdout": "", "stderr": f"executor HTTP {code}: {str(obj)[:300]}", "durationMs": 0}
    return obj


def clip(s, n=MAX_TOOL_OUTPUT):
    s = s or ""
    return s if len(s) <= n else s[:n] + f"\n...[{len(s) - n} more chars truncated]"


def agent_loop(run):
    name = run["metadata"]["name"]
    spec, st = run["spec"], run.get("status", {})
    deadline = parse_ts(st["startedAt"]).timestamp() + spec.get("timeoutSeconds", 300)
    ip = st["sandbox"]["ip"]
    messages = st.get("messages") or [{"role": "system", "content": SYSTEM_PROMPT},
                                      {"role": "user", "content": spec["task"]}]
    steps = st.get("steps") or []
    if st.get("messages"):
        log(msg="resuming run from checkpoint", run=name, steps=len(steps))
    model = spec.get("model", "llama-3.1-8b")

    while len(steps) < spec.get("maxSteps", 8):
        if not LEADER.is_leader.is_set():
            log(level="warn", msg="not leader any more; leaving run for the new leader", run=name)
            return None
        if time.time() > deadline:
            return ("Failed", "Timeout", "run exceeded timeoutSeconds", None)
        t0 = time.monotonic()
        resp = call_model(model, messages, deadline)
        llm_s = round(time.monotonic() - t0, 2)
        msg = resp["choices"][0]["message"]
        call = extract_tool_call(msg)
        if not call:
            return ("Succeeded", "Completed", "agent finished", (msg.get("content") or "").strip())
        result = sandbox_exec(ip, call["name"], call["args"], deadline - time.time())
        M.inc("agent_tool_calls_total", tool=call["name"], exit=("0" if result.get("exitCode") == 0 else "nonzero"))
        payload = json.dumps({"exitCode": result.get("exitCode"), "stdout": clip(result.get("stdout")),
                              "stderr": clip(result.get("stderr"), 1500)})
        messages += [
            {"role": "assistant", "content": "", "tool_calls": [{"id": call["id"], "type": "function",
             "function": {"name": call["name"], "arguments": json.dumps(call["args"])}}]},
            {"role": "tool", "tool_call_id": call["id"], "content": payload},
        ]
        code = call["args"].get("code") or call["args"].get("command") or ""
        steps.append({"step": len(steps) + 1, "tool": call["name"], "input": clip(code, 2000),
                      "exitCode": result.get("exitCode"), "output": clip(result.get("stdout"), 1500),
                      "error": clip(result.get("stderr"), 800), "modelSeconds": llm_s,
                      "execMs": result.get("durationMs")})
        KUBE.patch_status(name, {"steps": steps, "stepCount": len(steps), "messages": messages,
                                 "message": f"step {len(steps)}: {call['name']} -> exit {result.get('exitCode')}"})
    return ("Failed", "MaxSteps", f"no final answer after {len(steps)} steps", None)


# ------------------------------------------------------------------ reconciler
class Controller:
    def __init__(self):
        self.workers = {}
        self.lock = threading.Lock()

    def active(self):
        with self.lock:
            self.workers = {k: t for k, t in self.workers.items() if t.is_alive()}
            return len(self.workers)

    def finish(self, run, phase, reason, message, result=None):
        name = run["metadata"]["name"]
        st = run.get("status", {})
        end = now()
        started = parse_ts(st.get("startedAt")) or end
        timings = dict(st.get("timings") or {})
        timings["totalSeconds"] = round((end - started).total_seconds(), 2)
        status = {"phase": phase, "reason": reason, "message": message, "finishedAt": now_iso(end),
                  "timings": timings}
        if result is not None:
            status["result"] = result
        KUBE.patch_status(name, status)
        self.delete_claim(name)
        runtime = run["spec"].get("runtime", "kata-fc")
        M.inc("agent_runs_total", result=phase.lower(), reason=reason, runtime=runtime)
        M.observe("agent_run_duration_seconds", timings["totalSeconds"], runtime=runtime)
        log(msg="run finished", run=name, phase=phase, reason=reason, seconds=timings["totalSeconds"])

    def delete_claim(self, run_name):
        code, obj = KUBE.req("DELETE", CLAIMS.format(ns=SANDBOX_NS) + f"/run-{run_name}")
        if code not in (200, 202, 404):
            log(level="warn", msg="claim delete failed", run=run_name, code=code, obj=obj)

    def start_worker(self, run):
        name = run["metadata"]["name"]

        def work():
            try:
                outcome = agent_loop(run)
                if outcome:
                    fresh_code, fresh = KUBE.req("GET", KUBE.runs_path(name))
                    if fresh_code == 200:
                        self.finish(fresh, *outcome)
            except Exception as e:  # noqa: BLE001
                log(level="error", msg="agent loop crashed", run=name, error=str(e), tb=traceback.format_exc()[-800:])
                try:
                    code, fresh = KUBE.req("GET", KUBE.runs_path(name))
                    if code == 200:
                        self.finish(fresh, "Failed", type(e).__name__, str(e)[:500])
                except Exception:  # noqa: BLE001
                    pass

        t = threading.Thread(target=work, name=f"run-{name}", daemon=True)
        with self.lock:
            self.workers[name] = t
        t.start()

    def reconcile(self, run):
        name = run["metadata"]["name"]
        spec, st = run["spec"], run.get("status") or {}
        phase = st.get("phase", "")

        if phase in TERMINAL:
            self.delete_claim(name)   # idempotent: make sure the sandbox is gone
            ttl = spec.get("ttlSecondsAfterFinished", 3600)
            fin = parse_ts(st.get("finishedAt"))
            if fin and (now() - fin).total_seconds() > ttl:
                KUBE.req("DELETE", KUBE.runs_path(name))
                log(msg="run deleted after TTL", run=name)
            return

        if phase == "":
            KUBE.patch_status(name, {"phase": "Pending", "startedAt": now_iso(), "message": "queued",
                                     "stepCount": 0, "timings": {}})
            M.inc("agent_runs_created_total", runtime=spec.get("runtime", "kata-fc"))
            log(msg="run accepted", run=name, runtime=spec.get("runtime"))
            return

        started = parse_ts(st["startedAt"])
        deadline = started + dt.timedelta(seconds=spec.get("timeoutSeconds", 300))
        if now() > deadline:
            self.finish(run, "Failed", "Timeout", f"not finished within {spec.get('timeoutSeconds', 300)}s (phase {phase})")
            return

        if phase == "Pending":
            if self.active() >= MAX_ACTIVE:   # admission control: bounded concurrency, the rest wait
                if st.get("message") != "queued: controller at capacity":
                    KUBE.patch_status(name, {"message": "queued: controller at capacity"})
                return
            pool = WARM_POOLS.get(spec.get("runtime", "kata-fc"))
            if not pool:
                self.finish(run, "Failed", "UnknownRuntime", f"no warm pool for runtime {spec.get('runtime')}")
                return
            claim = {
                "apiVersion": "extensions.agents.x-k8s.io/v1beta1", "kind": "SandboxClaim",
                "metadata": {"name": f"run-{name}", "namespace": SANDBOX_NS,
                             "labels": {RUN_LABEL: name, "app.kubernetes.io/managed-by": "agent-controller"}},
                "spec": {"warmPoolRef": {"name": pool},
                         # safety net: even if this controller dies, the sandbox is destroyed
                         "lifecycle": {"shutdownTime": now_iso(deadline + dt.timedelta(seconds=60)),
                                       "shutdownPolicy": "Delete"}},
            }
            code, obj = KUBE.req("POST", CLAIMS.format(ns=SANDBOX_NS), claim)
            if code not in (201, 409):   # 409 = created on a previous attempt: idempotent
                raise RuntimeError(f"create claim for {name}: HTTP {code} {obj}")
            KUBE.patch_status(name, {"phase": "Provisioning", "message": f"claiming sandbox from pool {pool}",
                                     "sandbox": {"claim": f"run-{name}", "pool": pool},
                                     "timings": {"claimCreatedAt": now_iso()}})
            return

        if phase == "Provisioning":
            code, claim = KUBE.req("GET", CLAIMS.format(ns=SANDBOX_NS) + f"/run-{name}")
            if code == 404:
                KUBE.patch_status(name, {"phase": "Pending", "message": "claim disappeared; retrying"})
                return
            conds = {c.get("type"): c for c in (claim.get("status", {}).get("conditions") or [])}
            sbx = claim.get("status", {}).get("sandbox") or {}
            ips = sbx.get("podIPs") or []
            if conds.get("Ready", {}).get("status") == "True" and ips:
                created = parse_ts((st.get("timings") or {}).get("claimCreatedAt")) or now()
                ready_s = round((now() - created).total_seconds(), 2)
                M.observe("agent_sandbox_ready_seconds", ready_s, runtime=spec.get("runtime", "kata-fc"))
                timings = dict(st.get("timings") or {})
                timings.update({"sandboxReadyAt": now_iso(), "sandboxReadySeconds": ready_s})
                KUBE.patch_status(name, {"phase": "Running", "message": "agent running",
                                         "sandbox": {**(st.get("sandbox") or {}), "name": sbx.get("name"), "ip": ips[0]},
                                         "timings": timings})
                log(msg="sandbox ready", run=name, sandbox=sbx.get("name"), seconds=ready_s)
            return

        if phase == "Running":
            with self.lock:
                alive = name in self.workers and self.workers[name].is_alive()
            if not alive:
                # re-read: the list may predate a worker that just finished (never run a task twice)
                code, fresh = KUBE.req("GET", KUBE.runs_path(name))
                if code == 200 and (fresh.get("status") or {}).get("phase") == "Running":
                    self.start_worker(fresh)   # first start, or resume after failover/crash

    def gc_claims(self, live_runs):
        code, lst = KUBE.req("GET", CLAIMS.format(ns=SANDBOX_NS) + "?" + urllib.parse.urlencode({"labelSelector": RUN_LABEL}))
        if code != 200:
            return
        for c in lst.get("items", []):
            run = c["metadata"].get("labels", {}).get(RUN_LABEL)
            if run not in live_runs:
                KUBE.req("DELETE", CLAIMS.format(ns=SANDBOX_NS) + f"/{c['metadata']['name']}")
                log(msg="deleted orphaned claim", claim=c["metadata"]["name"])

    def loop(self):
        last_gc = 0.0
        while True:
            t0 = time.monotonic()
            if LEADER.is_leader.is_set():
                try:
                    code, lst = KUBE.req("GET", KUBE.runs_path())
                    if code != 200:
                        raise RuntimeError(f"list agentruns: HTTP {code} {lst}")
                    items = lst.get("items", [])
                    phases = {}
                    for run in items:
                        ph = (run.get("status") or {}).get("phase") or "New"
                        phases[ph] = phases.get(ph, 0) + 1
                        try:
                            self.reconcile(run)
                        except Exception as e:  # noqa: BLE001
                            M.inc("agent_reconcile_errors_total")
                            log(level="error", msg="reconcile failed", run=run["metadata"]["name"], error=str(e))
                    for ph in ("New", "Pending", "Provisioning", "Running", "Succeeded", "Failed"):
                        M.set("agent_runs", phases.get(ph, 0), phase=ph)
                    if time.monotonic() - last_gc > 30:
                        self.gc_claims({r["metadata"]["name"] for r in items
                                        if (r.get("status") or {}).get("phase") not in TERMINAL})
                        last_gc = time.monotonic()
                    M.set("agent_active_runs", self.active())
                except Exception as e:  # noqa: BLE001
                    M.inc("agent_reconcile_errors_total")
                    log(level="error", msg="reconcile loop error", error=str(e))
            M.observe("agent_reconcile_loop_seconds", time.monotonic() - t0)
            time.sleep(INTERVAL)


# ------------------------------------------------------------------ health + metrics endpoint
class Ops(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/metrics":
            body, ctype = M.render().encode(), "text/plain; version=0.0.4"
        elif self.path in ("/healthz", "/readyz"):
            body, ctype = b'{"ok": true}', "application/json"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    global KUBE, LEADER
    if not GATEWAY_KEY:
        raise SystemExit("GATEWAY_KEY is not set (tenant key 'agents' from the LLM gateway)")
    KUBE = Kube()
    LEADER = Leader()
    LEADER.start()
    threading.Thread(target=ThreadingHTTPServer(("0.0.0.0", METRICS_PORT), Ops).serve_forever, daemon=True).start()
    log(msg="agent controller started", pod=POD, namespace=NS, sandboxNamespace=SANDBOX_NS,
        pools=WARM_POOLS, maxActive=MAX_ACTIVE)
    Controller().loop()


if __name__ == "__main__":
    main()
