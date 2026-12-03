# Models: publish, serve, promote and roll back

Every change is a reviewed PR. No human reads a secret, copies a model by hand, or runs `kubectl apply`.

```
                       infra/shared  (would be a security / shared-services account)
 ┌──────────────────────────────────────────────────────────────────────────────────────────┐
 │ KMS key (rotation on) ─▶ Secrets Manager llm-lab/hf-token   value set ONCE by the owner;   │
 │                          resource policy DENIES GetSecretValue to everyone except          │
 │                          llm-*-external-secrets roles (admins included)                    │
 │ Model registry s3://llm-lab-model-registry-<acct>/models/<name>/<revision>/                │
 │   versioned · deletes denied · only llm-*-model-ingest may write · TLS only                │
 └──────────────────────────────────────────────────────────────────────────────────────────┘
        ▲ token (dev only)                    ▲ publish (dev only)          ▲ read-only (every env)
 External Secrets ─▶ Secret hf-token ─▶ ingest Job (Argo CD, from      vLLM initContainer: refuses to
 (Pod Identity)       in llm (dev)       Git model catalog, pinned SHA)  start without _COMPLETE
```

| Rule | How it's enforced |
|---|---|
| Secret values never in Git, Terraform state, CI or terminals | Terraform creates the secret **container**; the owner sets the value once; gitleaks in CI + pre-commit |
| Least privilege | Separate role per job: ESO reads `llm-lab/*` only; ingest writes the registry only; serving reads only. Staging never gets the token |
| Defence in depth | IAM allow **and** resource-policy deny **and** KMS key policy; every secret access is in CloudTrail for audit |
| Immutable, pinned artifacts | 40-char commit SHA (chart rejects branches), SHA-256 manifest, S3-verified checksums, deletes denied |
| Promote the same artifact | Staging points at the exact registry path dev validated. Nothing is copied or re-downloaded |
| Everything by PR | 3 PRs below. CODEOWNERS review on staging, shared infra and modules |

**A model change takes three PRs:** ① publish the model to the registry → ② deploy it to dev → ③ promote it to staging.

The [install guide](install.md) already did this for **Llama 3.1 8B Instruct**: it is in the dev catalog (`apps/model-ingest/envs/dev/values.yaml`) and served in dev (`apps/vllm/envs/dev/values.yaml`). Use this runbook to add another model, move to a new revision, or understand how the pieces fit.

---

## 0. What's in place (from the install)

| Piece | Where | What it does |
|---|---|---|
| KMS key, secret `llm-lab/hf-token`, model registry bucket | `infra/shared/` | The secret has a resource policy that denies `GetSecretValue` to everyone except `llm-*-external-secrets` roles. The registry is versioned, denies deletes, and only `llm-*-model-ingest` may write |
| `llm/model-ingest` role (dev only, `model_ingest_enabled = true`), read-only `llm/vllm` role | `infra/modules/eks-spoke/` | Least privilege per job. Staging never gets the token |
| External Secrets add-on + `ClusterSecretStore` + `ExternalSecret hf-token` (dev only) | `gitops/envs/<env>/addons.yaml`, `gitops/charts/secrets-config/` | Syncs the token into `llm/hf-token` in dev |
| Model catalog + ingest Job | `apps/model-ingest/` | Argo CD runs an idempotent Job per catalog entry |
| vLLM chart `modelSource.path` + `fetch-model` init container | `apps/vllm/chart/` | Copies the artifact from the registry and refuses to start without `_COMPLETE` |
| gitleaks in CI and pre-commit | `.github/workflows/validate.yaml`, `.pre-commit-config.yaml` | Keeps credentials out of Git |

**Hugging Face identity.** For anything beyond a personal lab, use an organisation-owned service account on huggingface.co instead of a personal account, so nothing breaks when a person leaves. Accept each gated model's license from that identity, and create a **fine-grained** token with read access only to the repos you need, with an expiry.

**Check the secret controls:**
```bash
aws secretsmanager describe-secret --secret-id llm-lab/hf-token \
  --query '{name:Name,kms:KmsKeyId,changed:LastChangedDate,tags:Tags}'      # metadata: allowed
aws secretsmanager get-secret-value --secret-id llm-lab/hf-token            # value: AccessDenied, even as admin
kubectl --context dev -n llm get externalsecret hf-token                    # SecretSynced / True
```
**If `SecretSynced` fails:** run `kubectl --context dev -n llm describe externalsecret hf-token`.
- `AccessDenied … kms` → the dev Terraform apply is missing or out of date.
- `AccessDenied … GetSecretValue` → the role name doesn't match `llm-*-external-secrets`.

## ① Publish the model: catalog PR (Argo CD runs the ingest Job)

**1. Resolve the immutable revision.** Model metadata is public, so no token is needed:
```bash
curl -s https://huggingface.co/api/models/meta-llama/Llama-3.1-8B-Instruct/revision/main | python3 -c 'import json,sys;print(json.load(sys.stdin)["sha"])'
```
(If that returns an auth error, open the model's **Files and versions → History** page and copy the full 40-character commit SHA.)

**2. Add it to the catalog.** Append an entry to `apps/model-ingest/envs/dev/values.yaml` (keep the existing ones, so rollback stays possible):
```yaml
models:
  - name: llama-3.1-8b-instruct
    repo: meta-llama/Llama-3.1-8B-Instruct
    revision: <40-char SHA from step 1>
```
```bash
git checkout -b publish-llama-3.1-8b-instruct
git commit -am "models: publish meta-llama/Llama-3.1-8B-Instruct@<sha8>" && git push -u origin HEAD && gh pr create --fill
```
The PR is the approval record: who asked for which model, at which exact revision, and who approved it. The chart refuses anything that isn't a 40-character SHA. Merge.

**3. Watch Argo CD run it** (~10–15 min, on a CPU node):
```bash
kubectl --context dev -n llm get jobs -l app.kubernetes.io/name=model-ingest -w
kubectl --context dev -n llm logs -f -l app.kubernetes.io/name=model-ingest
#   meta-llama/Llama-3.1-8B-Instruct@<sha>: N files -> s3://llm-lab-model-registry-<acct>/models/llama-3.1-8b-instruct/<sha>/
#   model-00001-of-00004.safetensors  4.98 GB  sha256=…
#   PUBLISHED s3://…
```
**4. Verify the artifact and its protections:**
```bash
REG=$(terraform -chdir=infra/shared output -raw model_registry_bucket); P=models/llama-3.1-8b-instruct/<sha>
aws s3 ls s3://$REG/$P/                                     # safetensors, config, tokenizer, MANIFEST.json, _COMPLETE
aws s3 cp s3://$REG/$P/MANIFEST.json - | head -20
aws s3 rm s3://$REG/$P/config.json                          # AccessDenied: published artifacts are immutable
```
**If the Job fails:** `kubectl --context dev -n llm describe job -l app.kubernetes.io/name=model-ingest`.
- `401/403 gated` → the license isn't accepted, or the token's scope is too narrow.
- `AccessDenied PutObject` → the dev Terraform apply is missing, or the role name doesn't match `llm-*-model-ingest`.

To retry, delete the failed Job; Argo CD recreates it. It's idempotent and skips the model if it's already published.

## ② Deploy to dev: values PR

Set the model block in `apps/vllm/envs/dev/values.yaml`. This is what dev runs for Llama 3.1 8B. For another model, change the path, `servedModelName`, context length, resources and tool-call parser to match it:
```yaml
# What DEV runs. Every line here is reviewed; Argo CD applies it.
image:
  tag: v0.34.0
replicas: 1

# Llama 3.1 8B Instruct from the shared model registry (immutable, pinned, published by PR ①)
model: meta-llama/Llama-3.1-8B-Instruct            # informational
modelSource:
  path: models/llama-3.1-8b-instruct/<40-char SHA>
servedModelName: llama-3.1-8b
maxModelLen: 16384             # KV ≈ 128 KB/token (32 layers × 8 KV heads × 128 dim × 2 (K,V) × 2 B)
gpuMemoryUtilization: "0.92"
resources:
  cpu: "4"
  memory: 24Gi                 # → Karpenter picks g6.2xlarge (L4 24 GB, 32 GiB RAM)
  memoryLimit: 28Gi
  gpu: 1
extraArgs:
  - --enable-auto-tool-choice
  - --tool-call-parser=llama3_json
  - --chat-template=/vllm-workspace/examples/tool_chat_template_llama3.1_json.jinja
```
Remove `--tool-call-parser=hermes` / `--reasoning-parser=qwen3`. The registry bucket name is **not** in this file; Argo CD injects it.
```bash
git checkout -b vllm-dev-llama31
helm template t apps/vllm/chart -f apps/vllm/envs/dev/values.yaml --set modelRegistry=x | grep -E "fetch-model|--model|served|max-model|chat-template"
git commit -am "vllm(dev): Llama 3.1 8B Instruct @ <sha8>" && git push -u origin HEAD && gh pr create --fill   # → merge
```
**Watch:**
```bash
kubectl --context dev get nodeclaims -w                                  # g6.2xlarge
kubectl --context dev -n llm get pods -l app=vllm-qwen -w                # Init:0/1 → PodInitializing → 2/2 Running
kubectl --context dev -n llm logs -f deploy/vllm-qwen -c fetch-model
kubectl --context dev -n llm logs -f deploy/vllm-qwen -c vllm | grep -iE "loading|KV cache|concurrency|Uvicorn"
```
Rolling update with `maxUnavailable: 0`: Qwen serves until Llama is Ready.
**Release gate:** all of these must pass before you open the staging PR:
- [ ] `/v1/models` lists `llama-3.1-8b`.
- [ ] Open WebUI (dev): new chat with **llama-3.1-8b**; a few real prompts and one tool-calling prompt.
- [ ] Load test:
  ```bash
  python3 scripts/load_test.py --url http://localhost:8000/v1/chat/completions --model llama-3.1-8b --concurrency 8 --requests 32
  ```
  Record TTFT p50/p95 and tokens/s in the PR.
- [ ] Grafana: no error-rate increase; KV-cache usage under load; note cold-start time (pod created → Ready).

## ③ Promote to staging: values PR only

Nothing is copied: staging reads the **same immutable registry path** that dev validated.
```bash
git checkout main && git pull && git checkout -b vllm-staging-llama31
# apps/vllm/envs/staging/values.yaml: the same model block as dev (same modelSource.path), staging's replicas
#   (staging = on-demand GPUs, max 2; keep pdb.enabled: true)
git commit -am "vllm(staging): promote Llama 3.1 8B @ <sha8> (dev validation: <PR link + numbers>)"
git push -u origin HEAD && gh pr create --fill
```
CODEOWNERS approval is required. Staging rolls one pod at a time with a PDB, so there's no downtime. Repeat the release gate on staging.

## Rollback

`git revert <merge commit of ② or ③>` → PR → merge. The previous model's artifact is still in the registry, because nothing can delete it, so rollback is just a values change.

## Operating it

**Rotate the Hugging Face token** (every 90 days, on leaver events, or immediately on suspected exposure):
1. Create a new token for the service identity.
2. The owner runs `put-secret-value` (same as [install Step 4](install.md#step-4-shared-layer-and-the-hugging-face-token)).
3. Force External Secrets to pick it up:
   ```bash
   kubectl --context dev -n llm annotate externalsecret hf-token force-sync=$(date +%s) --overwrite
   ```
4. Revoke the old token on Hugging Face.

No deploys and no Git changes are involved. Serving is unaffected because it never used the token.

**Leak response:** revoke on Hugging Face first, then rotate as above. Check CloudTrail `GetSecretValue` events for the secret (Event history) to see which principals read it.

**Cost:** set `replicas: 0` (PR) when idle and Karpenter removes the GPU nodes. Old registry objects are kept for rollback. To tear down the registry in this lab, apply `infra/shared` with `-var allow_force_destroy=true`, then destroy.

---

## How this differs from a large-scale production setup

| Here | At scale |
|---|---|
| One account, separate stacks | Separate AWS accounts: security (KMS, secrets), shared services (registry), and one per environment. Cross-account resource policies; SCPs enforce the denies org-wide |
| `python:3.12-slim` + pinned `pip install` at runtime; `aws-cli:latest` loader | Prebuilt, scanned images in your own ECR, pinned **by digest**, signed and verified at admission (Kyverno/cosign) |
| Ingest = Argo CD Job from a catalog PR | A model-release pipeline: ingest → licence/safety review → **automated eval suite** (quality, safety, latency) → publish → promote with eval results attached |
| Replace the model in place | Run old and new side by side; **canary** traffic with Istio (90/10 → 50/50 → 100) gated on error rate, latency and eval scores |
| Initcontainer `aws s3 sync` (~16 GB) | Streaming/parallel loaders, node-local or FSx caches, pre-warmed nodes for fast scale-out |
| Hugging Face token in Secrets Manager | The same, or no third-party token at all: a mirrored internal model hub |
