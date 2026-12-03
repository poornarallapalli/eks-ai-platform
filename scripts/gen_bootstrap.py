"""
Generates gitops/bootstrap/*.yaml (the ApplicationSets). Edit THIS file and re-run,
rather than hand-editing 13 near-identical ApplicationSets:

    python3 scripts/gen_bootstrap.py

Pattern for every add-on (matrix generator):
  1. git files generator reads gitops/envs/<env>/addons.yaml  -> versions + .path.basename = env
  2. cluster generator selects clusters with label env=<that env> (and role)
  -> one Application per (add-on, cluster), pinned to that environment's version.
"""

import os
import pathlib

import yaml

# Your fork: GITOPS_REPO_URL=https://github.com/<you>/eks-ai-platform.git python3 scripts/gen_bootstrap.py
REPO = os.environ.get("GITOPS_REPO_URL", "https://github.com/poornarallapalli/eks-ai-platform.git")
REV = "main"
ENV = "{{.path.basename}}"  # from the git files generator
OUT = pathlib.Path(__file__).resolve().parent.parent / "gitops" / "bootstrap"

RETRY = {"limit": 20, "backoff": {"duration": "15s", "factor": 2, "maxDuration": "5m"}}
ISTIO_WEBHOOK_IGNORE = [
    {
        "group": "admissionregistration.k8s.io",
        "kind": "ValidatingWebhookConfiguration",
        "jqPathExpressions": [".webhooks[]?.failurePolicy", ".webhooks[]?.clientConfig.caBundle"],
    },
    {
        "group": "admissionregistration.k8s.io",
        "kind": "MutatingWebhookConfiguration",
        "jqPathExpressions": [".webhooks[]?.clientConfig.caBundle"],
    },
]


def values_source():
    return {"repoURL": REPO, "targetRevision": REV, "ref": "values"}


def appset(name, role, sources, namespace, sync_options=None, ignore=None,
           server_side_diff=False, extra_labels=None):
    selector = {"role": role, "env": ENV}
    selector.update(extra_labels or {})
    metadata = {"name": f"{name}-{{{{.name}}}}", "labels": {"addon": name, "env": ENV}}
    if server_side_diff:
        # diff against what the API server would actually persist (defaults, operator/webhook
        # mutations) -> avoids permanent OutOfSync on operator-managed CRs
        metadata["annotations"] = {"argocd.argoproj.io/compare-options": "ServerSideDiff=true"}
    spec = {
        "project": "default",
        "destination": {"server": "{{.server}}", "namespace": namespace},
        "syncPolicy": {
            "automated": {"prune": True, "selfHeal": True},
            "syncOptions": ["CreateNamespace=true"] + (sync_options or []),
            "retry": RETRY,
        },
    }
    if len(sources) == 1:
        spec["source"] = sources[0]
    else:
        spec["sources"] = sources
    if ignore:
        spec["ignoreDifferences"] = ignore
        spec["syncPolicy"]["syncOptions"].append("RespectIgnoreDifferences=true")
    return {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "ApplicationSet",
        "metadata": {"name": name, "namespace": "argocd"},
        "spec": {
            "goTemplate": True,
            "goTemplateOptions": ["missingkey=error"],
            "generators": [{
                "matrix": {"generators": [
                    {"git": {"repoURL": REPO, "revision": REV,
                             "files": [{"path": "gitops/envs/*/addons.yaml"}]}},
                    {"clusters": {"selector": {"matchLabels": selector}}},
                ]}
            }],
            "template": {"metadata": metadata, "spec": spec},
        },
    }


def chart(repo, chart_name, version_key, release, value_files=(), values_object=None):
    helm = {"releaseName": release, "ignoreMissingValueFiles": True}
    if value_files:
        helm["valueFiles"] = list(value_files)
    if values_object:
        helm["valuesObject"] = values_object
    return {"repoURL": repo, "chart": chart_name, "targetRevision": f"{{{{.{version_key}}}}}", "helm": helm}


def local_chart(path, release, values_object=None):
    helm = {"releaseName": release, "ignoreMissingValueFiles": True,
            "valueFiles": ["values.yaml", f"values-{ENV}.yaml"]}
    if values_object:
        helm["valuesObject"] = values_object
    return {"repoURL": REPO, "targetRevision": REV, "path": path, "helm": helm}


CLUSTER = '{{index .metadata.annotations "cluster_name"}}'
REGION = '{{index .metadata.annotations "aws_region"}}'
AMP_WRITE = '{{index .metadata.annotations "amp_remote_write_url"}}'
AMP_QUERY = '{{index .metadata.annotations "amp_query_url"}}'
MODEL_REGISTRY = '{{index .metadata.annotations "model_registry"}}'
DB_HOST = '{{index .metadata.annotations "litellm_db_host"}}'
DB_MASTER_SECRET = '{{index .metadata.annotations "litellm_db_master_secret_arn"}}'
CLUSTER_ENV = '{{index .metadata.labels "env"}}'

# Official LiteLLM chart, pinned to an exact upstream commit (immutable). Bump = PR.
LITELLM_CHART_REPO = "https://github.com/BerriAI/litellm.git"
LITELLM_CHART_REV = "3e27fc2a88d2545a706fb9cc1a85ea99e474f18c"
LITELLM_CHART_PATH = "litellm/deploy/helm/litellm"

KPS_REMOTE = {
    "prometheus": {"prometheusSpec": {
        "externalLabels": {"cluster": CLUSTER, "env": ENV},
        "remoteWrite": [{
            "url": AMP_WRITE,
            "sigv4": {"region": REGION},  # signed with the Pod Identity role (aps:RemoteWrite)
            "queueConfig": {"capacity": 10000, "maxShards": 10, "maxSamplesPerSend": 2000},
        }],
    }}
}

spokes = [
    # Day-2 node capacity definitions for this cluster (needs only Karpenter CRDs from Terraform)
    appset("karpenter-nodepools", "spoke",
           [local_chart("gitops/charts/karpenter-nodepools", "karpenter-nodepools",
                        {"clusterName": CLUSTER})],
           "kube-system"),
    # Calico policy engine (Tigera operator). The operator owns the DaemonSets it creates.
    appset("calico", "spoke",
           [chart("https://docs.tigera.io/calico/charts", "tigera-operator", "calico", "calico",
                  ["$values/gitops/addons/calico/values-common.yaml",
                   f"$values/gitops/addons/calico/values-{ENV}.yaml"]),
            values_source()],
           "tigera-operator", ["ServerSideApply=true"], server_side_diff=True),
    # Istio: base (CRDs) -> istiod -> gateway. Retries handle the ordering.
    # Since Istio 1.31, charts are NOT on the old istio-release.storage.googleapis.com repo.
    # We use the OCI registry ghcr.io/istio/release/charts (registered in repositories.yaml).
    # Kata Containers: microVM runtime for untrusted agent code (Firecracker + Cloud Hypervisor shims).
    # Installs only on nodes labelled sandbox-runtime=kata; a no-op on clusters without such nodes.
    appset("kata-deploy", "spoke",
           [chart("ghcr.io/kata-containers/kata-deploy-charts", "kata-deploy", "kataDeploy", "kata-deploy",
                  ["$values/gitops/addons/kata-deploy/values.yaml"]),
            values_source()],
           "kata-system", ["ServerSideApply=true"]),
    appset("istio-base", "spoke",
           [chart("ghcr.io/istio/release/charts", "base", "istio", "istio-base",
                  values_object={"defaultRevision": "default"})],
           "istio-system", ["ServerSideApply=true"], ignore=ISTIO_WEBHOOK_IGNORE),
    appset("istiod", "spoke",
           [chart("ghcr.io/istio/release/charts", "istiod", "istio", "istiod",
                  ["$values/gitops/addons/istio/istiod-common.yaml",
                   f"$values/gitops/addons/istio/istiod-{ENV}.yaml"]),
            values_source()],
           "istio-system", ["ServerSideApply=true"], ignore=ISTIO_WEBHOOK_IGNORE),
    appset("istio-gateway", "spoke",
           [chart("ghcr.io/istio/release/charts", "gateway", "istio",
                  "istio-ingressgateway",
                  ["$values/gitops/addons/istio/gateway-common.yaml",
                   f"$values/gitops/addons/istio/gateway-{ENV}.yaml"]),
            values_source()],
           "istio-ingress"),
    # Namespaces + Calico baseline policies + Istio mTLS/telemetry (needs Calico + Istio CRDs)
    appset("platform-baseline", "spoke",
           [local_chart("gitops/charts/platform-baseline", "platform-baseline")],
           "llm", ["SkipDryRunOnMissingResource=true"]),
    # Metrics -> Amazon Managed Prometheus
    appset("monitoring", "spoke",
           [chart("https://prometheus-community.github.io/helm-charts", "kube-prometheus-stack",
                  "kubePrometheusStack", "kps",
                  ["$values/gitops/addons/kube-prometheus-stack/values-common.yaml",
                   f"$values/gitops/addons/kube-prometheus-stack/values-{ENV}.yaml"],
                  KPS_REMOTE),
            values_source()],
           "monitoring", ["ServerSideApply=true"]),
    # GPU queueing for teams
    appset("kueue", "spoke",
           [chart("registry.k8s.io/kueue/charts", "kueue", "kueue", "kueue")],
           "kueue-system", ["ServerSideApply=true"]),
    appset("kueue-config", "spoke",
           [local_chart("gitops/charts/kueue-config", "kueue-config")],
           "kueue-system", ["SkipDryRunOnMissingResource=true"]),
    # Code-execution sandboxes
    appset("agent-sandbox", "spoke",
           [{"repoURL": "https://github.com/kubernetes-sigs/agent-sandbox.git",
             "targetRevision": "{{.agentSandbox}}", "path": "helm",
             "helm": {"releaseName": "agent-sandbox", "valuesObject": {
                 "image": {"tag": "{{.agentSandbox}}"},
                 "controller": {"extensions": True},
                 "metrics": {"serviceMonitor": {"enabled": True}},
             }}}],
           "agent-sandbox-system", ["ServerSideApply=true", "SkipDryRunOnMissingResource=true"]),
    appset("sandbox-platform", "spoke",
           [local_chart("gitops/charts/sandbox-platform", "sandbox-platform")],
           "sandboxes", ["SkipDryRunOnMissingResource=true"]),
    # Secrets: AWS Secrets Manager -> Kubernetes Secrets (Pod Identity, read-only, prefix-scoped)
    appset("external-secrets", "spoke",
           [chart("https://charts.external-secrets.io", "external-secrets", "externalSecrets",
                  "external-secrets", values_object={"installCRDs": True})],
           "external-secrets", ["ServerSideApply=true"]),
    appset("secrets-config", "spoke",
           [local_chart("gitops/charts/secrets-config", "secrets-config", {"region": REGION})],
           "external-secrets", ["SkipDryRunOnMissingResource=true"]),
    # Hands-on playground for docs/networking-labs.md (enabled on dev only via values-staging.yaml)
    appset("mesh-lab", "spoke",
           [local_chart("gitops/charts/mesh-lab", "mesh-lab")],
           "mesh-lab", ["SkipDryRunOnMissingResource=true"]),
]

hub = [
    appset("hub-monitoring", "hub",
           [chart("https://prometheus-community.github.io/helm-charts", "kube-prometheus-stack",
                  "kubePrometheusStack", "kps",
                  ["$values/gitops/addons/kube-prometheus-stack/values-common.yaml",
                   "$values/gitops/addons/kube-prometheus-stack/values-hub.yaml"],
                  {**KPS_REMOTE, "grafana": {"additionalDataSources": [{
                      "name": "Amazon Managed Prometheus",
                      "uid": "amp",
                      # Grafana 12+ removed SigV4 from the core Prometheus datasource; AMP needs
                      # the dedicated plugin (installed via values-hub.yaml -> grafana.plugins)
                      "type": "grafana-amazonprometheus-datasource",
                      "isDefault": True,
                      "url": AMP_QUERY,
                      "jsonData": {"sigV4Auth": True, "sigV4AuthType": "default",
                                   "sigV4Region": REGION, "httpMethod": "POST"},
                  }]}}),
            values_source()],
           "monitoring", ["ServerSideApply=true"]),
]

# Applications: one Application per GPU spoke, reading that env's values file.
apps = [{
    "apiVersion": "argoproj.io/v1alpha1",
    "kind": "ApplicationSet",
    "metadata": {"name": "app-vllm", "namespace": "argocd"},
    "spec": {
        "goTemplate": True,
        "goTemplateOptions": ["missingkey=error"],
        "generators": [{"clusters": {"selector": {"matchLabels": {"role": "spoke", "gpu": "true"}}}}],
        "template": {
            "metadata": {"name": "vllm-{{.name}}", "labels": {"app": "vllm"}},
            "spec": {
                "project": "default",
                "source": {
                    "repoURL": REPO, "targetRevision": REV, "path": "apps/vllm/chart",
                    "helm": {"releaseName": "vllm", "valueFiles": [
                        "values.yaml", '../envs/{{index .metadata.labels "env"}}/values.yaml'],
                        # GitOps Bridge: registry bucket comes from the cluster secret, not Git
                        "valuesObject": {"modelRegistry": MODEL_REGISTRY}},
                },
                "destination": {"server": "{{.server}}", "namespace": "llm"},
                "syncPolicy": {"automated": {"prune": True, "selfHeal": True},
                               "syncOptions": ["SkipDryRunOnMissingResource=true"],
                               "retry": RETRY},
            },
        },
    },
}, {
    # Model catalog -> ingest Jobs. Only clusters with a catalog file (dev) publish models.
    "apiVersion": "argoproj.io/v1alpha1",
    "kind": "ApplicationSet",
    "metadata": {"name": "app-model-ingest", "namespace": "argocd"},
    "spec": {
        "goTemplate": True,
        "goTemplateOptions": ["missingkey=error"],
        "generators": [{"clusters": {"selector": {"matchLabels": {"role": "spoke"}}}}],
        "template": {
            "metadata": {"name": "model-ingest-{{.name}}", "labels": {"app": "model-ingest"}},
            "spec": {
                "project": "default",
                "source": {
                    "repoURL": REPO, "targetRevision": REV, "path": "apps/model-ingest/chart",
                    "helm": {"releaseName": "model-ingest", "ignoreMissingValueFiles": True,
                             "valueFiles": ["values.yaml",
                                            '../envs/{{index .metadata.labels "env"}}/values.yaml'],
                             "valuesObject": {"modelRegistry": MODEL_REGISTRY, "region": REGION}},
                },
                "destination": {"server": "{{.server}}", "namespace": "llm"},
                "syncPolicy": {"automated": {"prune": True, "selfHeal": True}, "retry": RETRY},
            },
        },
    },
}]



def app_appset(name, selector, namespace, sources, sync_options=None, ignore=None, env_files=None):
    """One Application per selected cluster (application-level, not add-on versions).

    env_files: a git glob like "apps/x/envs/*/values.yaml". An environment gets the app ONLY if
    its folder has that file, so rolling out to staging/prod = a PR that adds the env's file.
    """
    spec = {
        "project": "default",
        "destination": {"server": "{{.server}}", "namespace": namespace},
        "syncPolicy": {"automated": {"prune": True, "selfHeal": True},
                       "syncOptions": sync_options or [], "retry": RETRY},
    }
    if len(sources) == 1:
        spec["source"] = sources[0]
    else:
        spec["sources"] = sources
    if ignore:
        spec["ignoreDifferences"] = ignore
        spec["syncPolicy"]["syncOptions"].append("RespectIgnoreDifferences=true")
    return {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "ApplicationSet",
        "metadata": {"name": f"app-{name}", "namespace": "argocd"},
        "spec": {
            "goTemplate": True,
            "goTemplateOptions": ["missingkey=error"],
            "generators": [{"matrix": {"generators": [
                {"git": {"repoURL": REPO, "revision": REV, "files": [{"path": env_files}]}},
                {"clusters": {"selector": {"matchLabels": {**selector, "env": "{{.path.basename}}"}}}},
            ]}}] if env_files else [{"clusters": {"selector": {"matchLabels": selector}}}],
            "template": {"metadata": {"name": f"{name}-{{{{.name}}}}", "labels": {"app": name}},
                         "spec": spec},
        },
    }


GPU_SPOKES = {"role": "spoke", "gpu": "true"}
apps += [
    # Identities, secrets, Valkey, DB bootstrap, tenants + limits, network and mesh policy
    app_appset("llm-gateway-platform", GPU_SPOKES, "llm-gateway", [{
        "repoURL": REPO, "targetRevision": REV, "path": "apps/llm-gateway/chart",
        "helm": {"releaseName": "llm-gateway-platform", "valueFiles": [
            "values.yaml", f"../envs/{CLUSTER_ENV}/platform.yaml"],
            "valuesObject": {"dbHost": DB_HOST, "dbMasterSecretArn": DB_MASTER_SECRET, "region": REGION}},
    }], ["SkipDryRunOnMissingResource=true"], env_files="apps/llm-gateway/envs/*/platform.yaml"),
    # LiteLLM itself, from the official chart at a pinned commit, configured from our repo
    app_appset("litellm", GPU_SPOKES, "llm-gateway", [
        {"repoURL": LITELLM_CHART_REPO, "targetRevision": LITELLM_CHART_REV, "path": LITELLM_CHART_PATH,
         "helm": {"releaseName": "litellm", "valueFiles": [
             "$values/apps/llm-gateway/litellm-values.yaml",
             f"$values/apps/llm-gateway/envs/{CLUSTER_ENV}/litellm.yaml"],
             "valuesObject": {"database": {"writer": {"host": DB_HOST}}}}},
        values_source(),
    ], ["ServerSideApply=true"], env_files="apps/llm-gateway/envs/*/litellm.yaml"),
    # On-demand AI agents: AgentRun CRD + controller; each run gets a microVM sandbox from a warm pool
    app_appset("agent-platform", GPU_SPOKES, "agents", [{
        "repoURL": REPO, "targetRevision": REV, "path": "apps/agent-platform/chart",
        "helm": {"releaseName": "agent-platform", "ignoreMissingValueFiles": True,
                 "valueFiles": ["values.yaml", f"../envs/{CLUSTER_ENV}/values.yaml"]},
    }], ["ServerSideApply=true", "SkipDryRunOnMissingResource=true"],
        env_files="apps/agent-platform/envs/*/values.yaml"),
    # Chat UI as a gateway tenant
    app_appset("open-webui", GPU_SPOKES, "apps", [{
        "repoURL": REPO, "targetRevision": REV, "path": "apps/open-webui/chart",
        "helm": {"releaseName": "open-webui", "ignoreMissingValueFiles": True,
                 "valueFiles": ["values.yaml", f"../envs/{CLUSTER_ENV}/values.yaml"]},
    }], env_files="apps/open-webui/envs/*/values.yaml"),
]

# Argo CD repository registrations, managed by GitOps too (public registries: no credentials).
# An OCI Helm registry must be registered with enableOCI so Argo CD uses `helm pull oci://...`.
repositories = [{
    "apiVersion": "v1",
    "kind": "Secret",
    "metadata": {"name": "repo-istio-oci", "namespace": "argocd",
                 "labels": {"argocd.argoproj.io/secret-type": "repository"}},
    "stringData": {"name": "istio", "type": "helm", "url": "ghcr.io/istio/release/charts",
                   "enableOCI": "true"},
}, {
    "apiVersion": "v1",
    "kind": "Secret",
    "metadata": {"name": "repo-kata-oci", "namespace": "argocd",
                 "labels": {"argocd.argoproj.io/secret-type": "repository"}},
    "stringData": {"name": "kata-containers", "type": "helm",
                   "url": "ghcr.io/kata-containers/kata-deploy-charts", "enableOCI": "true"},
}]

HEADER = "# GENERATED by scripts/gen_bootstrap.py. Edit the script, then re-run it.\n"


def write(fname, docs):
    text = HEADER + "".join("---\n" + yaml.safe_dump(d, sort_keys=False, width=200) for d in docs)
    (OUT / fname).write_text(text)
    print(f"wrote {OUT / fname} ({len(docs)} ApplicationSets)")


OUT.mkdir(parents=True, exist_ok=True)
write("spoke-addons.yaml", spokes)
write("hub-addons.yaml", hub)
write("apps.yaml", apps)
write("repositories.yaml", repositories)
