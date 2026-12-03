# Day-2 operations: change and promote through Git

After the install, nobody runs `kubectl apply` or `helm install` for platform state. Every change is a pull request, applied to **dev first** and then promoted to **staging** with a second PR.

| What you change | Where | Who applies it |
|---|---|---|
| An app image or setting (vLLM, gateway, Open WebUI, agents) | `apps/<app>/envs/<env>/…` | Argo CD, on merge |
| An add-on version (Kueue, Istio, Calico, …) | `gitops/envs/<env>/addons.yaml` | Argo CD, on merge |
| Add-on config per environment | `gitops/addons/<addon>/values-<env>.yaml`, `gitops/charts/<chart>/values-<env>.yaml` | Argo CD, on merge |
| A new ApplicationSet | `scripts/gen_bootstrap.py`, then run it and commit `gitops/bootstrap/` | Argo CD, on merge |
| Infrastructure (VPC, EKS, IAM, RDS, node groups) | `infra/envs/<env>/` or `infra/modules/eks-spoke/` | You: `terraform plan` / `apply` after merge |

The `validate` workflow (`.github/workflows/validate.yaml`) runs on every PR. It runs gitleaks over the full history, Terraform `fmt` and `validate` for every stack, checks that `gitops/bootstrap/` matches the generator, and renders every chart for every environment.

---

## 1. Ship a new vLLM image: dev, then staging

```bash
git checkout -b vllm-dev-bump
# edit apps/vllm/envs/dev/values.yaml: image.tag: <new tag from the vLLM releases page>
git commit -am "vllm: <new tag> to dev" && git push -u origin HEAD
gh pr create --fill        # merge when the checks are green
```
After the merge, only the **dev** vLLM Application goes OutOfSync, then syncs and does a rolling update (`maxUnavailable: 0`). Staging is untouched.

Validate in dev (load test, a few real prompts), then open a second PR with the **same tag** in `apps/vllm/envs/staging/values.yaml`. That path needs code-owner review.

**Rollback:** `git revert <merge commit>` → PR → merge.

## 2. Upgrade an add-on: dev, then staging

Bump one version in `gitops/envs/dev/addons.yaml` (for example `kueue` to a newer patch release) → PR → merge. Argo CD re-renders only the dev cluster's Application at the new chart version. Staging keeps the old version until a second PR changes `gitops/envs/staging/addons.yaml`.

For Istio, production teams often go further with **revision-based upgrades**: two istiod revisions side by side, with namespaces moved over by revision tags.

## 3. Change config without changing a version

`gitops/charts/kueue-config/values-staging.yaml` gives staging smaller quotas, and `gitops/charts/sandbox-platform/values-staging.yaml` a smaller warm pool. A value in a chart's `values.yaml` is the **shared default** for every environment; a value in `values-<env>.yaml` overrides it for one environment. Deciding which file a value belongs in is part of every review.

## 4. Change infrastructure: one environment at a time

Make the change in `infra/envs/dev` (or in the module, which affects both environments the next time each is applied) → PR → merge → `terraform plan`, review it, `terraform apply` in dev. Then do the same for staging. Each environment has its own state key, so a mistake in dev can't touch staging.

## 5. Add or change a model

See [models.md](models.md): publish the model to the registry with a catalog PR, deploy it to dev with a values PR, then promote the **same registry path** to staging.

## 6. Change gateway limits or add a tenant

See [llm-gateway.md → Operating it](llm-gateway.md#operating-it-all-by-pr): edit `apps/llm-gateway/envs/<env>/platform.yaml` → PR. A reconcile job applies the change and delivers new keys.

---

## Hands-on exercises

These use `kubectl` directly on purpose. Jobs and experiments are runtime work, not platform state, so they aren't in Git.

| Exercise | How |
|---|---|
| vLLM load test (TTFT vs throughput as concurrency rises) | `kubectl --context dev -n llm port-forward svc/vllm-qwen 8000:8000`, then `python3 scripts/llm_probe.py --model llama-3.1-8b --sweep 1,4,8,16` |
| 2-node distributed (DDP) fine-tune, checkpoints to S3 | `kubectl --context dev -n llm create configmap train-script --from-file=training/train_ddp.py`<br>`export BUCKET=$(terraform -chdir=infra/envs/dev output -raw artifacts_bucket)`<br>`envsubst '${BUCKET}' < k8s/20-ddp-train.yaml \| kubectl --context dev apply -f -` |
| Serve the fine-tuned model | `envsubst '${BUCKET}' < k8s/30-vllm-serve-finetuned.yaml \| kubectl --context dev apply -f -` |
| Kueue quota borrowing and preemption | `kubectl --context dev apply -f k8s/70-kueue-ddp-job.yaml` |
| Calico and Istio, feature by feature | [networking-labs.md](networking-labs.md) (test clients in `k8s/61-test-clients.yaml`, exercises in `labs/`) |
| Sandbox claim latency, warm vs cold | `python3 scripts/sandbox_claim_bench.py --context dev --count 5` |
| On-demand agents in microVMs | [agents.md](agents.md) |
