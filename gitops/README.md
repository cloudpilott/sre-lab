# GitOps delivery: Git → Argo CD → Argo Rollouts, staging then prod

Nobody runs `kubectl apply` or `helm upgrade` against this app. Git says what should run in each environment. Argo CD
makes the cluster match it, and Argo Rollouts decides whether a new version gets all the traffic.

```
gitops/
  apps/web/base/         the app, shared: Rollout, Services, AnalysisTemplate, ServiceMonitor, traffic, Ingress
  envs/staging/          namespace apps-staging, 2 replicas, image tag + config.env   <- releases land here
  envs/prod/             namespace apps, 5 replicas, image tag + config.env + SLO      <- only via a promotion PR
  argocd/                Applications web-staging and web (one per environment)
```

| Piece | Where | Job |
|---|---|---|
| CI | `.github/workflows/ci.yml` → `ci/check.sh` | Every PR: render **both** environments, validate schemas (kubeconform, incl. CRDs), enforce policy (`ci/policy.py`), **promotion gate**, post the rendered diff per environment. Never touches the cluster |
| Desired state | `gitops/envs/<env>/` (kustomize overlays on `apps/web/base`) | What runs where; the difference between environments is visible in two small files |
| GitOps controller | Argo CD, Applications `web-staging` and `web` | Polls Git every 30 s; `automated` + `prune` + `selfHeal` |
| Progressive delivery | Argo Rollouts | Canary 20% → 60% → 100% in each environment, gated by the canary's 5xx ratio from Prometheus |
| Secrets | Sealed Secrets controller (`kube-system`) | Decrypts `SealedSecret`s from Git. The private key never leaves the cluster |
| Image supply chain | `.github/workflows/image.yml` | gpusim exporter: build → Trivy → SBOM → GHCR → cosign signature + SBOM attestation |

## A release, then a promotion

1. **Release PR (staging)**: `./lab.sh cicd release 6.17.0` changes `newTag` and `config.env` in `envs/staging/`.
   Branch, commit, push, open the PR. CI renders both environments; only staging's diff is non-empty.
2. **Merge**: Argo CD syncs `web-staging`; the staging Rollout runs its canary and analysis (same template, its own
   namespace: the Rollout passes `metadata.namespace` to the AnalysisTemplate, so one template serves both).
3. **Soak**: watch it in staging (`./lab.sh cicd watch`, `https://web-staging.<domain>`). If it aborts, prod never saw it.
4. **Promotion PR (prod)**: `./lab.sh cicd promote-prod` copies staging's tag and config into `envs/prod/`.
   That PR **is** the approval: a reviewer, plus CI's **promotion gate**: prod may only move to the tag staging already
   runs on the base branch. Jump straight to prod with a hand edit and CI fails:
   `prod 6.16.0 -> 6.17.0, but staging on origin/main runs 6.16.0: release to staging first, promote after`.
5. **Merge**: Argo CD syncs `web`; the prod canary runs (1 of 5 pods, 20%), the analysis gates it, 60%, 100%.

If the analysis fails twice, Rollouts **aborts**: the canary is scaled away and the stable pods carry on. The Rollout
is `Degraded`, and so is the Argo CD app, because Git still asks for the bad version. The fix also goes through Git:
`git revert` the release (or fix forward) and push.

Config is code too: a change to `config.env` changes the ConfigMap's hash suffix, which changes the pod template, so
it gets the same canary as a new image.

### Why overlays, not branches per environment
One branch, one folder per environment: a promotion is a diff you can read (tag and config), CI checks every
environment on every PR, and there are no long-lived branches to merge back. Each overlay keeps its own copy of
`kustomizeconfig.yaml`, because kustomize won't load files from outside the folder it builds.

## Secrets: Sealed Secrets

A plain Secret can't go in Git (base64 is not encryption). `kubeseal` encrypts it with the controller's **public** key,
for one namespace and one name; only the controller in this cluster can decrypt it.

```bash
brew install kubeseal                                   # once (also in ./lab.sh prereqs)
./lab.sh cicd seal staging API_TOKEN=$(openssl rand -hex 16)
#   -> gitops/envs/staging/web-secrets.sealed.yaml, added to the overlay. Commit + PR like any change.
./lab.sh cicd seal-backup                               # the controller's private key -> .lab-ssh/ (gitignored)
```

- The pods mount it as a file at `/var/run/secrets/web/` (`optional: true`, so pods start before it exists). Not as an
  env var: podinfo's `/env` endpoint would print it on the Ingress.
- Sealed for `apps-staging` means it can't be decrypted in `apps`: seal prod separately with its own value.
- **Back up the sealing key.** Rebuild the cluster without it and nothing in Git can be decrypted: every secret has to
  be re-sealed. Restore it before the controller starts. The controller also renews its key every 30 days; old keys are
  kept, so old secrets still open.
- On site, the alternative is External Secrets Operator reading Vault or a cloud secret store: Git holds only a
  reference, not even the ciphertext.

## Commands

```bash
./lab.sh cicd up                    # Argo CD, Argo Rollouts, Sealed Secrets controller, apps web-staging + web
./lab.sh cicd status | watch        # per environment: Argo CD sync/health, canary step, pods, analysis values
./lab.sh cicd release <tag> [--buggy]   # staging
./lab.sh cicd promote-prod          # staging -> prod, as a PR
./lab.sh cicd sync                  # make Argo CD read Git now
./lab.sh cicd promote | abort | retry [staging|prod]
./lab.sh cicd seal <env> K=V... | seal-backup
./lab.sh cicd ui                    # Argo CD, Rollouts dashboard, web-staging, web, GitHub Actions
```

The Rollouts dashboard has no login. It's reachable only on the Mac's private Multipass network.
The Argo CD admin password is in the `argocd-initial-admin-secret` Secret (`./lab.sh cicd ui` prints the command).

## Container images: build, scan, sign

podinfo is an upstream image, so the lab's own image is the gpusim exporter (`gpu/Dockerfile`). On every PR that
touches it, `.github/workflows/image.yml` builds it, smoke-tests `/metrics`, scans it with **Trivy** (any CRITICAL with
a fix available fails the job) and generates an **SBOM** (SPDX). On `main` it also pushes
`ghcr.io/<owner>/gpusim-exporter:sha-<short>` and `:latest`, **signs** it with cosign keyless (the signature is tied to
this repo's workflow identity through GitHub OIDC: there is no private key to leak) and attaches the SBOM as a signed
attestation. The job summary prints the `cosign verify` command. Actions are pinned to commit SHAs, and Dependabot
(`.github/dependabot.yml`) proposes the bumps.

In a real cluster, an admission policy (Kyverno `verifyImages`, Sigstore policy-controller) would refuse any image
that isn't signed by that identity. The lab cluster still runs the exporter from a ConfigMap, so it doesn't need
registry access.

## What's simplified

- **Traffic split** is by replica count (1 of 5 pods). With a mesh or Traefik/NGINX traffic routing, Rollouts sets
  exact weights (say 5%) independently of replicas.
- **Git polling** every 30 s instead of a GitHub webhook to Argo CD.
- **One cluster, two namespaces.** Real staging and prod are separate clusters, often with an ApplicationSet
  generating one Application per cluster from the same `envs/` layout.
- **Tag bumps by hand** (`cicd release`). In production CI opens the release PR itself, or Argo CD Image Updater does.
