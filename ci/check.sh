#!/usr/bin/env bash
# CI checks: the same script runs in GitHub Actions (.github/workflows/ci.yml) and locally (./lab.sh cicd ci).
# Anything that fails here never reaches Argo CD, because the PR can't merge.
set -euo pipefail
cd "$(dirname "$0")/.."
OUT="${RUNNER_TEMP:-$(mktemp -d)}"
fail=0
step() { printf '\n\033[1;34m--- %s\033[0m\n' "$*"; }
ok()   { printf '\033[32mPASS\033[0m %s\n' "$*"; }
bad()  { printf '\033[31mFAIL\033[0m %s\n' "$*"; fail=1; }

# PyYAML for the policy check (preinstalled on most CI images; a throwaway venv otherwise)
PY=python3
if ! $PY -c 'import yaml' 2>/dev/null; then
  [[ -x .ci-venv/bin/python ]] || { python3 -m venv .ci-venv && .ci-venv/bin/pip install -q --disable-pip-version-check pyyaml; }
  PY=.ci-venv/bin/python
fi

CRDS='https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
schema() {   # $1 = rendered file
  if command -v kubeconform >/dev/null; then
    kubeconform -strict -summary -schema-location default -schema-location "$CRDS" "$1"
  else
    echo "kubeconform not installed: schema check skipped locally (brew install kubeconform). CI always runs it."
  fi
}

step "GitOps app: render (kustomize)"
if kubectl kustomize gitops/apps/web > "$OUT/web.yaml"; then ok "gitops/apps/web renders ($(grep -c '^kind:' "$OUT/web.yaml") objects)"; else bad "kustomize build"; fi

step "GitOps app: schema (kubeconform, incl. Argo Rollouts / Prometheus Operator / Sloth CRDs)"
if schema "$OUT/web.yaml"; then ok "schemas"; else bad "schema validation"; fi

step "GitOps app: deployment policy"
if $PY ci/policy.py "$OUT/web.yaml"; then ok "policy"; else bad "policy"; fi

step "Helm: podinfo demo chart with values/podinfo.yaml"
if command -v helm >/dev/null; then
  helm repo add podinfo https://stefanprodan.github.io/podinfo >/dev/null 2>&1 || true
  helm repo update podinfo >/dev/null 2>&1 || true
  if sed 's/__DOMAIN__/ci.example.com/g' values/podinfo.yaml \
       | helm template podinfo podinfo/podinfo -n demo -f - > "$OUT/podinfo.yaml" && schema "$OUT/podinfo.yaml"; then
    ok "podinfo chart renders and validates"
  else bad "podinfo chart"; fi
else echo "helm not installed: skipped"; fi

step "Simulators and scripts: syntax"
if bash -n lab.sh ci/check.sh && python3 -m py_compile gpu/*.py ceph/*.py slurm/*.py netbox/*.py ci/policy.py; then
  ok "lab.sh and Python simulators compile"
else bad "syntax"; fi
find . -name __pycache__ -path './gpu/*' -o -name __pycache__ -path './ceph/*' -o -name __pycache__ -path './slurm/*' \
  -o -name __pycache__ -path './netbox/*' -o -name __pycache__ -path './ci/*' | xargs rm -rf

step "NetBox source of truth: validate"
if python3 netbox/sot.py validate; then ok "sot.json"; else bad "netbox validate"; fi

step "Terraform: fmt"
if command -v terraform >/dev/null; then
  if terraform fmt -check -recursive terraform; then ok "terraform fmt"; else bad "terraform fmt (run: terraform fmt -recursive terraform)"; fi
else echo "terraform not installed: skipped"; fi

echo
if [[ $fail == 0 ]]; then printf '\033[1;32mCI passed\033[0m\n'; else printf '\033[1;31mCI failed\033[0m\n'; fi
exit $fail
