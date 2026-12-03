#!/usr/bin/env python3
"""
Declarative tenant reconciler for the LiteLLM gateway (runs as an Argo CD PostSync Job).

Source of truth = the tenants list in Git (rendered into /config/tenants.json):
  - every tenant gets exactly one virtual key, alias "tenant:<name>", with its limits
  - the key VALUE is generated here once and kept in Secret tenant-key-<name> (never in Git)
  - optionally delivered to the consuming namespace as a Secret (deliverTo)
  - keys of tenants removed from Git are deleted from LiteLLM (prune)

Standard library only: talks to LiteLLM's management API and to the Kubernetes API
with the Job's ServiceAccount token.
"""
import json
import os
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ALIAS_PREFIX = "tenant:"
MANAGED_BY = "llm-gateway-tenants"
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"

LITELLM = os.environ.get("LITELLM_URL", "http://litellm:4000").rstrip("/")
MASTER = os.environ.get("LITELLM_MASTER_KEY", "")
NAMESPACE = os.environ.get("POD_NAMESPACE", "llm-gateway")
TENANTS_FILE = os.environ.get("TENANTS_FILE", "/config/tenants.json")
K8S = os.environ.get("K8S_API", "https://kubernetes.default.svc")
READY_TIMEOUT = int(os.environ.get("READY_TIMEOUT_SECONDS", "900"))


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- HTTP helpers
def _request(url, method="GET", body=None, headers=None, context=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30, context=context) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw.decode(errors="replace")}


def litellm(method, path, body=None):
    return _request(f"{LITELLM}{path}", method, body, {"Authorization": f"Bearer {MASTER}"})


_k8s_ctx = None


def k8s(method, path, body=None):
    global _k8s_ctx
    if _k8s_ctx is None:
        _k8s_ctx = ssl.create_default_context(cafile=os.environ.get("K8S_CA", f"{SA_DIR}/ca.crt"))
    token = open(os.environ.get("K8S_TOKEN_FILE", f"{SA_DIR}/token")).read().strip()
    return _request(f"{K8S}{path}", method, body, {"Authorization": f"Bearer {token}"}, _k8s_ctx)


# ------------------------------------------------------------- Kubernetes ops
def get_secret_value(ns, name, key):
    code, obj = k8s("GET", f"/api/v1/namespaces/{ns}/secrets/{name}")
    if code == 404:
        return None
    if code != 200:
        raise RuntimeError(f"read secret {ns}/{name}: HTTP {code} {obj}")
    return obj.get("stringData", {}).get(key) or _b64(obj.get("data", {}).get(key))


def _b64(v):
    import base64
    return base64.b64decode(v).decode() if v else None


def put_secret(ns, name, data, labels):
    body = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
            "metadata": {"name": name, "namespace": ns, "labels": labels},
            "stringData": data}
    code, obj = k8s("PUT", f"/api/v1/namespaces/{ns}/secrets/{name}", body)
    if code == 404:
        code, obj = k8s("POST", f"/api/v1/namespaces/{ns}/secrets", body)
    if code not in (200, 201):
        raise RuntimeError(f"write secret {ns}/{name}: HTTP {code} {obj}")


def delete_secret(ns, name):
    code, obj = k8s("DELETE", f"/api/v1/namespaces/{ns}/secrets/{name}")
    if code not in (200, 202, 404):
        raise RuntimeError(f"delete secret {ns}/{name}: HTTP {code} {obj}")


# ---------------------------------------------------------------- LiteLLM ops
def wait_ready():
    deadline = time.time() + READY_TIMEOUT
    while True:
        try:
            code, _ = _request(f"{LITELLM}/health/readiness")
            if code == 200:
                return
        except OSError as e:
            code = str(e)
        if time.time() > deadline:
            raise RuntimeError(f"LiteLLM not ready after {READY_TIMEOUT}s (last: {code})")
        log(f"waiting for LiteLLM readiness ({code})")
        time.sleep(10)


def key_body(t, key):
    body = {
        "key": key,
        "key_alias": ALIAS_PREFIX + t["name"],
        "models": t.get("models", []),
        "rpm_limit": t.get("rpm"),
        "tpm_limit": t.get("tpm"),
        "max_parallel_requests": t.get("maxParallel"),
        "max_budget": t.get("maxBudget"),
        "budget_duration": t.get("budgetDuration"),
        "metadata": {"managed_by": MANAGED_BY, "tenant": t["name"], "owner": t.get("owner", "")},
    }
    return {k: v for k, v in body.items() if v is not None}


def upsert_key(t, key):
    code, _ = litellm("GET", "/key/info?" + urllib.parse.urlencode({"key": key}))
    if code == 200:
        code, obj = litellm("POST", "/key/update", key_body(t, key))
        action = "updated"
    elif code in (400, 404):
        code, obj = litellm("POST", "/key/generate", key_body(t, key))
        action = "created"
    else:
        raise RuntimeError(f"/key/info for tenant {t['name']}: HTTP {code}")
    if code != 200:
        raise RuntimeError(f"{action} key for tenant {t['name']} failed: HTTP {code} {obj}")
    log(f"  {action:7} tenant:{t['name']:<16} rpm={t.get('rpm')} tpm={t.get('tpm')} "
        f"parallel={t.get('maxParallel')} budget={t.get('maxBudget')}/{t.get('budgetDuration')} models={t.get('models')}")


def managed_aliases():
    aliases, page = set(), 1
    while True:
        code, obj = litellm("GET", "/key/list?" + urllib.parse.urlencode(
            {"return_full_object": "true", "size": 100, "page": page}))
        if code != 200:
            raise RuntimeError(f"/key/list: HTTP {code} {obj}")
        for k in obj.get("keys", []):
            if isinstance(k, dict) and (k.get("key_alias") or "").startswith(ALIAS_PREFIX) \
                    and (k.get("metadata") or {}).get("managed_by") == MANAGED_BY:
                aliases.add(k["key_alias"])
        if page >= int(obj.get("total_pages") or 1):
            return aliases
        page += 1


# ------------------------------------------------------------------------ main
def main():
    if not MASTER:
        sys.exit("LITELLM_MASTER_KEY is not set")
    tenants = json.load(open(TENANTS_FILE))
    names = [t["name"] for t in tenants]
    if len(names) != len(set(names)):
        sys.exit(f"duplicate tenant names: {names}")

    wait_ready()
    log(f"reconciling {len(tenants)} tenant(s)")
    labels = {"app.kubernetes.io/managed-by": MANAGED_BY}

    for t in tenants:
        secret_name = f"tenant-key-{t['name']}"
        key = get_secret_value(NAMESPACE, secret_name, "api-key")
        if not key:
            key = "sk-" + secrets.token_urlsafe(32)   # generated in-cluster, never in Git or logs
            put_secret(NAMESPACE, secret_name, {"api-key": key}, {**labels, "tenant": t["name"]})
            log(f"  generated key secret {NAMESPACE}/{secret_name}")
        upsert_key(t, key)
        d = t.get("deliverTo")
        if d:
            put_secret(d["namespace"], d["secretName"], {d.get("key", "api-key"): key},
                       {**labels, "tenant": t["name"]})
            log(f"  delivered to {d['namespace']}/{d['secretName']}")

    desired = {ALIAS_PREFIX + n for n in names}
    stale = sorted(managed_aliases() - desired)
    if stale:
        code, obj = litellm("POST", "/key/delete", {"key_aliases": stale})
        if code != 200:
            raise RuntimeError(f"/key/delete {stale}: HTTP {code} {obj}")
        for alias in stale:
            delete_secret(NAMESPACE, f"tenant-key-{alias[len(ALIAS_PREFIX):]}")
        log(f"  pruned {stale}")
    log("done")


if __name__ == "__main__":
    main()
