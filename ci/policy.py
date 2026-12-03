#!/usr/bin/env python3
"""Deployment policy for rendered Kubernetes manifests (the checks a reviewer would otherwise do by eye).

Usage: kubectl kustomize gitops/envs/prod | python3 ci/policy.py -
Exit 1 with one line per violation. Production equivalents: Kyverno / OPA Gatekeeper in the cluster, conftest in CI.
"""
import sys
import yaml

WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet", "Rollout", "Job", "CronJob"}


def pod_spec(obj):
    spec = obj.get("spec", {})
    if obj["kind"] == "CronJob":
        spec = spec.get("jobTemplate", {}).get("spec", {})
    return spec.get("template", {}).get("spec", {})


def check(obj):
    kind, name = obj["kind"], obj["metadata"]["name"]
    where = f"{kind}/{name}"
    bad = []
    pod = pod_spec(obj)
    psc = pod.get("securityContext", {})
    for c in pod.get("containers", []):
        w = f"{where} container {c['name']}"
        sc = {**psc, **c.get("securityContext", {})}
        image = c.get("image", "")
        tag = image.rsplit(":", 1)[1] if ":" in image.rsplit("/", 1)[-1] else ""
        if not tag or tag == "latest":
            bad.append(f"{w}: image '{image}' must be pinned to a version tag (not latest)")
        res = c.get("resources", {})
        for r in ("cpu", "memory"):
            if r not in res.get("requests", {}):
                bad.append(f"{w}: no {r} request (the scheduler can't place it safely)")
        if "memory" not in res.get("limits", {}):
            bad.append(f"{w}: no memory limit (one leak can take the node down)")
        if kind not in ("Job", "CronJob"):
            for p in ("readinessProbe", "livenessProbe"):
                if p not in c:
                    bad.append(f"{w}: no {p} (a rolling update can't tell if the new pod works)")
        if not sc.get("runAsNonRoot"):
            bad.append(f"{w}: runAsNonRoot is not set")
        if sc.get("allowPrivilegeEscalation", True):
            bad.append(f"{w}: allowPrivilegeEscalation must be false")
        if sc.get("privileged"):
            bad.append(f"{w}: privileged containers are not allowed")
    if kind == "Rollout":
        canary = obj["spec"].get("strategy", {}).get("canary")
        if not canary:
            bad.append(f"{where}: must use a canary strategy")
        elif not canary.get("analysis") and not any("analysis" in s for s in canary.get("steps", [])):
            bad.append(f"{where}: canary has no analysis, so nothing can stop a bad release automatically")
    return bad


def main():
    src = sys.stdin if sys.argv[1:] in ([], ["-"]) else open(sys.argv[1])
    docs = [d for d in yaml.safe_load_all(src) if d]
    bad, n = [], 0
    for d in docs:
        if d.get("kind") in WORKLOADS:
            n += 1
            bad += check(d)
    for b in bad:
        print(f"POLICY  {b}")
    print(f"policy: {n} workloads, {len(bad)} violations")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
