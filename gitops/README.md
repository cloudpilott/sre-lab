# GitOps delivery: Git → Argo CD → Argo Rollouts

Nobody runs `kubectl apply` or `helm upgrade` against this app. Git says what should run. Argo CD makes the cluster
match it, and Argo Rollouts decides whether a new version gets all the traffic.

| Piece | Where | Job |
|---|---|---|
| CI | `.github/workflows/ci.yml` → `ci/check.sh` | On every PR: render the app, validate schemas (kubeconform, incl. CRDs), enforce policy (`ci/policy.py`), post the rendered diff as a release preview. Never touches the cluster |
| Desired state | `gitops/apps/web/` (kustomize) | Rollout, Services, ServiceMonitor, AnalysisTemplate, SLO, synthetic traffic, Ingress |
| GitOps controller | Argo CD, Application `web` (`gitops/argocd/web-app.yaml`) | Polls Git every 30 s; `automated` + `prune` + `selfHeal` |
| Progressive delivery | Argo Rollouts | Canary 20% → 60% → 100%, gated by the canary's 5xx ratio from Prometheus |

## A release, in real time

1. **PR**: `./lab.sh cicd release 6.17.0` changes `newTag` in `kustomization.yaml` (and the UI message in
   `config.env`). Commit it on a branch, push, open the PR.
2. **CI** (about 1 minute): the checks pass or the PR can't merge. The job summary shows the rendered diff: exactly what
   Argo CD will apply.
3. **Merge**: within 30 s Argo CD sees the new commit. The app goes `OutOfSync`, then auto-syncs: it applies the new
   Rollout spec. Nothing else changes, because nothing else changed in Git.
4. **Canary**: Rollouts starts 1 new pod (20% of 5). The `web` Service sends it about a fifth of the traffic.
   `web-canary` selects only that pod, so Prometheus can measure it alone.
5. **Analysis** (every 20 s, after 30 s): `canary 5xx / canary requests` over 1 minute. `≤ 0.05` passes.
   After 90 s at 20% it goes to 60%, then waits 60 s, then 100%.
6. **Promoted**: the old ReplicaSet scales to 0. Argo CD shows `Synced / Healthy` at the new commit.

If the analysis fails twice, Rollouts **aborts**: the canary is scaled away and the stable pods carry on. The Rollout
is `Degraded` and Argo CD shows the app `Degraded`, because Git still asks for the bad version. The fix also goes
through Git: `git revert` the release (or fix forward) and push.

Config is code too: a change to `config.env` changes the ConfigMap's hash suffix, which changes the pod template, so
it gets the same canary as a new image.

## Commands

```bash
./lab.sh cicd status | watch        # Git, Argo CD sync/health, canary step, pods (stable/canary), analysis values
./lab.sh cicd sync                  # make Argo CD read Git now
./lab.sh cicd promote | abort | retry
./lab.sh cicd ui                    # Argo CD, Rollouts dashboard, web, GitHub Actions
```

The Rollouts dashboard has no login. It's reachable only on the Mac's private Multipass network.
The Argo CD admin password is in the `argocd-initial-admin-secret` Secret (`./lab.sh cicd ui` prints the command).

## What's simplified

- **Image build**: podinfo is an upstream image, so CI doesn't build one. In production CI would build and scan
  (Trivy), push `image:<git sha>`, and open the tag-bump PR itself (or Argo CD Image Updater would).
- **Traffic split** is by replica count (1 of 5 pods). With a mesh or Traefik/NGINX traffic routing, Rollouts sets
  exact weights (say 5%) independently of replicas.
- **Git polling** every 30 s instead of a GitHub webhook to Argo CD.
- **One cluster, one app.** Real setups use app-of-apps or ApplicationSets, one folder per environment
  (dev → staging → prod), and promotion between environments as PRs.
