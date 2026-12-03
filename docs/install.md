# Install guide: from an empty AWS account to a running LLM and agents

This guide builds the whole platform in your own AWS account: three EKS clusters, an open-source LLM served by vLLM, a rate-limited LLM gateway, a chat UI, and on-demand coding agents running in Firecracker microVMs.

It takes about **1.5 hours**, most of it waiting for Terraform. Read [Costs](#costs) before you start.

```
 Step 1  Fork and configure the repo          (5 min)
 Step 2  Install the tools                    (5 min)
 Step 3  Terraform state bucket               (1 min)
 Step 4  Shared layer + Hugging Face token    (5 min)
 Step 5  dev and staging clusters             (~20 min, in parallel)
 Step 6  Hub cluster + Argo CD                (~20 min)
 Step 7  Argo CD installs everything else     (~15–25 min, hands off)
 Step 8  Verify, then chat with the model
 Step 9  Run a coding agent
```

---

## Before you start

| You need | Why | How to check |
|---|---|---|
| An AWS account with admin-level access (use a sandbox or lab account, not production) | Terraform creates VPCs, EKS, IAM roles, RDS, S3, KMS, Secrets Manager and AMP | `aws sts get-caller-identity` |
| Region **us-east-1** | The Terraform stacks and Helm values use it | – |
| EC2 quota for GPU instances: **"Running On-Demand G and VT instances" ≥ 16 vCPU** (more if you run staging replicas) | vLLM runs on `g6.2xlarge` (1× NVIDIA L4, 8 vCPU) | Service Quotas console → EC2 |
| Quota for an `m8i.xlarge` (standard instances) | The microVM node for agents uses nested virtualization, which only runs on 8th-gen Intel (`c8i`/`m8i`/`r8i`) | – |
| A **Hugging Face** account that has accepted the [Llama 3.1 Community License](https://huggingface.co/meta-llama/Llama-3.1-8B-Instruct) | Llama 3.1 is a gated model. The ingest job downloads it once into your own S3 model registry | The model page says access is granted |
| A **fine-grained Hugging Face token** with read access to that repo | Stored in Secrets Manager. Only the ingest job can read it | – |
| A **GitHub fork** of this repo | Argo CD deploys from *your* fork, and you change the platform with pull requests | – |

---

## Step 1: Fork and configure the repo

Argo CD pulls the platform from Git, so it has to point at your fork.

```bash
git clone https://github.com/<you>/eks-ai-platform.git && cd eks-ai-platform
export GITOPS_REPO_URL=https://github.com/<you>/eks-ai-platform.git
```

1. **Regenerate the ApplicationSets** with your repo URL:
   ```bash
   pip install pyyaml
   python3 scripts/gen_bootstrap.py          # rewrites gitops/bootstrap/*.yaml with $GITOPS_REPO_URL
   ```
2. **Point the hub at your fork.** In `infra/hub/variables.tf`, set the default of `gitops_repo_url` to your URL (or pass `-var gitops_repo_url=...` to every hub `terraform` command).
3. **Set code owners.** Replace the GitHub handle in `.github/CODEOWNERS` with yours.
4. Commit and push:
   ```bash
   git commit -am "Point GitOps at my fork" && git push
   ```

Your fork must be **public**, or you have to add a repository credential to Argo CD yourself (not covered here).

**Recommended:** in GitHub **Settings → Rules → Rulesets**, protect `main`: require a pull request, require the `validate` checks, and require code-owner review. From then on every change follows the PR flow described in [promotion.md](promotion.md).

---

## Step 2: Install the tools

| Tool | Version |
|---|---|
| Terraform | **≥ 1.10** (needed for S3-native state locking) |
| AWS CLI | v2 |
| kubectl | within one minor version of EKS 1.35 |
| Helm | v3 |
| Python | 3.9+ with `pyyaml` |
| Also used | `git`, `jq`, `envsubst` (gettext), optional `istioctl`, optional `gh` |

On Amazon Linux 2 or 2023 (x86_64 or arm64), one script installs all of them:
```bash
bash scripts/install-tools-amazon-linux.sh
terraform version     # must be >= 1.10
```
On macOS or another Linux, install the same tools with your package manager.

Credentials: export AWS credentials for the target account. Long applies (EKS takes ~15 min) are where short-lived credentials expire, so **refresh them before each `terraform apply`**.

---

## Step 3: Terraform state bucket (once)

```bash
cd infra/bootstrap-state
terraform init && terraform apply
export TF_STATE_BUCKET=$(terraform output -raw state_bucket)
cd ../..
```
This one stack keeps its state locally because it creates the bucket. Every other stack stores encrypted, versioned, locked state in that bucket under its own key. **Keep `TF_STATE_BUCKET` exported** in every terminal you use below.

---

## Step 4: Shared layer and the Hugging Face token

`infra/shared` creates a KMS key, the Secrets Manager secret `llm-lab/hf-token` (the container only, with no value), and the S3 **model registry**. Published models are versioned there and can't be deleted.

```bash
cd infra/shared
terraform init -backend-config="bucket=$TF_STATE_BUCKET"
terraform plan -out tfplan && terraform apply tfplan
cd ../..
```

Now **set the token value once**. It never goes into Git, Terraform state or your shell history:
```bash
read -s -p "Hugging Face token: " T; echo
aws secretsmanager put-secret-value --secret-id llm-lab/hf-token --secret-string "$T"
unset T
```
Check that the guardrail works. A resource policy denies reading the value to everyone except the cluster's External Secrets role, including admins:
```bash
aws secretsmanager get-secret-value --secret-id llm-lab/hf-token    # AccessDenied is expected
```

Optional local guardrail: `pip install pre-commit && pre-commit install` runs gitleaks before every commit.

---

## Step 5: dev and staging clusters (~20 min each, can run in parallel)

Each environment is a thin root over the same module (`infra/modules/eks-spoke`): VPC, EKS 1.35, two system nodes, the Karpenter controller, an RDS Postgres database for the LLM gateway, IAM roles with Pod Identity, and (dev only) the microVM node group for agents.

```bash
# terminal 1
cd infra/envs/dev
terraform init -backend-config="bucket=$TF_STATE_BUCKET"
terraform plan -out tfplan && terraform apply tfplan
$(terraform output -raw configure_kubectl)          # creates kube context "dev"

# terminal 2 (export TF_STATE_BUCKET there too)
cd infra/envs/staging
terraform init -backend-config="bucket=$TF_STATE_BUCKET"
terraform plan -out tfplan && terraform apply tfplan
$(terraform output -raw configure_kubectl)          # creates kube context "staging"
```
Check:
```bash
kubectl --context dev get nodes                    # 2 system nodes (+1 microVM node a few minutes later)
kubectl --context dev -n kube-system get pods -l app.kubernetes.io/name=karpenter   # 2 Running
```
There are no Karpenter NodePools yet. Argo CD adds them in Step 7.

---

## Step 6: Hub cluster and Argo CD (~20 min)

The hub must come **after** both spokes because it reads their endpoints and databases.

```bash
cd infra/hub
terraform init -backend-config="bucket=$TF_STATE_BUCKET"
terraform plan -out tfplan && terraform apply tfplan
$(terraform output -raw configure_kubectl)          # creates kube context "hub"
cd ../..
```
The hub stack creates:
- the **Amazon Managed Prometheus** workspace, plus Prometheus and Grafana roles with Pod Identity on all three clusters;
- the **Argo CD identity chain**: an IAM role with an EKS Access Entry on each spoke, so no kubeconfigs are stored;
- **Argo CD**, one cluster secret per spoke (labels `env`, `gpu`; annotations with AMP URLs, model registry and gateway DB), and the root app that loads `gitops/bootstrap/`.

---

## Step 7: Let Argo CD install everything else (~15–25 min)

From here on, Git is the source of truth. Argo CD installs, per spoke: Karpenter NodePools, Calico, Istio, the baseline network policies and mTLS, Prometheus (remote-write to AMP), Kueue and team queues, External Secrets, Agent Sandbox and warm pools, Kata Containers, the model ingest job, vLLM, the LiteLLM gateway, Open WebUI and the agent platform.

```bash
kubectl --context hub -n argocd get applicationsets
kubectl --context hub -n argocd get applications -w      # wait until all are Synced / Healthy
```
Apps that depend on other apps' CRDs or secrets retry until those exist, so **early errors are normal**. Things settle in this order: add-ons → model ingest (~10–15 min to copy Llama 3.1 8B to S3) → vLLM (waits for the model, then ~5 min to load) → gateway → Open WebUI and agents.

**Argo CD UI** (optional):
```bash
kubectl --context hub -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d; echo
kubectl --context hub -n argocd port-forward svc/argocd-server 8080:80
# open http://localhost:8080, user admin. Filter by label env=dev or env=staging
```
If you work on a remote host, tunnel the ports from your laptop, for example `ssh -N -L 8080:localhost:8080 -L 3000:localhost:3000 -L 8081:localhost:8081 <host>`.

---

## Step 8: Verify, then chat with the model

**Each layer on a spoke:**
```bash
C=dev   # repeat with C=staging
kubectl --context $C get nodepools                               # default, gpu, sandbox
kubectl --context $C get tigerastatus                            # Calico: all AVAILABLE
kubectl --context $C -n istio-system get pods                    # istiod
kubectl --context $C get clusterqueues                           # team-a, team-b
kubectl --context $C -n llm get jobs -l app.kubernetes.io/name=model-ingest   # dev: Complete
kubectl --context $C -n llm get pods                             # vllm-qwen-... 2/2 Running (vllm + istio-proxy)
kubectl --context $C -n llm-gateway get pods                     # litellm x2, valkey, completed jobs
kubectl --context $C -n apps get pods                            # open-webui
```
(The vLLM Deployment is called `vllm-qwen` for historical reasons. In dev it serves **Llama 3.1 8B Instruct** as model `llama-3.1-8b`.)

**Chat in the browser (Open WebUI):**
```bash
kubectl --context dev -n apps port-forward svc/open-webui 8081:80
# open http://localhost:8081 and pick the model llama-3.1-8b
```

**Call the OpenAI-compatible API through the gateway:**
```bash
kubectl --context dev -n llm-gateway port-forward svc/litellm 4000:4000 >/dev/null 2>&1 &
KEY=$(kubectl --context dev -n llm-gateway get secret tenant-key-loadtest -o jsonpath='{.data.api-key}' | base64 -d)
curl -s localhost:4000/v1/chat/completions -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model":"llama-3.1-8b","messages":[{"role":"user","content":"Explain Kubernetes in one sentence."}]}' | jq -r '.choices[0].message.content'
```
Any OpenAI SDK or tool works the same way: base URL `http://localhost:4000/v1`, API key = a tenant key.

**Measure latency:**
```bash
LLM_API_KEY=$KEY python3 scripts/llm_probe.py --url http://localhost:4000/v1/chat/completions --model llama-3.1-8b -c 8 -n 32
```

**Central metrics in Grafana (hub):**
```bash
kubectl --context hub -n monitoring port-forward svc/kps-grafana 3000:80
# http://localhost:3000   admin / admin123 (lab default, change it in gitops/addons/kube-prometheus-stack/values-hub.yaml)
```
In **Explore**, `count by (cluster, env) (up)` should return three clusters, and `sum by (cluster) (rate(vllm:generation_tokens_total[5m]))` shows token throughput once you send traffic.

---

## Step 9: Run a coding agent

The agent platform runs each task in a **fresh Firecracker microVM** (Kata Containers), with Llama deciding through the gateway and Python code executing inside the VM:
```bash
kubectl --context dev -n agents get pods                                   # agent-controller x2
kubectl --context dev -n agent-sandboxes get sandboxwarmpool               # warm microVMs ready
python3 scripts/agent_run.py "How many prime numbers are there below 1,000,000? Compute it, don't guess."
```
See [agents.md](agents.md) for how it works and more demos (isolation tests, queueing, failover).

---

## Costs

Approximate on-demand prices in us-east-1:

| Item | While running |
|---|---|
| 3 EKS control planes + 6 system nodes + NAT gateways | ~$0.90/hr |
| dev vLLM GPU node (`g6.2xlarge`) | ~$1/hr |
| staging vLLM (`replicas: 2` by default) | ~$2/hr. Set `replicas: 0` in `apps/vllm/envs/staging/values.yaml` if you don't need it |
| microVM node (`m8i.xlarge`, dev) | ~$0.20/hr. Set `microvm_desired_size = 0` in `infra/envs/dev/main.tf` to turn it off |
| 2× RDS `db.t4g.micro`, AMP ingest, S3 | small |

**To pause GPU spend** without tearing down: set `replicas: 0` for vLLM in Git and merge. Karpenter removes the GPU nodes within minutes.

---

## Teardown

Order matters: stop Argo CD first (so it doesn't recreate anything), let Karpenter remove its nodes, then destroy **hub → spokes → shared → state bucket**.

```bash
kubectl --context hub -n argocd delete application platform-root --cascade=orphan
kubectl --context hub -n argocd delete applicationsets --all
for C in dev staging; do
  kubectl --context $C delete nodepools --all
  while [ "$(kubectl --context $C get nodeclaims -o name | wc -l)" -gt 0 ]; do sleep 10; done
done

(cd infra/hub && terraform destroy)
(cd infra/envs/staging && terraform destroy)
(cd infra/envs/dev && terraform destroy)
(cd infra/shared && terraform apply -var allow_force_destroy=true && terraform destroy -var allow_force_destroy=true)
(cd infra/bootstrap-state && terraform destroy)      # last: it holds everyone's state
```

**If a VPC fails to delete with `DependencyViolation`:** something outside Terraform created resources in it. A common cause is **GuardDuty Runtime Monitoring**, which adds a VPC endpoint and a security group to each cluster VPC. Delete them, then re-run `terraform destroy`:
```bash
VPC=$(aws ec2 describe-vpcs --filters Name=tag:Name,Values=llm-dev --query 'Vpcs[0].VpcId' --output text)
aws ec2 describe-vpc-endpoints --filters Name=vpc-id,Values=$VPC --query 'VpcEndpoints[].VpcEndpointId' --output text
aws ec2 delete-vpc-endpoints --vpc-endpoint-ids <id>
aws ec2 describe-security-groups --filters Name=vpc-id,Values=$VPC --query 'SecurityGroups[?GroupName!=`default`].[GroupId,GroupName]'
aws ec2 delete-security-group --group-id <id>
```

**Check that nothing is still billing:**
```bash
aws eks list-clusters
aws ec2 describe-instances --filters Name=instance-state-name,Values=running --query 'Reservations[].Instances[].InstanceId'
aws ec2 describe-nat-gateways --filter Name=state,Values=available --query 'NatGateways[].NatGatewayId'
aws elbv2 describe-load-balancers --query 'LoadBalancers[].LoadBalancerName'
aws rds describe-db-instances --query 'DBInstances[].DBInstanceIdentifier'
```

---

## Troubleshooting the install

| Symptom | Likely cause | Fix |
|---|---|---|
| `terraform init` complains about `use_lockfile` | Terraform older than 1.10 | Upgrade Terraform |
| `Unsupported argument "nested_virtualization"` | AWS provider too old in your local cache | `terraform init -upgrade` |
| Apply fails with expired credentials | Session expired during a long apply | Refresh credentials, run `terraform apply` again (it resumes) |
| GPU NodeClaim never launches | GPU vCPU quota too low, or no L4 capacity | Raise the "G and VT" quota; Karpenter also tries `g5`/`g6e` |
| Argo CD apps say `repository not found` | ApplicationSets still point at the upstream repo, or your fork is private | Step 1 again, and push |
| `model-ingest` Job fails with 401/403 | License not accepted, token wrong, or token value not set | Accept the license; redo Step 4's `put-secret-value`; delete the failed Job (Argo CD recreates it) |
| vLLM pod stuck in `Init` | Waiting for the model's `_COMPLETE` marker in the registry | Wait for (or fix) the ingest Job |
| Grafana shows a cluster missing | That cluster's Prometheus can't write to AMP | `kubectl -n monitoring logs prometheus-kps-kube-prometheus-stack-prometheus-0 -c prometheus \| grep -i remote`. `403` = Pod Identity or IAM, `no such host` = wrong URL annotation |
| Agent runs stay `Pending` or `Provisioning` | microVM node not ready, or Kata not installed yet | [agents.md → Troubleshooting](agents.md#troubleshooting) |

More: [troubleshooting-slow-models.md](troubleshooting-slow-models.md) for latency problems and [llm-gateway.md](llm-gateway.md#if-something-is-stuck) for gateway issues.

---

### Versions (checked November 2026)
Terraform ≥ 1.10, AWS provider ~> 6.0, terraform-aws-modules/eks ~> 21.0 and vpc ~> 6.0, EKS 1.35, Karpenter 1.15.2, Argo CD chart 10.18.2 (v3.6), Calico v3.33.1, Istio 1.32.0, kube-prometheus-stack 93.4.1, Kueue 0.20.6, External Secrets 2.15.0, Agent Sandbox v1.0.12, Kata Containers 4.4.0, vLLM v0.34.0, LiteLLM 1.104.0. Upgrade them per environment through `gitops/envs/<env>/addons.yaml`, never all at once.
