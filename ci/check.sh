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

# Pinned Python tools (PyYAML for the policy check, ansible-core + ansible-lint) in a throwaway venv,
# reinstalled when ci/requirements.txt changes. Same versions in GitHub Actions and on a laptop.
want="$(shasum ci/requirements.txt | cut -c1-12)"
if [[ ! -x .ci-venv/bin/python || "$(cat .ci-venv/.req 2>/dev/null)" != "$want" ]]; then
  [[ -x .ci-venv/bin/python ]] || python3 -m venv .ci-venv
  .ci-venv/bin/pip install -q --disable-pip-version-check -r ci/requirements.txt && echo "$want" > .ci-venv/.req
fi
PY=.ci-venv/bin/python
VBIN="$PWD/.ci-venv/bin"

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
if bash -n lab.sh ci/check.sh && python3 -m py_compile gpu/*.py ceph/*.py slurm/*.py netbox/*.py ist/*.py ci/policy.py ansible/callback_plugins/*.py; then
  ok "lab.sh and Python simulators compile"
else bad "syntax"; fi
find . -name __pycache__ -path './gpu/*' -o -name __pycache__ -path './ceph/*' -o -name __pycache__ -path './slurm/*' \
  -o -name __pycache__ -path './netbox/*' -o -name __pycache__ -path './ci/*' -o -name __pycache__ -path './ist/*' \
  -o -name __pycache__ -path './ansible/*' | xargs rm -rf

step "NetBox source of truth: validate"
if python3 netbox/sot.py validate; then ok "sot.json"; else bad "netbox validate"; fi

step "Ansible: syntax check + ansible-lint (production profile)"
if (cd ansible && ANSIBLE_CONFIG=ansible.cfg PATH="$VBIN:$PATH" ansible-playbook --syntax-check site.yml >/dev/null 2>&1) \
   && (cd ansible && ANSIBLE_CONFIG=ansible.cfg PATH="$VBIN:$PATH" ansible-lint -q); then
  ok "ansible playbooks"
else bad "ansible (run: ./lab.sh ansible lint)"; fi

step "Delivery standards: a clean fleet passes L10 review, BMC audit and the simulator part of the IST"
T="$(mktemp -d)"
if L10_DIR="$T/l10" BMC_STATE="$T/bmc.json" python3 gpu/l10.py check --no-files >/dev/null \
   && L10_DIR="$T/l10" BMC_STATE="$T/bmc.json" python3 gpu/bmc.py audit --no-files >/dev/null \
   && L10_DIR="$T/l10" BMC_STATE="$T/bmc.json" python3 ist/ist.py --quick --no-files; then
  ok "l10-requirements.json, bmc-standard.json and the IST agree with NetBox and the locked versions"
else bad "delivery standards (a standard file and NetBox disagree, or a simulator broke)"; fi
rm -rf "$T"

step "Terraform: fmt"
if command -v terraform >/dev/null; then
  if terraform fmt -check -recursive terraform; then ok "terraform fmt"; else bad "terraform fmt (run: terraform fmt -recursive terraform)"; fi
else echo "terraform not installed: skipped"; fi

echo
if [[ $fail == 0 ]]; then printf '\033[1;32mCI passed\033[0m\n'; else printf '\033[1;31mCI failed\033[0m\n'; fi
exit $fail
