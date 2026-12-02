#!/usr/bin/env python3
"""
Launch an on-demand AI agent and follow it live.

    python3 scripts/agent_run.py "How many primes are below 1,000,000? Compute it."
    python3 scripts/agent_run.py --runtime runc "Same task, container baseline"
    python3 scripts/agent_run.py --watch run-abc12            # follow an existing run

Creates an AgentRun (agents.lab.io/v1alpha1) in namespace "agents" with kubectl; the
agent-controller claims a sandbox (Kata/Firecracker microVM by default), runs the agent
loop and destroys the sandbox. This script only prints progress and timings.
"""
import argparse
import json
import subprocess
import sys
import time


def kubectl(ctx, *args, stdin=None):
    cmd = ["kubectl", "--context", ctx, "-n", "agents", *args]
    r = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"kubectl failed: {' '.join(cmd)}\n{r.stderr.strip()}")
    return r.stdout


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("task", nargs="?", help="what the agent should do")
    ap.add_argument("--context", default="dev")
    ap.add_argument("--runtime", default="kata-fc", help="kata-fc (microVM) | runc (container)")
    ap.add_argument("--model", default="llama-3.1-8b")
    ap.add_argument("--max-steps", type=int, default=8)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--watch", metavar="NAME", help="follow an existing AgentRun instead of creating one")
    a = ap.parse_args()

    if a.watch:
        name = a.watch
    else:
        if not a.task:
            ap.error("give a task, or --watch NAME")
        run = {"apiVersion": "agents.lab.io/v1alpha1", "kind": "AgentRun",
               "metadata": {"generateName": "run-"},
               "spec": {"task": a.task, "runtime": a.runtime, "model": a.model,
                        "maxSteps": a.max_steps, "timeoutSeconds": a.timeout}}
        name = kubectl(a.context, "create", "-f", "-", "-o", "jsonpath={.metadata.name}", stdin=json.dumps(run)).strip()
        print(f"created agentrun/{name}  runtime={a.runtime}  model={a.model}")

    seen, last_phase, t0 = 0, None, time.time()
    while True:
        obj = json.loads(kubectl(a.context, "get", "agentrun", name, "-o", "json"))
        st = obj.get("status") or {}
        phase = st.get("phase") or "New"
        if phase != last_phase:
            extra = ""
            if phase == "Running":
                extra = f"  sandbox={st.get('sandbox', {}).get('name')}  ready in {st.get('timings', {}).get('sandboxReadySeconds')}s"
            print(f"[{time.time() - t0:6.1f}s] {phase}{extra}  {st.get('message', '')}")
            last_phase = phase
        for s in (st.get("steps") or [])[seen:]:
            print(f"\n  step {s['step']}: {s['tool']}   (model {s.get('modelSeconds')}s, exec {s.get('execMs')}ms, exit {s.get('exitCode')})")
            for line in (s.get("input") or "").splitlines()[:12]:
                print(f"    > {line}")
            out = (s.get("output") or s.get("error") or "").strip()
            for line in out.splitlines()[:8]:
                print(f"    {line}")
        seen = len(st.get("steps") or [])
        if phase in ("Succeeded", "Failed"):
            print(f"\n{phase}: {st.get('reason')} - {st.get('message')}")
            if st.get("result"):
                print(f"\nRESULT:\n{st['result']}")
            print(f"\ntimings: {json.dumps(st.get('timings'))}")
            sys.exit(0 if phase == "Succeeded" else 1)
        time.sleep(1.5)


if __name__ == "__main__":
    main()
