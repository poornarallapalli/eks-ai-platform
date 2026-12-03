# Runbook: a model is slow. Find out why, step by step

Work from the outside in. Each step either finds the problem or **rules out a layer**, so you never guess.

```
 user ─▶ Open WebUI / gateway ─▶ Istio sidecar ─▶ vLLM: queue → prefill → decode ─▶ GPU ─▶ node
         step 2                   step 2           steps 4–6                         step 7   step 3, 8
```

**Vocabulary** (use these words in incidents and reviews):

| Term | Meaning | Mostly driven by |
|---|---|---|
| **TTFT**: time to first token | Wait before the answer starts | Queueing + **prefill** (processing the whole prompt) |
| **ITL**: inter-token latency | Gap between streamed tokens | **Decode**: GPU memory bandwidth, batch size |
| **Queue time** | Waiting for a free slot | Capacity: replicas, KV cache, max concurrent sequences |
| **Cold start** | Pod created → Ready | Weight copy, model load, CUDA graph capture |

**Expected numbers for our dev setup** (Llama 3.1 8B, BF16, 1× L4 on g6.2xlarge):
- **Decode ceiling:** each token reads all ~16 GB of weights at ~300 GB/s, so about 53 ms → **roughly 15–19 tok/s per request at best**. 60 ms ITL is normal for this hardware, not a bug.
- **Aggregate:** batching raises the total (many requests together) but not the speed of a single stream.
- **A10G (g5) is ~600 GB/s**, so expect about 2× faster decode there.

---

## Step 0: Set up (once per session)

```bash
cd eks-ai-platform            # your clone
CTX=dev; NS=llm; MODEL=llama-3.1-8b
POD=$(kubectl --context $CTX -n $NS get pod -l app=vllm-qwen -o jsonpath='{.items[0].metadata.name}'); echo $POD
kubectl --context $CTX -n $NS port-forward svc/vllm-qwen 8000:8000 >/dev/null 2>&1 &
sleep 2 && curl -s localhost:8000/v1/models | python3 -m json.tool | grep '"id"'
```
**Why:** every later command needs the pod name and a direct path to vLLM that skips the UI.

---

## Step 1: Measure the symptom (never troubleshoot "it feels slow")

```bash
python3 scripts/llm_probe.py --model $MODEL                      # 1 request, nothing else in the way
```
Example output:
```
concurrency=1  : ok=4 err=0  TTFT p50=0.12s p95=0.15s  ITL p50=58ms p95=61ms  per-request 17.1 tok/s  E2E p95=15.2s ...
```
**Read it:**
- **ITL ~55–65 ms, ~17 tok/s:** the model runs at hardware speed. If users still say it's slow, it's load (step 6), long prompts (step 5) or the path (step 2).
- **ITL much higher than expected with 1 request:** something on the pod or GPU is wrong (steps 3, 7, 8, 9).
- **TTFT high with 1 short request:** cold caches, CPU starvation, or a config problem (steps 8, 9).
- **Errors or timeouts:** go to step 3.

Save this line. It's your **baseline**, and every fix is proven by re-running the exact same command.

---

## Step 2: Is it the model or the path to it?

Compare **what the client sees** with **what vLLM measured**:
```bash
# vLLM's own end-to-end latency (server side): average over its lifetime
curl -s localhost:8000/metrics | grep -E '^vllm:e2e_request_latency_seconds_(sum|count)'
```
In Grafana (AMP), Istio's view of the same requests, measured at the sidecar:
```promql
histogram_quantile(0.95, sum by (le) (rate(istio_request_duration_milliseconds_bucket{destination_workload="vllm-qwen"}[5m])))
```
**Read it:**
- **The probe (direct) is fast but Open WebUI is slow:** the problem is in the UI or gateway. Common causes:
  - tool calling (extra round trips, as we saw);
  - a huge chat history being resent every time;
  - Open WebUI generating titles and tags with the same model.

  Test in a **new chat with tools off**.
- **Istio duration much higher than vLLM's:** check the sidecar's CPU (step 8) and network policy retries.
- **Both slow:** it's the model server. Go on to step 3.

---

## Step 3: Is the pod healthy, and where is it running?

```bash
kubectl --context $CTX -n $NS get pod $POD -o wide                       # READY 2/2, RESTARTS 0?
kubectl --context $CTX -n $NS describe pod $POD | sed -n '/Events/,$p'   # OOMKilled, probe failures, evictions
NODE=$(kubectl --context $CTX -n $NS get pod $POD -o jsonpath='{.spec.nodeName}')
kubectl --context $CTX get node $NODE -L node.kubernetes.io/instance-type,karpenter.sh/capacity-type,topology.kubernetes.io/zone
kubectl --context $CTX -n $NS get pods -l app=vllm-qwen -o wide          # all replicas: same instance type?
```
**Read it:**
- **Restarts or `OOMKilled`:** the container memory limit is too low. Raise `resources.memoryLimit` with a PR.
- **Readiness flapping:** the pod drops out of the Service, so traffic piles onto fewer replicas.
- **Instance type differs between replicas** (g6 vs g5 vs g6e): per-pod latency differs by up to 2×. Fix: pin the instance type for this model in its NodePool or values.
- **Spot capacity** (dev): interruptions cause restarts and cold starts.

---

## Step 4: What does vLLM say about itself? (logs)

vLLM prints a status line about every 10 seconds while it's busy:
```bash
kubectl --context $CTX -n $NS logs $POD -c vllm --since=15m | grep -E "throughput|Running|Waiting|KV cache|preempt" | tail -20
```
Example:
```
Avg prompt throughput: 850.3 tokens/s, Avg generation throughput: 132.4 tokens/s, Running: 8 reqs, Waiting: 3 reqs, GPU KV cache usage: 97.1%, Prefix cache hit rate: 12.0%
```
**Read it:**
- **`Waiting` above 0 for a long time:** requests are queueing. That's capacity, not speed (step 6).
- **`KV cache usage` near 100%:** no room for more concurrent requests; vLLM queues or preempts them (step 5).
- **Prompt throughput much higher than generation:** long prompts dominate (RAG, chat history), so TTFT suffers.

Also check what vLLM decided at **startup**:
```bash
kubectl --context $CTX -n $NS logs $POD -c vllm | grep -iE "maximum concurrency|KV cache|# GPU blocks|cuda graph|enforce|max_model_len|dtype" | head -15
```
`Maximum concurrency for 16384 tokens per request: 2.1x` means only about 2 **full-length** requests fit in the KV cache at once.

---

## Step 5: Scheduler internals (metrics)

```bash
curl -s localhost:8000/metrics | grep -v '^#' | grep -E \
 'vllm:(num_requests_running|num_requests_waiting|kv_cache_usage_perc|gpu_cache_usage_perc|num_preemptions_total|prefix_cache_(hits|queries)_total)'
# names differ slightly between vLLM versions; if empty:  curl -s localhost:8000/metrics | grep '^vllm:' | cut -d'{' -f1 | sort -u
```
**Read it:**

| Signal | Means | Fix (always via a values PR, then re-measure) |
|---|---|---|
| `num_requests_waiting` > 0 sustained | Not enough capacity | More `replicas`; autoscale on this metric (not CPU) |
| KV cache ≥ 90% **and** `num_preemptions_total` rising | Requests evicted and recomputed, so everyone slows | Lower `maxModelLen` (if real prompts are shorter); raise `gpuMemoryUtilization` (max ~0.95); `--kv-cache-dtype=fp8`; bigger GPU |
| Low prefix-cache hits with a shared long system prompt | Recomputing the same prefix every time | `--enable-prefix-caching` (on by default in recent vLLM; check the startup log) |
| High TTFT only for long prompts | Prefill-bound | Chunked prefill (default in recent vLLM); tune `--max-num-batched-tokens`; shorten RAG context or chat history |

---

## Step 6: Reproduce under load: where does it break?

```bash
python3 scripts/llm_probe.py --model $MODEL --sweep 1,4,8,16 --max-tokens 200
```
Example:
```
concurrency=1  : TTFT p95=0.15s  ITL p50=58ms  per-request 17.1 tok/s  aggregate  17 tok/s
concurrency=4  : TTFT p95=0.30s  ITL p50=62ms  per-request 15.9 tok/s  aggregate  62 tok/s
concurrency=8  : TTFT p95=0.55s  ITL p50=70ms  per-request 14.0 tok/s  aggregate 110 tok/s
concurrency=16 : TTFT p95=9.80s  ITL p50=75ms  per-request 13.1 tok/s  aggregate 118 tok/s   ← knee
```
**Read it:**
- **Aggregate tok/s keeps rising and ITL rises slowly:** batching is working.
- **TTFT jumps at some level (the "knee") while aggregate stops growing:** that's this replica's capacity. Re-run step 5 *during* the sweep and you'll see `Waiting` > 0 and KV cache near 100%.
- **Your capacity plan comes from this:** e.g. 8 concurrent requests per replica within a 1s TTFT target. Expected peak concurrency ÷ 8 = replicas.

Long-prompt variant (tests prefill):
```bash
python3 scripts/llm_probe.py --model $MODEL -c 4 --prompt-words 3000 --max-tokens 100
```

---

## Step 7: The GPU itself

```bash
kubectl --context $CTX -n $NS exec $POD -c vllm -- nvidia-smi
kubectl --context $CTX -n $NS exec $POD -c vllm -- nvidia-smi dmon -s pucm -c 15     # run DURING a sweep from step 6
kubectl --context $CTX -n $NS exec $POD -c vllm -- nvidia-smi -q -d PERFORMANCE | grep -A12 "Clocks Event Reasons"
```
**Read it** (`dmon` columns):
- **`sm` / `mem` high during load:** the GPU is the bottleneck. You're at the hardware limit: quantize (FP8/AWQ roughly doubles decode speed), use speculative decoding, or move to g5 / g6e / H100.
- **`sm` low while requests wait:** the GPU is starved. The bottleneck is CPU, the scheduler config or the client (steps 8, 9).
- **Memory nearly full but `sm` low:** normal for vLLM. It pre-allocates the KV cache, so memory use is *not* a load signal.
- **Clock event reasons show HW slowdown / thermal / power cap active:** a sick or overheating GPU. Cordon and drain the node; Karpenter replaces it.
  ```bash
  kubectl --context $CTX cordon $NODE
  kubectl --context $CTX drain $NODE --ignore-daemonsets --delete-emptydir-data
  ```

---

## Step 8: CPU and memory on the pod (often missed)

```bash
kubectl --context $CTX -n $NS top pod $POD --containers                     # vllm and istio-proxy CPU/memory
kubectl --context $CTX -n $NS exec $POD -c vllm -- cat /sys/fs/cgroup/cpu.stat   # nr_throttled / throttled_usec rising?
```
PromQL:
```promql
rate(container_cpu_cfs_throttled_periods_total{namespace="llm",container=~"vllm|istio-proxy"}[5m])
  / rate(container_cpu_cfs_periods_total{namespace="llm",container=~"vllm|istio-proxy"}[5m])
```
**Read it:**
- **Throttling above ~5–10%:** tokenization, scheduling and streaming slow down, and the GPU waits. Raise the CPU request, or remove the CPU limit for the vllm container (common practice for inference).
- **istio-proxy near its CPU limit:** streaming responses through Envoy cost CPU. Raise the sidecar's resources with the `sidecar.istio.io/proxyCPU` annotation.

---

## Step 9: Did something change? (most real incidents)

```bash
git log --oneline -10 -- apps/vllm/                                        # recent deploys
git diff HEAD~3 -- apps/vllm/envs/$CTX/values.yaml                          # what changed
kubectl --context $CTX -n $NS get deploy vllm-qwen -o jsonpath='{.spec.template.spec.containers[?(@.name=="vllm")].args}' | tr ',' '\n'
kubectl --context hub -n argocd get application vllm-llm-$CTX -o jsonpath='{.status.sync.revision}{"\n"}'   # which commit is live
```
Look for:
- an `--enforce-eager` flag, which disables CUDA graphs and makes decode much slower;
- a changed `maxModelLen` or `gpuMemoryUtilization`, which shrinks the KV cache;
- a new image tag (vLLM performance changes between releases);
- a new model revision;
- fewer replicas.

**If a change lines up with when it got slow, roll back first (`git revert` → PR) and investigate after.**

---

## Step 10: Fix one thing, prove it, record it

1. Change **one** setting in the env's values file, then PR → merge.
2. Re-run the **same** step 1 and step 6 commands.
3. Put before and after numbers in the PR description: TTFT p95, ITL p50, per-request and aggregate tok/s, and the knee concurrency.
4. If it worked in dev, promote with the same PR flow to staging.

---

## Special case: slow only right after a deploy or scale-up (cold start)

```bash
kubectl --context $CTX -n $NS get pod $POD -o jsonpath='{.metadata.creationTimestamp}{"  ready: "}{.status.conditions[?(@.type=="Ready")].lastTransitionTime}{"\n"}'
kubectl --context $CTX -n $NS logs $POD -c fetch-model | tail -3              # S3 copy time + size
kubectl --context $CTX -n $NS logs $POD -c vllm | grep -iE "loading took|model weights took|graph capturing|init engine" 
```
Typical breakdown: node start (1–3 min) + image pull (vLLM image is ~10 GB) + weight copy from S3 + load into the GPU + CUDA graph capture.

Production fixes:
- keep warm spare capacity (`minReplicas`, Karpenter warm or over-provisioned nodes);
- pre-cache images on nodes (Bottlerocket data-volume snapshots);
- stream weights straight from S3 into GPU memory, or keep a node-local cache;
- scale *before* the queue builds: autoscale on `num_requests_waiting`.

---

## Quick decision table

| What you see | Most likely cause | Go to |
|---|---|---|
| Fast via port-forward, slow in UI | UI or gateway: tools, history, extra calls | 2 |
| ITL ≈ 50–65 ms on L4 with 1 request | Normal: hardware limit | 7 (quantize / bigger GPU) |
| TTFT jumps with more users | Queueing, capacity | 5, 6 |
| KV cache ~100% + preemptions | Context too long / cache too small | 5 |
| GPU `sm` low, requests waiting | CPU throttling / config | 8, 9 |
| One replica slower than others | Different GPU type / sick GPU | 3, 7 |
| Slow since a deploy | Config regression | 9 (roll back) |
| Slow only after scale-up | Cold start | Special case |

## What production adds (so this is a dashboard, not kubectl)

- **DCGM exporter:** per-GPU utilisation, memory bandwidth, clocks and throttle reasons, Xid errors in Prometheus.
- **A vLLM Grafana dashboard** per model: TTFT, ITL, queue, KV cache, preemptions, tokens/s.
- **SLO alerts** on TTFT p95, ITL p95 and queue time per model.
- **Autoscaling on `num_requests_waiting`** (KEDA/HPA with a Prometheus metric).
- **Gateway request logs and traces** with per-request breakdown and the team or key that sent it.
- **A continuous benchmark** (the step 6 sweep) in CI on every image or model PR, so regressions are caught before merge.
