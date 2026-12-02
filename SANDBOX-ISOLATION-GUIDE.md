# Agent sandbox infrastructure: every component, how it works, how we'll build it

This is the foundation for the next lab phase: running **untrusted, AI-generated code** safely and fast, the way an agent product (Devin, Claude Code on the web, Codex, and similar) needs to. Each section explains a component from first principles, shows a small example you can run, and says exactly how we'll use it in the lab.

```
 agent / user ──▶ Orchestrator API (we write it)           "give me a computer for task 123"
                    │ create / exec / files / snapshot / delete, quotas, TTLs, idempotency
                    ▼
                 agent-sandbox CRDs (Sandbox, SandboxTemplate, SandboxWarmPool, SandboxClaim)
                    │ warm pool hands out a ready sandbox in milliseconds
                    ▼
                 Pod  ── runtimeClassName: runc | gvisor | kata ──▶ isolation level
                    │
      ┌─────────────┼───────────────────────────┐
   runc (container)  gVisor (user-space kernel)   Kata + Cloud Hypervisor/Firecracker (microVM)
   Bottlerocket node AL2023 node + runsc          node with KVM (nested virt or .metal)
                    │
                 Network: default-deny, egress only via allow-list proxy, no metadata, no cloud creds
                 Reliability: SLOs on start latency + success rate, burn-rate alerts, runbooks
```

---

## 1. The threat model: what we're protecting against

An agent runs code that **nobody reviewed**. It was written by a model, possibly steered by a malicious prompt or repository. Assume the code inside a sandbox is hostile and will try to:

| Attack | Example | Defence (section) |
|---|---|---|
| Escape to the host | Kernel exploit through a syscall bug, privileged container, host mounts | Runtime isolation (4–7), no privileges (2) |
| Steal credentials | `curl 169.254.169.254` (instance metadata), read a mounted SA token, env secrets | Network policy (9), no tokens (10) |
| Attack neighbours | Talk to other tenants' sandboxes, scan the VPC | Default-deny networking (9) |
| Exhaust resources | Fork bomb, fill the disk, allocate all memory, mine crypto | cgroups limits, quotas, TTLs (2, 11) |
| Exfiltrate data | Upload the repo to an attacker's server, DNS tunnelling | Egress allow-list proxy, DNS policy (9) |
| Persist | Leave a process or file behind for the next tenant | Fresh sandbox per task, never reuse (12) |

**Core principle:** a container is a *process with restrictions* that shares the host kernel. The kernel has a huge attack surface (~350 syscalls). Stronger isolation **puts something between the code and the host kernel**: a user-space kernel (gVisor) or a whole guest kernel in a VM (Kata/Firecracker).

---

## 2. Linux building blocks (what a "container" really is)

A container is made from these kernel features. You need to understand them to reason about escapes.

### 2.1 Namespaces: what a process can *see*

| Namespace | Isolates | Example |
|---|---|---|
| `pid` | Process IDs: the container sees itself as PID 1 | `ps aux` shows only container processes |
| `mnt` | Filesystem mount table | Its own `/` (the image) |
| `net` | Network interfaces, routes, ports | Its own `eth0` and IP |
| `uts` | Hostname | `hostname` differs |
| `ipc` | Shared memory, semaphores | |
| `user` | UID mapping: root inside ≠ root outside | `hostUsers: false` in Kubernetes |
| `cgroup` | View of the cgroup tree | |

Try it on any Linux box:
```bash
sudo unshare --pid --fork --mount-proc bash   # new PID namespace
ps aux                                        # only bash and ps: PID 1 is your bash
exit
```

### 2.2 cgroups v2: how much a process can *use*

```bash
# what a pod's limits become on the node (path varies by QoS class)
cat /sys/fs/cgroup/kubepods.slice/.../memory.max    # memory limit in bytes -> OOM kill above it
cat /sys/fs/cgroup/kubepods.slice/.../cpu.max       # "200000 100000" = 2 CPUs
cat /sys/fs/cgroup/kubepods.slice/.../pids.max      # max processes: stops fork bombs
```
A fork bomb, `:(){ :|:& };:`, kills a node without `pids.max`. Kubernetes sets it per pod with the kubelet's `podPidsLimit`. We'll set it for sandbox nodes.

### 2.3 Capabilities: splitting "root" into pieces

Root's powers are split into ~40 capabilities: `CAP_NET_ADMIN`, `CAP_SYS_ADMIN` (almost "root"), `CAP_SYS_PTRACE`, and so on. Sandboxes drop **all** of them:
```yaml
securityContext:
  capabilities: { drop: ["ALL"] }
  allowPrivilegeEscalation: false   # setuid binaries can't regain them (no_new_privs)
```

### 2.4 seccomp: which syscalls are allowed

seccomp filters syscalls in the kernel before they run. `RuntimeDefault` blocks ~60 dangerous ones (e.g. `kexec_load`, `mount`, `bpf`, `keyctl`, `unshare` with new user namespaces). Example:
```yaml
securityContext:
  seccompProfile: { type: RuntimeDefault }
```
```bash
# inside a RuntimeDefault container:
unshare --user --map-root-user true   # -> "Operation not permitted": blocked
```
A custom `Localhost` profile can allow-list only what your sandbox image needs. That's stronger, but it breaks unusual tools.

### 2.5 LSMs (AppArmor / SELinux): mandatory access control

These are kernel policies that restrict file paths and operations even for root inside the container. Bottlerocket runs SELinux in enforcing mode, which is one reason it's a good container host.

### 2.6 Read-only root and no host access

```yaml
securityContext: { readOnlyRootFilesystem: true, runAsNonRoot: true, runAsUser: 65532 }
# never: hostPath, hostNetwork, hostPID, privileged: true
```

**Our existing `SandboxTemplate` already does 2.3–2.6** (see `gitops/charts/sandbox-platform`). It's a well-hardened *container*. It still shares the host kernel, and that's the gap the next sections close.

---

## 3. The container runtime stack and RuntimeClass

How a pod actually starts, from the API to a running process:
```
kubelet ──CRI (gRPC)──▶ containerd ──▶ shim (one per pod) ──▶ OCI runtime ──▶ process / VM
                                        containerd-shim-runc-v2     runc       (host kernel)
                                        containerd-shim-runsc-v1    runsc      (gVisor Sentry)
                                        containerd-shim-kata-v2     kata       (microVM + guest kernel)
```
- **CRI:** the kubelet's interface to any runtime.
- **containerd:** pulls images and manages snapshots. It picks a **runtime handler** by name, configured in `config.toml`.
- **OCI runtime:** actually creates the sandbox. `runc` sets up namespaces and cgroups; `runsc` starts gVisor; `kata` boots a VM.

**RuntimeClass** maps a name pods can request to a containerd handler, plus scheduling and overhead:
```yaml
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata: { name: gvisor }
handler: runsc                      # must match the containerd runtime name on the node
scheduling:
  nodeSelector: { sandbox-runtime: gvisor }     # only nodes that have it installed
  tolerations: [{ key: sandbox, operator: Exists, effect: NoSchedule }]
overhead:
  podFixed: { cpu: 100m, memory: 64Mi }         # added to requests for scheduling and quotas
---
apiVersion: v1
kind: Pod
metadata: { name: demo }
spec:
  runtimeClassName: gvisor          # the only change needed in the workload
  containers: [{ name: c, image: python:3.12-slim, command: ["sleep", "infinity"] }]
```
`overhead` matters: a Kata pod also pays for its guest kernel and agent memory. Without overhead, the scheduler over-packs nodes and VMs OOM.

**In the lab:** three RuntimeClasses (`runc` default, `gvisor`, `kata`), each pinned to its own node pool. The `SandboxTemplate` picks one, so the same sandbox image runs at three isolation levels and we can measure the cost of each.

---

## 4. gVisor: a kernel in user space

gVisor implements the Linux syscall interface **in a Go program (the Sentry)**. The sandboxed process's syscalls go to the Sentry, not the host kernel. The Sentry then uses a small, filtered set of host syscalls (~70) itself.

```
app ──syscall──▶ Sentry (gVisor's kernel, user space, heavily seccomp-filtered)
                    │ few host syscalls          │ file access
                    ▼                            ▼
                 host kernel                 Gofer / directfs (mediated file access)
```
- **Platform (how syscalls are intercepted):** `systrap` (default, works anywhere) or `KVM`, which uses hardware virtualization when available and is faster.
- **What you gain:** a host-kernel bug reachable from the app usually isn't reachable, because the app never talks to the host kernel directly. The attacker must first break the Sentry (memory-safe Go), then escape its seccomp jail.
- **What you pay:**
  - syscall-heavy and I/O-heavy work is slower (often 10–50%+ on file-system-heavy builds);
  - some syscalls and `/proc` features aren't implemented, so some tools behave differently.
- **Start time:** near container speed (~100s of ms), memory overhead small. **No VM needed**, so it runs on ordinary instances.

Examples once it's installed:
```bash
kubectl exec demo -- dmesg | head -3       # "Starting gVisor..." - a fake kernel log: you're in the Sentry
kubectl exec demo -- uname -r              # reports gVisor's emulated kernel version, not the host's
kubectl exec demo -- cat /proc/self/status | grep -i seccomp
```
**Who uses it:** Google Cloud Run (gen1), GKE Sandbox, and many code-execution services.

**In the lab:** a Karpenter NodePool of **Amazon Linux 2023** nodes, because Bottlerocket doesn't allow adding runtimes. `runsc` is installed at boot through user data, and registered in containerd with a `nodeadm` NodeConfig:
```toml
[plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.runsc]
  runtime_type = 'io.containerd.runsc.v1'
```

---

## 5. Hardware virtualization, KVM, and what AWS allows

- **VT-x / AMD-V:** CPU features that let a guest OS run directly on the CPU, trapping only privileged operations to a hypervisor.
- **KVM:** the Linux kernel module that turns Linux into a hypervisor (`/dev/kvm`). A **VMM** (QEMU, Cloud Hypervisor, Firecracker) is the user-space program that uses KVM to create a VM and emulate devices.
- **On EC2**, every instance is already a VM on the Nitro hypervisor. To run *your own* VMs you need either:

| Option | What it is | Cost (on-demand, rough) | Fits |
|---|---|---|---|
| **`.metal` instances** | No Nitro VM layer; you get `/dev/kvm` directly | High: whole server, e.g. `c5.metal` ~$4/h | Production density, best performance |
| **Nested virtualization** | Nitro passes VT-x into a normal instance (L0 Nitro → L1 your instance → L2 microVMs) | Normal instance price: `c8i.large` is cents per hour | Labs, moderate density; some nested-virt overhead |

Nested virtualization launched in **Feb 2026** on C8i/M8i/R8i and has since expanded to more Intel families. It's enabled **at launch** with `CpuOptions.NestedVirtualization=enabled`:
```bash
aws ec2 run-instances --instance-type c8i.large --cpu-options "NestedVirtualization=enabled" ...
ls -l /dev/kvm        # on the instance: exists = KVM available
```
**Tooling caveat (Nov 2026):**
- EKS **managed** node groups ignore this launch-template setting.
- Karpenter's support for it is still being designed.

So for the lab, the microVM pool is a **self-managed node group** (an Auto Scaling group with our own launch template) joined to EKS. We check `/dev/kvm` on every node before it accepts sandboxes. Fallback: a `.metal` NodePool through Karpenter, which works today but costs more.

---

## 6. Firecracker: the minimal microVM monitor

Firecracker is a VMM written in Rust by AWS. It's what **AWS Lambda and Fargate** run on. It's deliberately tiny:
- **Minimal devices:** virtio-net, virtio-block, vsock, serial and a keyboard controller (used to shut down). No USB, no PCI passthrough, no graphics. Less device code means less attack surface.
- **Fast and small:** a microVM boots in ~125 ms with only a few MB of VMM memory overhead, so thousands fit per host.
- **Jailer:** runs each Firecracker process in its own chroot, cgroup, namespaces and seccomp filter, as an unprivileged user. Even a VMM bug is contained.
- **Snapshots:** pause a running VM and write its memory and state to disk; restore it in milliseconds. This is the basis of very fast "warm" starts (Lambda SnapStart).
- **Rate limiters:** per-VM network and disk bandwidth and IOPS limits, built in.

What driving Firecracker directly looks like (its API is a Unix socket):
```bash
firecracker --api-sock /tmp/fc.sock &
curl --unix-socket /tmp/fc.sock -X PUT http://localhost/boot-source \
  -d '{"kernel_image_path":"vmlinux","boot_args":"console=ttyS0 reboot=k panic=1"}'
curl --unix-socket /tmp/fc.sock -X PUT http://localhost/drives/rootfs \
  -d '{"drive_id":"rootfs","path_on_host":"rootfs.ext4","is_root_device":true,"is_read_only":false}'
curl --unix-socket /tmp/fc.sock -X PUT http://localhost/machine-config -d '{"vcpu_count":1,"mem_size_mib":256}'
curl --unix-socket /tmp/fc.sock -X PUT http://localhost/actions -d '{"action_type":"InstanceStart"}'
```
You **won't** drive Firecracker by hand in Kubernetes. Kata does it for you, next section. Knowing this layer is what lets you answer "what happens when a sandbox starts?" all the way down.

**Firecracker's main constraint:** no shared filesystem (no virtio-fs), so container images must reach the VM as **block devices**. With containerd, that means the **devmapper snapshotter**, which is more setup.

---

## 7. Kata Containers: pods that are microVMs

Kata makes each **pod a lightweight VM** with its own guest kernel, while Kubernetes still sees a normal pod.
```
containerd ──▶ containerd-shim-kata-v2 ──▶ VMM (Cloud Hypervisor | QEMU | Firecracker | Dragonball)
                    │ ttrpc over vsock               │ boots
                    ▼                                ▼
                 kata-agent (inside the guest) ──▶ runs the containers inside the VM with runc-like isolation
```
- **Two layers of isolation:** a container escape inside the VM only reaches the *guest* kernel. The attacker then needs a hypervisor escape, a much smaller and harder target.
- **Hypervisor choice:**
  - **Cloud Hypervisor** (Rust, modern, supports virtio-fs, easiest);
  - **QEMU** (most features);
  - **Firecracker** (smallest, needs devmapper);
  - **Dragonball** (built into the Rust runtime).
- **Kata 4.x:** the Rust runtime (`runtime-rs`) is now the default. Install it with the **`kata-deploy` Helm chart** (`oci://ghcr.io/kata-containers/kata-deploy-charts/kata-deploy`). It's a DaemonSet that installs binaries on labelled nodes, configures containerd and creates RuntimeClasses (`kata-clh`, `kata-qemu`, `kata-fc`, …).
- **What you pay:**
  - boot ~0.5–1.5 s (plus nested-virt overhead in the lab);
  - ~100–200 MiB memory per pod for the guest kernel and agent;
  - some features differ: host-network pods, some volume types, privileged devices.

Example:
```yaml
spec:
  runtimeClassName: kata-clh
```
```bash
kubectl exec demo -- uname -r     # the GUEST kernel version (different from the node's)
kubectl exec demo -- nproc        # vCPUs given to the VM, not the host's cores
# on the node: one VMM process per pod
ps aux | grep -E "cloud-hypervisor|qemu|firecracker"
```
**Who uses this pattern:**
- AWS Lambda and Fargate (Firecracker);
- many AI-agent sandbox providers (Firecracker or Kata);
- Azure (Kata-based pod sandboxing in AKS).

**In the lab:** `kata-deploy` installs only on the nested-virt node group. We start with `kata-clh` (Cloud Hypervisor) for simplicity, then add `kata-fc` with devmapper as an advanced step, so you can compare.

---

## 8. Which isolation for what: the trade-off table

| | runc (hardened container) | gVisor | Kata (microVM) |
|---|---|---|---|
| Shares host kernel | **Yes** | No (Sentry in between) | No (own guest kernel) |
| Main escape path | Host-kernel bug | Sentry bug, then seccomp jail | Guest kernel, then **hypervisor** bug |
| Start time | ~100s ms | ~100s ms | ~0.5–1.5 s (ms with snapshots) |
| Memory overhead / sandbox | ~0 | Small (tens of MiB) | ~100–200 MiB |
| Syscall / app compatibility | Full | Most; some gaps | Full Linux inside |
| I/O-heavy performance | Native | Slower | Near-native (virtio) |
| Needs | Any node | AL2023 + runsc | KVM: nested virt or `.metal` |
| Good for | Your own trusted code | Untrusted code, high density, cheap nodes | Untrusted code with full Linux (Docker-in-sandbox, builds, browsers), strongest isolation |

**A common production answer is layered:**
- trusted platform services run on runc;
- short untrusted snippets run in gVisor (cheap, dense);
- full agent workspaces run in microVMs (they need full Linux, run arbitrary tooling and live for long sessions).

The lab lets you measure the numbers yourself instead of quoting them.

---

## 9. Network isolation for untrusted code

The most common *real* incident isn't a kernel escape. It's **credential theft or data exfiltration over the network**. Layers:

1. **Default deny.** Sandboxes can't reach each other, the VPC or the cluster:
   ```yaml
   kind: NetworkPolicy
   spec: { podSelector: {}, policyTypes: [Ingress, Egress] }   # nothing allowed until listed
   ```
2. **Block the metadata endpoints explicitly:**
   - EC2 instance metadata `169.254.169.254` (it hands out the *node's* IAM role);
   - the EKS Pod Identity agent `169.254.170.23`.

   Also set IMDSv2 hop limit = 1 on sandbox nodes, so containers can't reach IMDS even if a policy fails.
3. **Egress only through an allow-list proxy** (e.g. Squid or Envoy). Sandboxes may reach `pypi.org`, `files.pythonhosted.org`, `github.com`, and nothing else.
   - The proxy logs every destination: you get an audit trail and can block exfiltration.
   - Direct internet access (plain IP egress) is denied; only the proxy is allowed.
   - Example check from inside a sandbox:
     ```bash
     curl -sS https://pypi.org/simple/requests/ -o /dev/null -w "%{http_code}\n"        # 200 (allow-listed via proxy)
     curl -sS https://attacker.example/ -o /dev/null -w "%{http_code}\n"                # 403 from the proxy
     curl -sS --max-time 3 http://169.254.169.254/latest/meta-data/ ; echo "rc=$?"     # timeout: blocked
     ```
4. **DNS:** only the cluster DNS resolver, and ideally only allow-listed names resolve. This stops DNS-tunnelling exfiltration.
5. **Per-sandbox identity:** each sandbox gets its own network identity (pod IP plus labels: tenant and task ID) so logs and policies can be attributed.

**In the lab:** we upgrade the current `SandboxTemplate` policy (which allows 443 to the whole internet) to **proxy-only egress**, add the metadata blocks, and write an **escape test suite** that runs these probes automatically and fails CI if any succeeds.

---

## 10. Secrets and credentials: sandboxes hold none

- `automountServiceAccountToken: false` (already set). No Kubernetes API access from a sandbox.
- **No Pod Identity, no IRSA, no cloud credentials** in sandbox pods, ever.
- When the agent needs to act with permissions (clone a private repo, call an API), use a **credential broker**:
  - the sandbox calls a proxy;
  - the proxy injects a **short-lived, narrowly scoped token** outside the sandbox (e.g. a GitHub App installation token for one repo, valid 1 hour);
  - the code never sees long-lived secrets.
- Our **egress proxy** is where that broker would live. In the lab we demonstrate the pattern with one allow-listed, token-injecting route.

---

## 11. Scheduling, density and resource control

- **Dedicated node pools per isolation level**, with taints (`sandbox=...:NoSchedule`). Untrusted code never shares a node with platform services or other tenants' sensitive workloads.
- **Requests, limits and overhead:**
  - memory **limits = requests** for sandboxes: no overcommit on memory, so noisy-neighbour OOMs don't cascade;
  - CPU requests set, CPU limits optional (bursting is fine);
  - RuntimeClass `overhead` accounts for VM cost.
- **Per-node and per-pod limits:** `podPidsLimit` (fork bombs), `ephemeral-storage` limits (disk filling), `emptyDir.sizeLimit`.
- **Per-tenant quotas:** a `ResourceQuota` per sandbox namespace, plus the orchestrator's own per-tenant concurrency limit (like the gateway's `maxParallel`).
- **Density maths, an example:**
  - a `c8i.2xlarge` (8 vCPU, 16 GiB) with Kata at 0.5 vCPU / 1 GiB per sandbox plus 160 MiB overhead;
  - minus system reservations → about **11–12 sandboxes per node**;
  - the same node with gVisor → about **14**.
  - Density **is** cost: that's the number the business cares about.
- **Lifecycle:**
  - every sandbox has a **TTL** (idle timeout and maximum lifetime);
  - a garbage collector deletes expired ones;
  - nothing is reused between tasks.

---

## 12. Fast start: warm pools, image caching, snapshots

Users feel sandbox start time directly ("Devin is thinking…"). Three techniques:

**Warm pools.** Keep N sandboxes booted and idle; a request **claims** one instantly, and the pool refills in the background. `agent-sandbox` already gives us this: `SandboxWarmPool` plus `SandboxClaim`.

Sizing with **Little's law**: sandboxes needed in the pool ≈ claim rate × time to replace one.
- Example: peak 2 claims/s × 20 s to boot a replacement = **40** warm sandboxes, plus burst headroom (say 50%) → **60**.
- Too small: users wait for cold starts at peak. Too big: you pay for idle VMs. Scale the pool on the claim rate.

**Image pre-pull and caching.** Pulling a 1 GB image takes many seconds, so:
- pre-pull sandbox images onto nodes (a DaemonSet, or bake them into the AMI);
- use lazy-loading snapshotters (SOCI on AWS) so the container starts before the whole image arrives.

**Snapshots** (microVMs):
- boot the VM once and install the toolchain;
- **snapshot** its memory and disk;
- **restore** copies from the snapshot in milliseconds, with copy-on-write disks so each copy only stores its changes.

This is how the fastest agent sandboxes start a fully prepared environment in under a second. We'll discuss it and measure plain warm pools; snapshot restore through Kata is an advanced, optional step.

---

## 13. The orchestrator: the service you'll write (Python)

Kubernetes CRDs aren't a product API. Agents need a simple, safe API, so we write a small control-plane service:

```
POST   /v1/sandboxes              {tenant, template: "python-kata", ttlSeconds, idempotencyKey}  -> {id, status}
GET    /v1/sandboxes/{id}                                                              -> status, timings
POST   /v1/sandboxes/{id}/exec    {cmd: ["python","-c","print(1+1)"], timeoutSeconds}  -> {exitCode, stdout, stderr}
PUT    /v1/sandboxes/{id}/files/{path}   (upload)     GET .../files/{path} (download)
DELETE /v1/sandboxes/{id}
```
Design points, which are also what interviewers probe:
- **State machine:** `Requested → Claimed (from warm pool) | Provisioning (cold) → Ready → Running → Expired | Deleted | Failed`. Every transition is recorded with a timestamp, which is where the latency SLIs come from.
- **Idempotency:** `idempotencyKey` means a client retry after a timeout returns the *same* sandbox instead of leaking a second one.
- **Reconciliation, not fire-and-forget:** a loop compares desired state (DB) with actual state (Sandbox CRs and pods) and fixes drift. Examples: a pod died, so the sandbox is marked Failed; a CR is orphaned, so it's deleted. This is the same pattern as the gateway's tenant reconciler, but bigger.
- **Quotas and TTLs** per tenant, enforced at the API *before* anything is created.
- **Exec safely:** use the Kubernetes exec API with timeouts and output size limits, so huge output can't take the orchestrator down.
- **Auth:** tenants authenticate to the orchestrator with keys, like the gateway. The orchestrator alone holds Kubernetes permissions, scoped to the sandbox namespaces.
- **Tests:** unit tests for the state machine, plus an integration test against a real cluster in CI.

---

## 14. Reliability: SLIs, SLOs, error budgets, burn-rate alerts

**SLIs** (what we measure), straight from the orchestrator's state machine:

| SLI | Definition |
|---|---|
| Start latency | time from `POST /v1/sandboxes` to `Ready` |
| Start success | share of create requests that reach `Ready` (vs `Failed` or timeout) |
| Exec availability | share of exec calls that don't fail for *platform* reasons |

**SLOs** (targets), for example:
- 99% of sandbox starts complete in **< 2 s** (warm) over 28 days;
- 99.9% of starts **succeed**.

**Error budget:** 99.9% success over 28 days with 1,000,000 starts allows 1,000 failures. That budget is the agreed room for deploys, experiments and incidents. If it's being spent too fast, slow down releases and fix reliability.

**Burn-rate alerts: alerting that *reduces* noise.** Instead of paging on every spike, page only when the budget is being spent fast enough to matter. The standard multi-window setup (Google SRE workbook):

| Severity | Condition | Meaning |
|---|---|---|
| Page | burn rate > **14.4×** over 1 h **and** over 5 min | 2% of the monthly budget gone in an hour; the 5-min window confirms it's still happening |
| Page | burn rate > **6×** over 6 h **and** over 30 min | 5% gone in 6 hours |
| Ticket | burn rate > **1×** over 3 days **and** over 6 h | On track to miss the SLO; fix during work hours |

Example PromQL for the success SLO:
```promql
# error ratio over 1h, divided by the allowed error ratio (0.001) = burn rate
( sum(rate(sandbox_starts_total{result="failed"}[1h])) / sum(rate(sandbox_starts_total[1h])) ) / 0.001 > 14.4
and
( sum(rate(sandbox_starts_total{result="failed"}[5m])) / sum(rate(sandbox_starts_total[5m])) ) / 0.001 > 14.4
```
Earlier we removed the secret-access alerts as noise. Burn-rate alerts are the opposite: few alerts, each one meaningful. That's exactly the "signal without noise" the job description asks for.

**Incidents and postmortems:** every page links to a runbook; every incident gets a blameless postmortem (timeline, impact, root cause, what went well, action items with owners); and action items are tracked to completion so "the same failure never happens twice".

**In the lab:**
- the orchestrator exports Prometheus metrics, with SLO recording rules and burn-rate alerts into AMP;
- a Grafana SLO dashboard;
- a **chaos test**: kill a sandbox node during a load test, then watch the SLIs, the alerts and recovery;
- a written postmortem of that test.

---

## 15. What we'll build: phases, PRs, cost

| Phase | PRs | You'll be able to show | Approx. cost while running |
|---|---|---|---|
| **1. Runtime classes** | Karpenter AL2023 `gvisor` NodePool + EC2NodeClass (runsc via user data), RuntimeClass `gvisor`, sandbox templates per runtime | Same sandbox under runc vs gVisor: `dmesg`, `uname`, compatibility checks | +1 small node (e.g. `c7i.large`) |
| **2. microVMs** | Terraform self-managed node group (launch template with `NestedVirtualization=enabled`, `c8i`), KVM check, `kata-deploy` via Argo CD, RuntimeClass `kata-clh` | Pod with its own guest kernel; VMM process per pod | +1 `c8i.large`/`xlarge` |
| **3. Benchmark** | `scripts/sandbox_bench.py` | Start latency p50/p99, memory overhead, density per node, I/O benchmark, for runc vs gVisor vs Kata: **your own numbers** | (uses the pools above) |
| **4. Isolation hardening** | Egress allow-list proxy, metadata blocks, IMDS hop limit, no credentials, `podPidsLimit`; **escape test suite** in CI | Attacks from section 1 fail, provably and repeatably | +1 tiny proxy pod |
| **5. Orchestrator** | `apps/sandbox-orchestrator` (Python service: API, state machine, reconciler, idempotency, quotas, TTL GC, tests) + chart | A real control plane you designed and own | ~0 (CPU pods) |
| **6. SLOs and chaos** | Metrics, recording rules, burn-rate alerts, SLO dashboard, chaos script, postmortem doc | "Here's my SLO, here's the burn-rate alert, here's the incident and the fix" | ~0 |

Each phase follows the same flow as before: **Terraform for infrastructure, Argo CD for everything in-cluster, dev first, then staging by PR.** Scale node pools to zero between sessions; Kata and gVisor nodes are only needed while you test.

---

## 16. Interview questions you'll be able to answer from this lab

1. *Why isn't a container enough for untrusted code?* Containers share the host kernel; one kernel bug is an escape. Add a boundary: a user-space kernel (gVisor) or a guest kernel plus hypervisor (microVM).
2. *gVisor vs Firecracker/Kata: when would you choose each?* Use the table in section 8, plus your own benchmark numbers.
3. *How do you make sandboxes start in under a second?* Warm pools sized with Little's law, image pre-pull and lazy loading, snapshot/restore with copy-on-write.
4. *How do you stop an agent from exfiltrating data or stealing cloud credentials?* Default-deny, an allow-list egress proxy, metadata blocks with IMDS hop limit 1, no credentials in sandboxes, and a credential broker for scoped short-lived tokens.
5. *Design an orchestrator for 100k concurrent sandboxes.* API plus state store, reconcilers, sharding across clusters, per-tenant quotas, warm pools per template and region, capacity forecasting, SLOs.
6. *What SLOs would you set, and how would you alert?* Start latency and success SLIs; multi-window burn-rate alerts; runbooks; postmortems.
7. *Running VMs on AWS?* `.metal` vs nested virtualization (C8i/M8i/R8i and more since 2026); trade-offs; why managed node groups and Karpenter didn't support it at first.

---

### Sources
- [Amazon EC2 nested virtualization documentation](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/amazon-ec2-nested-virtualization.html)
- [AWS announcement: nested virtualization on virtual EC2 instances (Feb 2026)](https://aws.amazon.com/about-aws/whats-new/2026/02/amazon-ec2-nested-virtualization-on-virtual)
- [EKS managed node groups ignore nested virtualization (containers-roadmap #2784)](https://github.com/aws/containers-roadmap/issues/2784)
- [Karpenter nested virtualization design (PR #9043)](https://github.com/aws/karpenter-provider-aws/pull/9043)
- [Kata Containers 4.0.0 release overview](https://katacontainers.io/blog/kata-containers-4-0-0-release-overview/)
- [Kata Containers Helm installation](https://kata-containers.github.io/kata-containers/installation/)
- [gVisor containerd quick start](https://gvisor.dev/docs/user_guide/containerd/quick_start)
- [Setting up gVisor on EKS (NodeConfig runtime registration)](https://devopscube.com/set-up-gvisor-on-aws-eks/)
