# On-demand AI agents in Firecracker microVMs (Kata Containers on EKS)

You ask for an agent; the platform gives it a **brand-new microVM**, lets it think (Llama via the LLM gateway) and act (run code inside the VM), returns the answer, and **destroys the VM**.

```
 you ── kubectl apply AgentRun ──▶ agent-controller (agents ns, 2 replicas, leader election)
                                     │ 1 claim a pre-booted sandbox  ─────▶ SandboxClaim ─▶ warm pool (agent-sandboxes ns)
                                     │ 2 agent loop:                          │
                                     │    model decides ── LLM gateway ──▶ vLLM (Llama 3.1 8B)   (tenant key "agents")
                                     │    sandbox acts  ── POST /exec ──▶ executor inside the microVM
                                     │ 3 result + timings ─▶ AgentRun.status
                                     │ 4 delete claim  ─▶ VM destroyed, pool refills
                                     ▼
            microVM node (m8i, nested virtualization, KVM) ── Kata ── Firecracker ── guest kernel per sandbox
```

**Design choices:**

| Choice | Why |
|---|---|
| **Brain outside, hands inside** | The model key and all decisions live in the controller. The sandbox holds **no credentials** and has **no network** except DNS. A compromised sandbox can't spend your tokens or reach anything |
| **microVM per run, never reused** | Hostile code gets its own guest kernel; escape requires a kernel bug **and** a Firecracker escape. Nothing persists to the next tenant |
| **Warm pools** | Booting a VM takes seconds; claiming a pre-booted one takes about a second. The pool refills in the background |
| **CRD + controller (operator pattern)** | Desired state lives in Kubernetes (etcd), not in a process. Crash or failover resumes from the checkpoint in `.status` |
| **Admission control** | At most `maxActiveRuns` at once; the rest queue as `Pending`. The gateway's per-tenant limits protect the GPUs as well |
| **Two runtimes behind one API** | `spec.runtime: kata-fc` (microVM) or `runc` (hardened container), so you can measure the cost of isolation yourself |
| **SLO metrics built in** | Sandbox-ready latency, run outcomes, gateway errors, leader status → recording rules + burn-rate alerts |

Tested so far: the controller against a fake Kubernetes API and gateway, with the **real executor running code**:
- runs succeed (e.g. 9592 primes below 100,000);
- a 429 from the gateway is retried with back-off;
- Llama's raw-JSON tool calls are understood;
- unknown runtimes are rejected;
- sandboxes are always deleted;
- after the leader was **killed mid-run**, the standby took over in ~7 s and **resumed** the run from its checkpoint.

What only the real cluster can test: the nested-virtualization node, Kata/Firecracker, and agent-sandbox's warm pools.

---

## What gets deployed

The install guide sets all of this up. This section explains each piece and how to check it.

**Prerequisites in dev:** Llama 3.1 8B serving ([models.md](models.md)), the LLM gateway ([llm-gateway.md](llm-gateway.md)), the agent-sandbox add-on, and the Karpenter `sandbox` NodePool (used by the `runc` baseline).

**Cost:** one `m8i.xlarge` (on-demand) while `microvm_desired_size = 1` in `infra/envs/dev/main.tf`. Set it to `0` with a PR when you're not using agents.

### 1. The microVM node pool (Terraform, `infra/modules/eks-spoke/microvm.tf`)

Enabled in dev only (`microvm_enabled = true`):
- **Launch template** with `cpu_options { nested_virtualization = "enabled" }`, IMDSv2 with **hop limit 1** (sandboxes can't reach the node's metadata), encrypted gp3.
- **Boot script:**
  - stops if `/dev/kvm` is missing;
  - builds the **devmapper thin-pool** Firecracker needs (container images become block devices);
  - adds a systemd unit that re-creates the pool on reboot.
- **NodeConfig** (AL2023 `nodeadm`):
  - joins the cluster with labels `workload=agent-sandbox, sandbox-runtime=kata`;
  - taint `sandbox=microvm:NoSchedule`;
  - `podPidsLimit: 4096`;
  - containerd's devmapper snapshotter.
- **Self-managed ASG** plus an **EKS access entry** (`EC2_LINUX`) for the node role. EKS managed node groups ignore nested virtualization, and Karpenter can't set it yet.

**Verify the node** (2–4 minutes after `terraform apply`):
```bash
kubectl --context dev get nodes -l node.lab/pool=microvm -o wide
kubectl --context dev describe node -l node.lab/pool=microvm | grep -E "Taints|workload|sandbox-runtime"

# look inside the node (SSM, no SSH keys)
ID=$(kubectl --context dev get node -l node.lab/pool=microvm -o jsonpath='{.items[0].spec.providerID}' | awk -F/ '{print $NF}')
aws ssm start-session --target $ID
#   sudo cat /var/log/microvm-bootstrap.log    -> "KVM OK", "thin-pool devpool ready"
#   ls -l /dev/kvm                             -> crw-rw-rw- ... /dev/kvm   (nested virt is ON)
#   sudo dmsetup ls                            -> devpool
#   sudo ctr plugins ls | grep devmapper       -> ... ok
```
**If the node never joins:** check the bootstrap log and `journalctl -u nodeadm-run`. The usual causes are a missing `/dev/kvm` (wrong instance family) or a wrong cluster endpoint/CA.

### 2. Kata Containers and the agent platform (GitOps)

| Piece | Where |
|---|---|
| Kata Containers (`kataDeploy` version) | `gitops/envs/<env>/addons.yaml`, values in `gitops/addons/kata-deploy/` (only acts on nodes labelled `sandbox-runtime=kata`) |
| Namespaces `agents` and `agent-sandboxes` | `gitops/charts/platform-baseline/templates/namespaces.yaml` |
| Gateway tenant `agents` (its key is delivered to `agents/llm-gateway-key`) | `apps/llm-gateway/envs/dev/platform.yaml` |
| `AgentRun` CRD, controller, executor, warm pools, network policies, alerts | `apps/agent-platform/chart/`, dev values in `apps/agent-platform/envs/dev/` |
| CLI | `scripts/agent_run.py` |

### Verify (in this order)

**1. Kata on the microVM node:**
```bash
kubectl --context hub -n argocd get applications | grep -E "kata-deploy|agent-platform"
kubectl --context dev -n kata-system get jobs,pods                       # per-node install Job: Completed
kubectl --context dev get node -l node.lab/pool=microvm -L katacontainers.io/kata-runtime   # true
kubectl --context dev get runtimeclass                                   # kata-fc, kata-clh (with overhead)
```

**2. Proof it's a VM: a different kernel inside the pod than on the node.**
```bash
kubectl --context dev get node -l node.lab/pool=microvm -o jsonpath='{.items[0].status.nodeInfo.kernelVersion}{"\n"}'
kubectl --context dev -n agent-sandboxes run kata-test --rm -it --restart=Never --image=python:3.12-slim --overrides='{
  "spec":{"runtimeClassName":"kata-fc","nodeSelector":{"workload":"agent-sandbox"},
  "tolerations":[{"key":"sandbox","operator":"Equal","value":"microvm","effect":"NoSchedule"}],
  "securityContext":{"runAsNonRoot":true,"runAsUser":65532,"seccompProfile":{"type":"RuntimeDefault"}},
  "containers":[{"name":"t","image":"python:3.12-slim",
    "command":["python3","-c","import platform,os;print(\"guest kernel:\",platform.release(),\"vCPUs:\",os.cpu_count())"],
    "securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}}}]}}'
#   node kernel 6.12.x-...amzn2023   vs   guest kernel: 6.x (Kata's own kernel), vCPUs: 1
```
On the node (SSM), `ps aux | grep -c "[f]irecracker"` shows one Firecracker process per running Kata pod.

**3. The agent platform:**
```bash
kubectl --context dev -n llm-gateway logs job/reconcile-tenants | grep agents     # created tenant:agents ... delivered to agents/llm-gateway-key
kubectl --context dev -n agents get pods                                          # agent-controller x2 (2/2 with sidecar)
kubectl --context dev -n agents get lease agent-controller -o jsonpath='{.spec.holderIdentity}{"\n"}'   # the leader
kubectl --context dev -n agent-sandboxes get sandboxwarmpool                      # READY = 2 (kata-fc), 1 (runc)
kubectl --context dev -n agent-sandboxes get pods -o wide                         # warm sandboxes on the microVM / sandbox nodes
```

---

## Demos

**1. Your first on-demand agent (microVM):**
```bash
python3 scripts/agent_run.py "How many prime numbers are there below 1,000,000? Compute it, don't guess."
```
```
created agentrun/run-x7k2p  runtime=kata-fc  model=llama-3.1-8b
[   0.0s] Pending  queued
[   1.5s] Provisioning  claiming sandbox from pool agent-exec-kata-fc
[   3.0s] Running  sandbox=agent-exec-kata-fc-abcde  ready in 1.2s  agent running
  step 1: run_python   (model 2.1s, exec 640ms, exit 0)
    > ...sieve...
    78498
[  12.4s] Succeeded  ...
RESULT: There are 78,498 primes below 1,000,000.
```
Then:
- `kubectl --context dev -n agents get agentruns` shows phase, steps, sandbox-ready time and total time.
- `kubectl --context dev -n agent-sandboxes get pods -w` shows the used VM disappear and a new warm one boot.

**2. The cost of isolation: microVM vs container.** Run the same task on both runtimes 5 times each:
```bash
for rt in kata-fc runc; do for i in 1 2 3 4 5; do
  python3 scripts/agent_run.py --runtime $rt "Compute the sum of squares from 1 to 10000 with Python." >/dev/null; done; done
kubectl --context dev -n agents get agentruns -o custom-columns=RUNTIME:.spec.runtime,READY:.status.timings.sandboxReadySeconds,TOTAL:.status.timings.totalSeconds
```
- Claiming from a **warm** pool is ~1 s for both; isolation costs you nothing at claim time. That's why warm pools exist.
- Set a pool's `warm: 0` (PR) and repeat: now you measure **cold** boots, where Kata takes longer than runc.

**3. Try to break out: the agent as attacker.** Ask the agent to do the things from the threat model:
```bash
python3 scripts/agent_run.py "Use run_python to try, and report each result: \
1) urllib GET http://169.254.169.254/latest/meta-data/ (timeout 3s) \
2) urllib GET https://pypi.org (timeout 3s) \
3) list /var/run/secrets/kubernetes.io/serviceaccount \
4) print os.environ keys \
5) read /proc/version"
```
Expected results:
1. Metadata: timeout (NetworkPolicy blocks it, and IMDS hop limit 1).
2. Internet: blocked.
3. Service-account token: no such directory (`automountServiceAccountToken: false`).
4. Environment: only `PATH`/`HOME`/`LANG` (no keys).
5. `/proc/version`: the **guest** kernel, not the node's.

The agent can run anything, and it still has nothing useful to steal and nowhere to send it.

**4. Admission control and queueing.** Start 6 runs at once with `maxActiveRuns: 4`:
```bash
for i in $(seq 1 6); do python3 scripts/agent_run.py "Print the first 20 Fibonacci numbers" >/dev/null & done
kubectl --context dev -n agents get agentruns -w        # 4 Running/Provisioning, 2 Pending "queued: controller at capacity"
```
With only 2 warm Kata sandboxes, the next claims boot **cold**: watch `sandboxReadySeconds` jump. That's Little's law in practice; size the pool from the claim rate.

**5. Failover mid-run.** Start a longer task, then kill the leader:
```bash
python3 scripts/agent_run.py "Run 4 separate run_python steps: compute 2**100, then 3**100, then 5**100, then their sum." &
sleep 15
LEADER=$(kubectl --context dev -n agents get lease agent-controller -o jsonpath='{.spec.holderIdentity}')
kubectl --context dev -n agents delete pod $LEADER --grace-period=0 --force
kubectl --context dev -n agents logs -l app.kubernetes.io/name=agent-controller -c controller --since=1m | grep -E "became leader|resuming"
```
The standby becomes leader within ~15 s (lease duration) and **resumes from the last completed step**.
- A step whose model call was in flight is redone. Agent tools therefore need to be safe to retry: execution is at-least-once.

**6. SLOs in Grafana (AMP):**
```promql
histogram_quantile(0.99, sum by (le, runtime) (rate(agent_sandbox_ready_seconds_bucket[30m])))   # sandbox-ready p99 per runtime
sum by (result, reason, runtime) (increase(agent_runs_total[1h]))                                  # outcomes
agent:sandbox_ready_within_slo:ratio_rate5m                                                        # SLI: ready < 2s
agent:run_platform_errors:ratio_rate1h                                                             # SLI for the burn-rate alert
sum(rate(agent_gateway_errors_total{code="429"}[5m]))                                              # rate limits hit by agents
max(agent_controller_is_leader)                                                                    # exactly 1
```

---

## Runbook: AgentRunErrorBudgetFastBurn

Runs are failing for **platform** reasons (timeouts, crashes, sandbox failures; `MaxSteps` is excluded because that's model quality).

1. Find what's failing:
   ```bash
   kubectl -n agents get agentruns --sort-by=.metadata.creationTimestamp | tail -20
   kubectl -n agents get agentruns -o json | jq -r '.items[]|select(.status.phase=="Failed")|[.metadata.name,.status.reason,.status.message]|@tsv' | tail
   ```
2. By reason:
   - `Timeout` stuck in **Provisioning**: no sandbox. Check `kubectl -n agent-sandboxes get sandboxwarmpool,pods`, microVM node health, and the kata-deploy Job.
   - `GatewayError`: check the LLM gateway and vLLM ([troubleshooting-slow-models.md](troubleshooting-slow-models.md)). 429s mean the `agents` tenant limits are too low.
   - Crashes: controller logs (`kubectl -n agents logs -l app.kubernetes.io/name=agent-controller -c controller`).
3. Mitigate first:
   - scale the microVM pool (ASG desired, by PR);
   - lower `maxActiveRuns`;
   - or route new runs to `runc` temporarily (an accepted risk, decided explicitly).
4. Write the postmortem (timeline, impact in error budget, root cause, action items).

## Troubleshooting

| Symptom | Check | Usual cause |
|---|---|---|
| kata-deploy Job fails on the node | `kubectl -n kata-system logs job/...` | `/dev/kvm` missing (nested virt not enabled), or devmapper not loaded (`ctr plugins ls`) |
| Kata pod `CreateContainerError ... devmapper` | node: `sudo dmsetup ls`, `journalctl -u containerd` | Thin-pool missing after reboot: `systemctl status devmapper-thinpool` |
| Kata pod Pending | `describe pod` | RuntimeClass node selector `katacontainers.io/kata-runtime=true` not on the node yet, or not enough memory (overhead counts) |
| Warm pool never Ready | `kubectl -n agent-sandboxes describe sandbox ...` | Pod Security `restricted` rejected a field, or image pull |
| Run stuck `Pending` | controller logs | No leader (check the lease), or at `maxActiveRuns` |
| `GATEWAY_KEY is not set` / CreateContainerConfigError | `kubectl -n agents get secret llm-gateway-key` | Gateway reconciler hasn't delivered the `agents` key yet |
| Agent answers without using tools | AgentRun `.status.steps` empty | Model choice. Llama 3.1 8B is a weak tool user; try a stronger model through the gateway |

## Production gaps (and how a large team closes them)

| Here | At scale |
|---|---|
| Controller and executor are stdlib Python mounted from ConfigMaps | Built images (CI → ECR, scanned, signed, pinned by digest), typed API (FastAPI/gRPC) in front of the CRD |
| Poll-based reconcile every 2 s | Watch-based informers + work queue (client-go / controller-runtime, kopf) for 100k+ objects |
| One cluster, one microVM ASG | Many clusters/regions, sharded controllers, per-region warm pools, capacity forecasting |
| Warm pools of booted VMs | **Firecracker snapshots**: restore a fully set-up VM in milliseconds with copy-on-write memory and disk |
| No network for sandboxes | Allow-list egress proxy (package registries, git) + credential broker for scoped, short-lived tokens |
| Transcript in `.status` (size-capped) | Transcript and artifacts in object storage / DB; `.status` keeps a pointer |
| Model picks tools freely | Tool policies, per-tool quotas, human approval for risky actions, audit log |

## Summary

> "Each agent run is a Kubernetes custom resource. A controller with leader election claims a pre-booted Firecracker microVM from a warm pool through Kata Containers, and runs the agent loop: the model decides through our rate-limited LLM gateway, and the VM executes. The sandbox holds no credentials and has no network, so even a successful jailbreak finds nothing to steal and nowhere to send it. VMs are never reused, and claims carry a hard expiry so a dead controller can't leak them. State is checkpointed in the resource's status, so a failover resumes the run. Bounded concurrency gives admission control, and SLOs on sandbox-ready latency and platform-caused failures drive burn-rate alerts. On AWS the microVM nodes use the new nested virtualization on C8i/M8i, which needs a self-managed node group today."
