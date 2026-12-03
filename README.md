# EKS AI Platform

**Run open-source LLMs and AI coding agents on your own Kubernetes platform on AWS.** Everything is defined in this repo with Terraform and GitOps (Argo CD).

When you finish the [install guide](docs/install.md) you have:

- **Llama 3.1 8B Instruct** (or any Hugging Face model) served by **vLLM** on NVIDIA GPUs, through an **OpenAI-compatible API**
- an **LLM gateway** (LiteLLM) with per-team API keys, rate limits and budgets
- a **chat UI** (Open WebUI) for the model
- **on-demand coding agents**: each task gets a fresh **Firecracker microVM**, the model writes and runs Python inside it, and the VM is destroyed afterwards
- **dev and staging environments**, where every change ships by pull request: dev first, then staging
- central **metrics and dashboards** (Amazon Managed Prometheus + Grafana), mTLS and default-deny networking (Istio + Calico), and GPU job queues (Kueue)

```
                                  GitHub (this repo, your fork)
                                            │  Argo CD pulls
   ┌──────────────── platform-hub cluster ──┴───────────────────────┐
   │  Argo CD  ·  Grafana  ──▶  Amazon Managed Prometheus  ◀── metrics from every cluster
   └───────────────┬───────────────────────────────┬────────────────┘
                   │ deploys                         │ deploys
   ┌───────────────▼──── llm-dev ───────────────┐  ┌──▼──── llm-staging ─────────────┐
   │ Open WebUI ─┐                              │  │ same platform,                  │
   │ your apps  ─┼─▶ LLM gateway ─▶ vLLM (GPU)  │  │ promoted versions only          │
   │ agents     ─┘   (keys, limits)  Llama 3.1  │  │                                 │
   │   └─ each run in its own Firecracker microVM│  │                                 │
   │ Karpenter · Calico · Istio · Kueue · S3    │  │                                 │
   └────────────────────────────────────────────┘  └─────────────────────────────────┘
```

> **This is a learning and lab platform, not a production service.** It's built with production patterns (least privilege, no stored credentials, immutable model artifacts, PR-based promotion), but it uses lab defaults such as a single region and a local Grafana admin password. Run it in a dedicated AWS account.

---

## Quick start

> **Cost:** about **$2–4 per hour** while everything runs (3 EKS clusters, 1–3 GPU nodes, 1 microVM node). [How to pause or tear down](docs/install.md#costs).

1. **Check the prerequisites:** an AWS account (us-east-1) with GPU quota, a Hugging Face token with access to Llama 3.1, and a GitHub fork of this repo. Details: [install guide → Before you start](docs/install.md#before-you-start).
2. **Point the repo at your fork:**
   ```bash
   git clone https://github.com/<you>/eks-ai-platform.git && cd eks-ai-platform
   export GITOPS_REPO_URL=https://github.com/<you>/eks-ai-platform.git
   python3 scripts/gen_bootstrap.py      # then also set gitops_repo_url in infra/hub/variables.tf
   git commit -am "Point GitOps at my fork" && git push
   ```
3. **Build the platform with Terraform**, in this order (state bucket → shared → dev and staging → hub):
   ```bash
   (cd infra/bootstrap-state && terraform init && terraform apply)
   export TF_STATE_BUCKET=$(terraform -chdir=infra/bootstrap-state output -raw state_bucket)
   for s in shared envs/dev envs/staging hub; do
     (cd infra/$s && terraform init -backend-config="bucket=$TF_STATE_BUCKET" && terraform apply)
     # after "shared": set the Hugging Face token (install guide, Step 4)
   done
   for s in envs/dev envs/staging hub; do $(terraform -chdir=infra/$s output -raw configure_kubectl); done   # contexts dev, staging, hub
   ```
   Follow the [install guide](docs/install.md) for the exact steps and checks. This block is only an overview.
4. **Wait for Argo CD** to install everything else (~20 min): `kubectl --context hub -n argocd get applications -w`
5. **Chat with the model:**
   ```bash
   kubectl --context dev -n apps port-forward svc/open-webui 8081:80     # open http://localhost:8081
   ```
6. **Run a coding agent in a microVM:**
   ```bash
   python3 scripts/agent_run.py "How many prime numbers are there below 1,000,000? Compute it, don't guess."
   ```
   ```
   [   1.5s] Provisioning  claiming sandbox from pool agent-exec-kata-fc
   [   3.0s] Running       sandbox ready in 1.2s
     step 1: run_python   (model 2.1s, exec 640ms, exit 0)
   [  12.4s] Succeeded
   RESULT: There are 78,498 primes below 1,000,000.
   ```

---

## Documentation

Read them in roughly this order:

| Guide | What it covers |
|---|---|
| **[Install guide](docs/install.md)** | Prerequisites, step-by-step build, verification, costs, teardown, install troubleshooting |
| [Day-2 operations](docs/promotion.md) | How to change anything by PR and promote it dev → staging; hands-on exercises (load tests, distributed training, Kueue) |
| [Models](docs/models.md) | Publish a Hugging Face model to the private registry, serve it with vLLM, promote it, roll it back, rotate the token |
| [LLM gateway](docs/llm-gateway.md) | One OpenAI-compatible endpoint with per-tenant keys, rate limits and budgets (LiteLLM); add tenants and models |
| [Coding agents](docs/agents.md) | The `AgentRun` controller, Firecracker microVMs with Kata Containers, warm pools, demos, SLOs, runbook |
| [Sandbox isolation](docs/sandbox-isolation.md) | Background: how runc, gVisor, Kata and Firecracker isolate untrusted code, network isolation, warm pools, SLOs |
| [Networking labs](docs/networking-labs.md) | Istio (mTLS, canaries, retries, AuthZ, JWT, egress) and Calico (default-deny, tiers, staged policies) one feature at a time |
| [Slow-model troubleshooting](docs/troubleshooting-slow-models.md) | Step-by-step runbook: TTFT vs ITL, queueing, KV cache, GPU, cold starts |

---

## How it works

**Terraform builds the foundation (Day 0–1) only.** That means VPCs, EKS, the Karpenter controller, IAM roles (Pod Identity), RDS for the gateway, the S3 model registry, Secrets Manager, Amazon Managed Prometheus, and Argo CD. Each environment has its own encrypted Terraform state.

**Argo CD installs everything else from Git (Day 2).** ApplicationSets (generated by `scripts/gen_bootstrap.py`) combine each environment's version file with each cluster's `env` label. Every add-on and app gets one Application per cluster, pinned to that environment's versions. To promote a change, open a PR that copies it from the dev file to the staging file.

**No credentials are stored anywhere.**
- Argo CD reaches the spokes through an IAM role chain and EKS Access Entries.
- Prometheus, Grafana, vLLM and the ingest job use Pod Identity.
- The gateway connects to RDS with IAM authentication.
- Tenant keys are generated inside the cluster.
- The Hugging Face token can only be read by the External Secrets sync role.

**How a model gets served:**
1. A catalog PR pins a model to an exact Hugging Face commit.
2. An ingest job copies the model into an immutable S3 registry with checksums.
3. vLLM pods load it from S3 at startup and never see the token.
4. Staging serves the exact artifact that dev validated.

**How an agent run works:** an `AgentRun` custom resource asks for a task.
1. A leader-elected controller claims a pre-booted microVM from a warm pool.
2. It loops: the model picks a tool through the gateway, and the code runs inside the VM.
3. The controller checkpoints progress in `.status`.
4. When the run finishes, the VM is deleted.

The sandbox has no credentials and no network access, so code that breaks out of the agent's intended behavior finds nothing to steal and nowhere to send it.

---

## Repository layout

| Path | What's in it |
|---|---|
| `infra/bootstrap-state/` | One-time S3 + KMS bucket for Terraform state |
| `infra/shared/` | KMS key, Hugging Face token secret (container only), S3 model registry |
| `infra/modules/eks-spoke/` | Reusable workload cluster: VPC, EKS, Karpenter, IAM roles, gateway RDS, microVM node group |
| `infra/envs/dev/`, `infra/envs/staging/` | Per-environment roots that call the module, each with its own state |
| `infra/hub/` | Hub cluster, AMP, Argo CD, cross-cluster identity, cluster secrets |
| `gitops/envs/<env>/addons.yaml` | **Add-on versions per environment** (what you promote) |
| `gitops/bootstrap/` | Generated ApplicationSets. Edit `scripts/gen_bootstrap.py`, not these files |
| `gitops/addons/` | Helm values for third-party add-ons (Calico, Istio, Prometheus, Kata) |
| `gitops/charts/` | Platform charts: Karpenter NodePools, baseline policies, Kueue config, sandboxes, secrets, mesh playground |
| `apps/vllm/` | vLLM model server chart + per-environment values (model, image, replicas) |
| `apps/model-ingest/` | Model catalog and the ingest job (Hugging Face → S3 registry) |
| `apps/llm-gateway/` | LiteLLM gateway: tenants, limits, Valkey, DB bootstrap, network policy |
| `apps/open-webui/` | Chat UI, calling the gateway with its own tenant key |
| `apps/agent-platform/` | `AgentRun` CRD, controller, in-VM executor, warm pools, alerts |
| `k8s/` | Manual exercises: DDP training job, serving a fine-tuned model, Kueue job, network test clients |
| `labs/` | Istio and Calico exercise manifests for [networking-labs.md](docs/networking-labs.md) |
| `scripts/` | `agent_run.py` (agent CLI), `llm_probe.py` (latency probe), `load_test.py`, `sandbox_claim_bench.py`, `gen_bootstrap.py`, tool installer |
| `training/` | `train_ddp.py`, a PyTorch DDP fine-tuning script |
| `.github/` | PR validation workflow and CODEOWNERS |

## Using a different model

vLLM serves most Hugging Face models. To switch:
1. Add the model to `apps/model-ingest/envs/dev/values.yaml`, pinned to its 40-character commit SHA.
2. Point `apps/vllm/envs/dev/values.yaml` at the new registry path, and size the GPU resources for it.
3. Add the model to the gateway's `model_list` and to the tenants that may use it.

[models.md](docs/models.md) walks through each step. Models without a gated license don't need a Hugging Face token. For larger models, raise `gpu` in the vLLM values and `gpuLimit` in `gitops/charts/karpenter-nodepools`.

## Contributing

Open a PR. The `validate` workflow must pass: secret scan, Terraform validate, generated files up to date, and every chart rendering for every environment. Install the pre-commit hook (`pre-commit install`) to catch secrets locally.
