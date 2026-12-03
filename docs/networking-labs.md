# Networking labs: every Istio and Calico feature in this platform

Argo CD installs Istio and Calico on both spokes, but the platform itself only *uses* a few features: STRICT mTLS and default-deny in `llm`, access logs, and the IMDS block. These labs exercise the rest, one feature at a time, on a cheap CPU-only playground in **dev**:

```
namespace mesh-lab (sidecar-injected)                         namespace mesh-outsider (no sidecar)
  client   (SA client)    ──┐                                   outsider (plain curl pod)
  intruder (SA intruder)  ──┼──▶ Service "model" :8000 ──▶ model-v1 ┐  go-httpbin: /hostname /delay/N
  fortio   (SA fortio)    ──┘    (like vllm-qwen +            model-v2 ┘  /status/200,503 /headers /get
                                  vllm-finetuned)
```
Each lab: **apply → test → read the result → clean up or keep going.** Exercise manifests live in `labs/istio/` and `labs/calico/` and are applied with `kubectl` on purpose, because you'll change and re-apply them many times. Section 4 explains how to make one permanent through Git.

| Result you see | Which layer did it |
|---|---|
| **Timeout** (`000` after the `-m` limit) | **Calico**: the packet was dropped at L3/L4 |
| **Connection reset** (`000` immediately, curl exit 56) | **Istio mTLS**: plaintext rejected by a STRICT sidecar |
| **403** `RBAC: access denied` | **Istio AuthorizationPolicy** (L7) |
| **401** `Jwt is missing / verification fails` | **Istio RequestAuthentication** |
| **504** after N seconds | **Istio timeout** |
| **503** with flag `UO` | **Istio circuit breaker** (upstream overflow) |
| **418** / extra delay | **Istio fault injection** |
| **502** / `000` to an external host, flag `NR` | **Istio egress lockdown** (no route, REGISTRY_ONLY) |

---

## 0. Setup

**a) The playground.** Argo CD deploys it to every spoke from `gitops/charts/mesh-lab/` (the `mesh-lab` ApplicationSet). Check it in dev:
```bash
kubectl --context hub -n argocd get application mesh-lab-llm-dev     # Synced / Healthy
kubectl --context dev -n mesh-lab get pods        # model-v1, model-v2, client, intruder, fortio: all 2/2
kubectl --context dev -n mesh-outsider get pods   # outsider: 1/1 (no sidecar)
```

**b) Shell helpers** (paste into your shell; they work in bash and zsh):
```bash
k()  { kubectl --context dev "$@"; }
# curl FROM a pod, print "<status> <seconds>"
c()  { k -n mesh-lab      exec deploy/client   -c curl -- curl -s -m 10 -o /dev/null -w "%{http_code} %{time_total}s\n" "$@"; }
ci() { k -n mesh-lab      exec deploy/intruder -c curl -- curl -s -m 10 -o /dev/null -w "%{http_code} %{time_total}s\n" "$@"; }
co() { k -n mesh-outsider exec deploy/outsider         -- curl -s -m 5  -o /dev/null -w "%{http_code} %{time_total}s\n" "$@"; }
# send N requests from client and count which version answered
versions() { k -n mesh-lab exec deploy/client -c curl -- sh -c \
  "for i in \$(seq 1 ${1:-50}); do curl -s $2 http://model:8000/hostname; echo; done" | grep -o 'model-v[12]' | sort | uniq -c; }
# N requests to a path, count status codes
codes() { k -n mesh-lab exec deploy/client -c curl -- sh -c \
  "for i in \$(seq 1 ${2:-20}); do curl -s -o /dev/null -w '%{http_code}\n' http://model:8000$1; done" | sort | uniq -c; }
# last access-log lines of a pod's sidecar
alog() { k -n mesh-lab logs deploy/$1 -c istio-proxy --tail=${2:-5}; }
```
Sanity check: `c http://model:8000/get` → `200`, and `versions 20` → roughly 10/10 between v1 and v2 (plain round-robin, no rules yet).

**c) UIs** (if you work on a remote host, tunnel the ports: `ssh -N -L 3000:localhost:3000 -L 8082:localhost:8082 <host>`):
```bash
kubectl --context hub -n monitoring port-forward svc/kps-grafana 3000:80 >/dev/null 2>&1 &         # Grafana (AMP)
kubectl --context dev -n calico-system port-forward svc/whisker 8082:8081 >/dev/null 2>&1 &         # Calico flow logs
```

---

## Part 1: Istio

### I1. Look inside the mesh
```bash
istioctl --context dev proxy-status | grep mesh-lab          # every sidecar SYNCED with istiod
POD=$(k -n mesh-lab get pod -l app=model,version=v1 -o jsonpath='{.items[0].metadata.name}')
istioctl --context dev x describe pod $POD -n mesh-lab        # service, ports, mTLS mode, policies that apply
istioctl --context dev proxy-config secret $POD -n mesh-lab   # its certificate: SPIFFE ID spiffe://cluster.local/ns/mesh-lab/sa/model
istioctl --context dev proxy-config cluster deploy/client -n mesh-lab | grep model   # how client's Envoy sees "model"
```
**Takeaway:** each pod carries an Envoy sidecar with a short-lived X.509 certificate naming its ServiceAccount. Every feature below is configuration that istiod pushes into those Envoys (xDS). The application code never changes.

### I2. mTLS: PERMISSIVE vs STRICT
```bash
co http://model.mesh-lab:8000/get            # 200: default is PERMISSIVE (plaintext still accepted)
k apply -f labs/istio/01-mtls-strict.yaml
co http://model.mesh-lab:8000/get            # 000: connection reset. The outsider has no sidecar and no certificate
c  http://model:8000/get                     # 200: client's sidecar does mTLS automatically
```
**Explain:** STRICT gives **encryption plus identity on every hop** with no code changes. A reset (not a timeout) means the TCP connection got in and TLS was refused. Keep STRICT on for the rest of the labs.

### I3. Subsets and a weighted canary
```bash
k apply -f labs/istio/02-subsets.yaml -f labs/istio/03-canary-80-20.yaml
versions 100                                  # ~80 model-v1, ~20 model-v2
```
Edit the weights in `03-canary-80-20.yaml` to 50/50, then 0/100, re-applying and re-counting each time. That's a progressive rollout, and **rollback = change a number**.
**Explain:** the DestinationRule defines *what versions exist* (subsets by label). The VirtualService defines *how traffic is split*. Kubernetes alone can only split by replica count; Istio splits by percentage regardless of replicas.

### I4. Header-based routing
```bash
k apply -f labs/istio/04-header-routing.yaml
versions 20                                    # all model-v1
versions 20 "-H x-model-version:v2"            # all model-v2
```
**Explain:** dark launches and internal testers: same URL, chosen by header (or by user/tenant, using JWT claims).

### I5. Timeouts
```bash
k delete vs model -n mesh-lab
c http://model:8000/delay/5                    # 200 after ~5s: the caller waits as long as the backend takes
k apply -f labs/istio/05-timeout.yaml
c http://model:8000/delay/5                    # 504 after ~2s
alog client 2                                  # response flag UT = upstream request timeout
```
**Explain:** without timeouts, a slow dependency ties up callers' threads and connections and failures spread upstream. For LLM servers set **generous** timeouts: streamed generations legitimately take minutes.

### I6. Retries
`/status/200,503` makes the backend randomly return 200 or 503, which simulates a flaky dependency.
```bash
k apply -f labs/istio/05-timeout.yaml          # (no retries)
codes "/status/200,503" 20                     # ~10 × 200, ~10 × 503
k apply -f labs/istio/06-retries.yaml
codes "/status/200,503" 20                     # ~20 × 200
k -n mesh-lab exec deploy/client -c istio-proxy -- pilot-agent request GET stats | grep -E "model.*upstream_rq_retry(_success)?:" | head
```
**Explain:** retries hide transient failures, but they **multiply load** (a retry storm during an outage) and **repeat side effects**. For LLM inference, retry only when the request never reached the model (`connect-failure`, `refused-stream`). Always bound retries with `perTryTimeout` and an overall `timeout`.

### I7. Fault injection (chaos testing)
```bash
k apply -f labs/istio/07-fault-injection.yaml
c -H "x-chaos: delay" http://model:8000/get    # 200 after ~3s
for i in 1 2 3 4 5 6; do c -H "x-chaos: abort" http://model:8000/get; done   # ~half 418
c http://model:8000/get                        # normal
```
**Explain:** prove that *your callers* handle slow or failing dependencies (their timeouts, fallbacks, retry budgets) before production proves it for you. It's injected by the sidecar, so there's no test code in the app. Combine with I5: inject a 3s delay against a 2s timeout and you get a 504, which is exactly what you want to verify.

### I8. Circuit breaking
```bash
k apply -f labs/istio/08-circuit-breaker.yaml
F() { k -n mesh-lab exec deploy/fortio -c fortio -- fortio load -loglevel Warning "$@" http://model:8000/get; }
F -c 1 -qps 0 -n 20 | grep "Code "             # 1 connection: all 200
F -c 4 -qps 0 -n 40 | grep "Code "             # 4 concurrent: some 503s
k -n mesh-lab exec deploy/fortio -c istio-proxy -- pilot-agent request GET stats | grep -E "model.*upstream_rq_pending_overflow"
alog fortio 3                                  # flag UO = upstream overflow
k apply -f labs/istio/02-subsets.yaml          # restore the normal DestinationRule afterwards
```
**Explain:** the caller **fails fast** instead of queueing behind an overloaded backend, so the backend recovers instead of collapsing. Outlier detection (also in that file) removes a pod that keeps returning 5xx from the load-balancing pool for a while. That's the mechanism that sidelines a GPU node with a bad card.

### I9. Traffic mirroring (shadowing)
```bash
k apply -f labs/istio/09-mirroring.yaml
versions 20                                    # users only ever see model-v1...
alog model-v2 10 | grep -c shadow              # ...but v2 received copies (host "...-shadow")
```
**Explain:** test a new model version on **real production traffic** with zero user impact. Compare latency and error rates of v2 in Grafana before giving it any real traffic. Watch out: mirrored requests still cost GPU time, and must not cause side effects (writes).

### I10. Authorization by workload identity (L7)
```bash
k apply -f labs/istio/10-authz.yaml
c  http://model:8000/hostname                  # 200: SA client is allowed
ci http://model:8000/hostname                  # 403: SA intruder is not
c  -X POST http://model:8000/post              # 403: only GET is allowed
c  http://model:8000/status/200                # 403: the DENY policy wins over ALLOW
alog model-v1 3                                # rbac_access_denied_matched_policy[...]
```
**Explain:** decisions use the **SPIFFE identity in the mTLS certificate**, not IP addresses (pod IPs are reused all the time). Evaluation order: CUSTOM → **DENY** → ALLOW; once any ALLOW policy exists, everything not allowed is denied. fortio is now also denied; add `cluster.local/ns/mesh-lab/sa/fortio` to the ALLOW list to re-run I8.

### I11. End-user authentication with JWT
```bash
k apply -f labs/istio/11-jwt.yaml
TOKEN=$(curl -s https://raw.githubusercontent.com/istio/istio/release-1.32/security/tools/jwt/samples/demo.jwt)
c http://model:8000/headers                                    # 403: /headers requires a valid JWT
c -H "Authorization: Bearer $TOKEN" http://model:8000/headers  # 200
c -H "Authorization: Bearer not.a.jwt" http://model:8000/headers   # 401: invalid token is rejected outright
c http://model:8000/hostname                                   # 200: other paths don't need one
```
**Explain:** `RequestAuthentication` *validates* tokens (signature against the issuer's JWKS, expiry) but doesn't require them. The `AuthorizationPolicy` (`notRequestPrincipals: ["*"]`) is what *requires* one. Policies can then use claims (`request.auth.claims[groups]`), e.g. per-tenant model access.

### I12. Ingress gateway
```bash
k apply -f labs/istio/12-ingress-gateway.yaml
k -n istio-ingress port-forward svc/istio-ingressgateway 8081:80 >/dev/null 2>&1 &
curl -s -H "Host: model.lab.local" localhost:8081/hostname      # 403?  ← I10's ALLOW policy doesn't include the gateway
```
Fix it as a real platform team would: add `cluster.local/ns/istio-ingress/sa/istio-ingressgateway` to the `principals` in `10-authz.yaml`, re-apply, then:
```bash
curl -s -H "Host: model.lab.local" localhost:8081/hostname      # model-v1
curl -s -H "Host: model.lab.local" localhost:8081/v2/hostname   # model-v2 (path prefix rewritten)
```
**Explain:** one shared, platform-owned entry point; teams attach routes. In production the gateway Service is an NLB, plus TLS (certificates via cert-manager) and rate limiting.

### I13. Egress control
```bash
c https://api.github.com ; c https://example.com              # both 200: by default the mesh allows any external host
k apply -f labs/istio/13-egress-lockdown.yaml
c https://api.github.com ; c https://example.com              # both 000/502: only known hosts allowed (REGISTRY_ONLY)
k apply -f labs/istio/14-egress-allow-github.yaml
c https://api.github.com ; c https://example.com              # github 200, example.com still blocked
```
**Explain:** an explicit allow-list for outbound traffic (data exfiltration, supply-chain calls). It's enforced in the sidecar, so a workload that bypasses its sidecar bypasses it too. Pair it with **Calico egress policy** at L3/L4 (lab C3) and, for strict environments, an **egress gateway** with fixed source IPs.

### I14. Observe all of the above in Grafana (AMP)
Grafana → **Explore** → Amazon Managed Prometheus:
```promql
# Requests per version and status code (I3 canary, I6 retries, I7 faults)
sum by (destination_version, response_code) (rate(istio_requests_total{cluster="llm-dev", destination_service_name="model"}[1m]))
# p95 latency per version (I5, I7)
histogram_quantile(0.95, sum by (le, destination_version) (rate(istio_request_duration_milliseconds_bucket{cluster="llm-dev", destination_service_name="model"}[2m])))
# Who calls whom, with the response flags (UO, UT, ...)
sum by (source_workload, destination_workload, response_flags) (rate(istio_requests_total{cluster="llm-dev", reporter="source"}[5m]))
```
**Envoy response flags worth memorising:** `UT` upstream timeout · `UO` overflow (circuit breaker) · `URX` retry limit exceeded · `UF` upstream connection failure · `UH` no healthy upstream · `NR` no route (e.g. egress lockdown) · `DC` downstream disconnected · `FI`/`DI` fault injected abort/delay.

**Clean up Part 1** before Part 2, so Calico results aren't mixed with Istio ones:
```bash
k delete -f labs/istio/ --ignore-not-found
pkill -f "port-forward svc/istio-ingressgateway" || true
```

---

## Part 2: Calico

### C1. What's already there
```bash
k get tigerastatus                                     # all AVAILABLE
k get tiers                                            # built-in tiers (default, kube-admin, ...)
k get globalnetworkpolicies.projectcalico.org          # deny-imds-workloads (from platform-baseline)
k get networkpolicy -A                                 # the llm namespace's default-deny + allow-list
c http://vllm-qwen.llm:8000/health                     # 000 after 10s: llm only accepts istio-ingress, apps, monitoring
```
Open **Whisker** (http://localhost:8082 via the tunnel) and filter on namespace `llm`: that request shows as **Denied**, with the policy that decided it. Keep Whisker open for the rest of Part 2.

### C2. Ingress default-deny (Kubernetes NetworkPolicy)
```bash
co http://model.mesh-lab:8000/get                      # 200 (Part 1 cleanup removed STRICT mTLS)
k apply -f labs/calico/01-ingress-default-deny.yaml
co http://model.mesh-lab:8000/get                      # 000 after 5s: dropped by Calico
c  http://model:8000/get                               # 200: same namespace is allowed
```
**Explain:** the moment *any* policy selects a pod for a direction, everything not explicitly allowed in that direction is dropped. Kubernetes NetworkPolicies are **allow-lists only**. Kubelet health probes keep working because traffic from the pod's own node is allowed.

### C3. Egress default-deny, and what breaks
```bash
k apply -f labs/calico/02-egress-default-deny.yaml
c http://model:8000/get                                # 000: DNS is now blocked ("Could not resolve host" without -s)
k -n mesh-lab rollout restart deploy/client
k -n mesh-lab get pods -l app=client -w                # new pod stuck at 1/2: istio-proxy can't reach istiod for config + certs
```
Fix with the minimum a meshed namespace needs:
```bash
k apply -f labs/calico/03-egress-allow-essentials.yaml
k -n mesh-lab get pods -l app=client -w                # becomes 2/2
c http://model:8000/get                                # 200
c https://example.com                                  # 000: no internet egress (not in the allow-list)
```
**Explain:** egress default-deny is where most real outages come from: DNS, the mesh control plane, the credential endpoint (`169.254.170.23` for Pod Identity, allowed in the `llm` namespace's baseline), and metrics. List each dependency explicitly.

### C4. Calico NetworkPolicy: ServiceAccount selectors, explicit Deny, order
```bash
ci http://model:8000/get                               # 200 so far: intruder is in the same namespace
k apply -f labs/calico/04-calico-serviceaccount-policy.yaml
ci http://model:8000/get                               # 000 timeout: denied at L4 by identity (ServiceAccount)
c  http://model:8000/get                               # 200
k get networkpolicies.projectcalico.org -n mesh-lab
```
**Compare with I10:** the same intruder got a **403** from Istio (L7, after mTLS) and now a **timeout** from Calico (L4, no connection at all). Use both: Calico also covers traffic Istio can't see (non-HTTP, pods without sidecars, NCCL).

### C5. Tiers: a security team's quarantine switch
```bash
k apply -f labs/calico/05-tier-quarantine.yaml
k get tiers                                            # "security" with order 100, evaluated before app policies
k -n mesh-lab label pod -l app=intruder quarantine=true
ci http://model:8000/get                               # 000: quarantined, whatever other policies say
k -n mesh-lab label pod -l app=intruder quarantine-     # lift the quarantine
```
**Explain:** tiers separate **who owns which rules**. The security or platform team owns a high-priority tier (incident response, compliance denies). App teams own the default tier. Kubernetes RBAC can restrict who may edit each tier. `Pass` hands a decision to the next tier, which is how a high-priority tier stays out of the way for normal traffic.

### C6. GlobalNetworkSet: reusable address lists
```bash
co -k https://8.8.8.8 ; co -k https://1.1.1.1         # both answer (mesh-outsider has no egress policy)
k apply -f labs/calico/06-global-networkset.yaml
co -k https://1.1.1.1                                  # 000: in the blocked set
co -k https://8.8.8.8                                  # still works
```
Now add `8.8.8.8/32` to `spec.nets` in the file and re-apply: it's blocked immediately, **without touching the policy**.
**Explain:** keep threat-intel ranges, partner CIDRs or "allowed SaaS ranges" in one place and reference them from many policies.

### C7. Staged policies: preview before enforcing
```bash
k apply -f labs/calico/07-staged-policy.yaml
c http://model:8000/get                                # still 200: staged = not enforced
```
In Whisker, open the client → model flows: the staged policy shows what it **would** do (a pending deny) next to the action actually enforced. When you're happy, apply the same spec as a real `NetworkPolicy` (`kind: NetworkPolicy`), and the 200 turns into a timeout.
**Explain:** this is how you roll out network policy in a busy production cluster without guessing: stage it, watch the flow logs for a day, then enforce.

### C8. Read the flow logs like an incident responder
In Whisker, filter **Action = Deny** for namespace `mesh-lab` and `mesh-outsider`, and match each denied flow to the lab that caused it (C2 outsider, C4 intruder, C5 quarantine, C6 blocked set). Each flow shows source, destination, port and the policy and tier that decided it. That's the first place to look when "the network is broken".

**Clean up Part 2:**
```bash
k delete -f labs/calico/ --ignore-not-found
k -n mesh-lab label pod -l app=intruder quarantine- 2>/dev/null; k -n mesh-lab rollout restart deploy
```

---

## Part 3: All layers at once

Re-apply a realistic combination and predict each result **before** running it:
```bash
k apply -f labs/istio/01-mtls-strict.yaml -f labs/istio/02-subsets.yaml -f labs/istio/06-retries.yaml -f labs/istio/10-authz.yaml
k apply -f labs/calico/01-ingress-default-deny.yaml -f labs/calico/04-calico-serviceaccount-policy.yaml
```
| Caller | Request | Your prediction | Layer |
|---|---|---|---|
| client | GET /hostname | | |
| client | POST /post | | |
| client | GET /status/200,503 | | |
| intruder | GET /hostname | | |
| outsider | GET /get | | |

(Answers: 200 · 403 Istio AuthZ · 403, because DENY on /status/* beats the retries · timeout, Calico SA deny before mTLS or AuthZ is reached · timeout, Calico namespace deny.)

---

## 4. Making a feature permanent (the GitOps way)

These labs use `kubectl apply` to learn quickly. Anything you want to keep goes through Git:
- **Mesh behaviour for vLLM** (timeouts, retries only on connect failure, outlier detection, an AuthorizationPolicy for `apps/llm-client`): add templates to `apps/vllm/chart/templates/` with per-environment values, then PR → dev → staging.
- **Platform-wide policies** (a quarantine tier, blocked-destination sets, egress lockdown for a namespace): add them to `gitops/charts/platform-baseline/templates/`, so every spoke gets them.
- **Production values** usually differ from these labs: much longer LLM timeouts, connection limits sized from load tests, and staged Calico policies before enforcing them.

## 5. Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| Istio `kubectl apply` hangs; pods start without sidecars | Control plane can't reach the webhook on 15017 | Node security group must allow TCP 15017 (Istio) and 5443 (Calico API server) from the control plane; the spoke module adds both |
| Everything times out right after default deny | DNS egress not allowed | Allow egress to kube-dns on 53 |
| S3 `NoCredentialsError` under default deny | Pod Identity agent (169.254.170.23:80) blocked | Allow egress to the Pod Identity agent |
| Prometheus targets down after STRICT mTLS | Non-mesh scraper sending plaintext | Metrics merging on :15020, or PERMISSIVE on the metrics port only |
| Streamed LLM responses cut off | Proxy route or idle timeouts | `timeout` on the VirtualService route; for very long streams also check idle timeouts |
| NCCL slow or hanging with a sidecar | Envoy proxying collective traffic | Don't inject training pods (`sidecar.istio.io/inject: "false"`, as in `k8s/20-ddp-train.yaml`), or exclude ports with `traffic.sidecar.istio.io/excludeOutboundPorts` |
| Policy "doesn't work" on a brand-new Karpenter node | `calico-node` not ready yet when the first pod starts | Brief window at node startup; check `kubectl -n calico-system get pods -o wide` and Whisker |
| Unexpected drops with both enforcers enabled | VPC CNI network policy **and** Calico both on | Pick one. Here, Calico (policy-only mode on top of VPC CNI) |
| Health probes fail after injection | Probe ports intercepted | Istio rewrites HTTP probes to the sidecar (:15021) by default; don't disable `rewriteAppHTTPProbe` |

Use a mesh for request/response services, not for collective communication. The training Job stays out of the mesh on purpose; Calico policy still applies to it.
