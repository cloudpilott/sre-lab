# SRE Exercises

Before each drill: `./lab.sh snapshot pre-<name>`. Keep `./lab.sh load` running in another terminal
so there is traffic. For every drill, write down: **detect → triage → mitigate → postmortem**.

## Level 1 — Observability basics
1. **Find the golden signals.** Open *podinfo - Golden Signals*. Run `./lab.sh load`. Explain each panel's shape.
2. **PromQL.** Write queries for: the pod with the most restarts; node memory % used;
   the top 5 containers by CPU throttling (`container_cpu_cfs_throttled_periods_total`).
3. **LogQL.** In Explore → Loki: `{namespace="demo"} | json | level="error"`. Count errors per pod per minute.
4. **SLOs.** Open the *SLOs* folder (Sloth dashboards). How much error budget is left?
   What is the burn rate during a load test?

## Level 2 — Alerting
5. **Wire up notifications.** Add an Alertmanager receiver (Slack incoming webhook, or a local
   `webhook.site`-style receiver) to `values/kube-prometheus-stack.yaml` under `alertmanager.config`.
   Route `severity=critical` → page, `warning` → ticket channel. Re-run `./lab.sh platform`.
6. **Trigger the page.** `helm upgrade podinfo podinfo/podinfo -n demo --reuse-values --set faults.error=true`
   plus load. How long until `PodinfoAvailabilityBurn` fires? Why that long? (Read the generated
   rule: `kubectl get prometheusrule -n demo -o yaml`.)
7. **Alert hygiene.** Find any alerts that fire on a healthy lab (Alertmanager UI). Silence or fix each one, and justify the choice.

## Level 3 — Failure drills
8. **Pod loss:** `./lab.sh chaos pod-kill`. Did users notice? Add a PodDisruptionBudget and readiness probe tuning.
9. **Latency:** `./lab.sh chaos network-delay`. Which SLO burns? Does the k6 threshold fail?
10. **Saturation:** `./lab.sh chaos cpu-stress` while loading. Watch HPA (`kubectl get hpa -n demo -w`).
11. **Node loss:** `multipass stop w2`. How long until pods reschedule? (Hint: node-monitor-grace-period,
    tolerationSeconds for `node.kubernetes.io/unreachable`.) Bring it back: `multipass start w2`.
12. **Disk pressure:** `multipass exec w1 -- sudo fallocate -l 14G /fill`. Observe evictions and the
    `NodeFilesystemSpaceFillingUp` alert. Clean up: `multipass exec w1 -- sudo rm /fill`.
13. **DNS:** `./lab.sh chaos dns-failure`. What breaks, and what do the logs say?
14. **Control plane:** `multipass stop cp1`. What still works? (Running pods: yes. New scheduling: no.)

## Level 4 — Reliability engineering
15. **Capacity:** raise k6 VUs until the latency SLO breaks. Document the max sustainable req/s per pod.
    Right-size requests/limits from real usage.
16. **Bad deploy:** `helm upgrade podinfo podinfo/podinfo -n demo --reuse-values --set image.tag=does-not-exist`.
    Detect it, roll back, and measure time to recover.
17. **Game day:** have a friend (or a random script) run a hidden chaos experiment. You get
    only alerts and dashboards. Time to detect / time to mitigate.
18. **Toil:** automate the fix for one runbook (e.g. a CronJob or a small controller).

## Level 5 — GPU fleet (simulated 8x H100, `./lab.sh gpu up`)
Runbook: `runbooks/gpu-ib-faults.md`. Dashboard: *GPU Fleet - H100 + InfiniBand*. Fake node shell: `./lab.sh gpu ssh <node>`.
19. **Baseline.** On a healthy fleet, record from Grafana and the shell: GPU temp/clock/power range, `all_reduce_perf` busbw
    at 8 GB (`./lab.sh gpu nccl`), and IB PortXmitWait rate. You will compare every drill against these.
20. **Scheduling meets hardware.** `./lab.sh gpu fault xid79 h100-04 2`. Explain why `llm-train-*` is Pending
    (`kubectl describe pod`), and which alert fired first. Cordon, drain, then run `dcgmi diag -r 3` on the node.
21. **ECC triage.** Inject `xid94`, `xid95` and `row-remap-fail` on three different nodes. For each, decide: reset, reboot or RMA.
    Which `nvidia-smi -q -d ROW_REMAPPER` field decides it?
22. **Not the hardware.** `./lab.sh gpu fault xid31 h100-06`. Gather the evidence that you'd send back to the user instead of an RMA.
23. **Stragglers.** Inject `thermal` and, separately, `power-brake`. Both make the job slow with no crash. Find the node from metrics alone,
    then tell the two apart in `nvidia-smi -q -d PERFORMANCE`.
24. **Fabric.** Inject `ib-symbol`, `ib-degraded` and `ib-congestion` (one at a time). Which shows up in `ibdiagnet`, which only in
    `perfquery`, which only in NCCL busbw? Which should never become an RMA?
25. **Catch it early.** `./lab.sh gpu fault nvlink h100-02 5`. You have 20 minutes before it turns into Xid 74 and kills the job.
    Detect, cordon and drain in time.
26. **Blind drills.** `./lab.sh gpu drill 1`, then `2`, then `3`. Work only from the ticket, alerts, kubectl and the node shell.
    Record time to detect, time to the right action, and anything you'd have wrongly RMA'd.
27. **Alert design.** `GPUXidHardware` lists Xid values one by one. Rewrite it with a recording rule and a label so the Xid class
    (app / hardware / degrading) drives routing: app → ticket to the user's team, hardware → page the infra on-call.

## Level 6 — Ceph storage (simulated 24-OSD cluster, `./lab.sh ceph up`)
Runbook: `runbooks/ceph-faults.md`. Dashboard: *Ceph Cluster - storage (sim)*. Admin shell: `./lab.sh ceph ssh` (ceph-01).
28. **Baseline.** On a healthy cluster, record `ceph -s`, `ceph osd df` (min/max %USE, STDDEV), `ceph osd perf` and pool
    MAX AVAIL. Read `ceph/faults/00-healthy/` until the normal output is boring.
29. **Watch recovery.** `./lab.sh ceph fault disk-fail 13`. Run `ceph -s` every few minutes for 30 min. Note when the OSD
    goes from down/in to out, when backfill starts, and when HEALTH_WARN clears. Why does `OSD_DOWN` disappear before recovery ends?
30. **Software or hardware?** Inject `osd-crash` and `disk-fail` on two different OSDs. Collect the evidence that tells
    them apart (crash info, journal, dmesg, smartctl, lsblk) and write the action for each.
31. **Capacity that isn't.** Inject `nearfull`, clear, then `osd-full`. In both, the cluster is ~60% used. Explain MAX AVAIL
    in `ceph df` and find the different root causes (`ceph balancer status` vs `ceph osd tree`).
32. **Planned maintenance.** Write the checklist for rebooting ceph-03 (a mon host) without moving data. Then inject
    `flags-left ceph-03` and explain what your checklist's last step would have prevented.
33. **Quorum.** Inject `mon-disk-full ceph-02`. What happens if ceph-01 now dies? Find the root cause from the host alone.
34. **The slow checkpoint.** `./lab.sh ceph fault slow-ops`. Find the OSD from Grafana alone, then prove it's the disk.
    Why does one slow OSD out of 24 slow down the whole llm-train checkpoint?
35. **Network.** `./lab.sh ceph fault mtu-mismatch ceph-05`. Show why a plain `ping` passes and the cluster still flaps.
36. **Blind drills.** `./lab.sh ceph drill 1`, `2`, `3`. Work only from the ticket, alerts and the shells. Record time to the
    right action, and anything you'd have done that would have made it worse.
37. **Combined.** Run `./lab.sh gpu drill 2` and `./lab.sh ceph drill 2` together. Two tickets arrive at once: triage which
    one blocks training, and in what order you work them.

## Level 7 — Delivery: build standard and acceptance testing (`./lab.sh gpu atp`)
Reference: `gpu/README.md` → *Acceptance testing*. Files: `gpu/locked-versions.json`, `gpu/atp-thresholds.json`, reports in `gpu/reports/`.
38. **Golden run.** On a healthy fleet run `./lab.sh gpu atp`. Read the report: which step dominates the wall time, and what
    would you change so the next AI Factory hands over faster?
39. **After the RMA.** `./lab.sh gpu fault fw-drift h100-06 2`. The node works perfectly. Find the problem with
    `./lab.sh gpu compliance`, then prove it by hand on the node (`ibstat`, `flint`, `dmesg`). Write the part-swap runbook step that prevents it.
40. **The re-image.** `./lab.sh gpu fault fm-mismatch h100-04`. Seven ATP checks fail. Which one is the root cause, and why are the
    others consequences? Find the exact log line that says why Fabric Manager won't start.
41. **Silent slowness.** `./lab.sh gpu fault pcie-downtrain h100-02 3`. Nothing logs an error. Which three checks catch it, and
    what would you ask remote hands to do?
42. **The checkpoint that crawls.** `./lab.sh gpu fault gds-compat h100-05`. Why does GDS keep "working" at a third of the speed?
    Which version drift caused it, and how do you stop it happening on the next image?
43. **ATP or monitoring?** Inject `sbe-storm`, `xid31` and `ib-congestion` one at a time and run `./lab.sh gpu atp h100-03` (or the node you chose).
    All three pass. For each, explain why that's correct, and what catches it instead.
44. **Change the standard.** A new driver is approved. Update `gpu/locked-versions.json` in a branch, run `./lab.sh gpu compliance`, and
    write the PR description: what changes, the rollout order (one node, then a rack, then all), and the rollback.
45. **Handover pack.** Combine an ATP report, the `nccl` cluster result and the as-built versions into a one-page handover note for Operations,
    with open defects, owners and the hypercare plan.

## Level 8 — Source of truth, Slurm and customer handover
References: `netbox/README.md`, `slurm/README.md`, `gpu/README.md` → *Customer acceptance report*.
46. **Follow one MAC.** Pick `h100-05` in `./lab.sh netbox show h100-05`. Find its eno1 MAC in every place it's rendered to
    (`terraform/maas/fleet.auto.tfvars.json`, the leaf config, the inventory). What breaks, and where, if someone edits the
    tfvars by hand instead of NetBox?
47. **Onboard a customer.** Assign `h100-[01-04]` to `acme-ai`, render, and read `./lab.sh netbox plan` line by line: which switch
    ports change, and why do 32 HCAs join a PKey? Apply it. Then unassign and see the plan reverse.
48. **Cabling drills.** `./lab.sh netbox drill` until you've seen all four. For `miscable`, explain why `ibstat` and the ATP's
    IB check both pass, and why a rail-optimized fabric still suffers.
49. **Read the scheduler.** `./lab.sh slurm demo`, then explain every column of `squeue` and `sinfo`, and why the HPL job landed
    on the node it did. Read `cat slurm-<id>.out` for each job.
50. **Same symptom, two causes.** `./lab.sh slurm add gres-conf h100-03`, then separately `./lab.sh gpu fault xid79 h100-03`.
    `sinfo -R` says the same thing both times. What one command on the node tells them apart, and why does each need a
    manual `state=resume` after the fix?
51. **Slurm drills.** `./lab.sh slurm drill 3` until you've seen every fault. For each, write which log or command gave
    the answer away, and the line you'd add to the maintenance checklist.
52. **What health checks can't see.** Run the `thermal` drill. Why does NHC leave the node in service, and which tool would
    have caught it before the customer did?
53. **Ship it.** On a fresh lab run `./lab.sh gpu handover`: it's a DRAFT. Make every gate pass without editing the report
    script, then read the customer report as if you were the customer. Now inject `pcie-downtrain` and regenerate. What does
    the customer see, what is billed, and what goes in the exception plan?

## Level 9 — GPU passthrough to VMs (`./lab.sh gpu vfio`)
Reference: `runbooks/gpu-passthrough.md`, `gpu/README.md` → *GPU passthrough*.
54. **Two paths.** Put `h100-08` in VM mode. Compare `lspci -nnk -s 18:00.0` on h100-08 and on h100-07, then `nvidia-smi` on
    the host and inside the VM. Draw both paths from the GPU to the workload, naming every driver and component.
55. **What Kubernetes sees.** With the cluster up, run `./lab.sh gpu vfio status` and `kubectl describe node h100-08`. Which
    resource replaced `nvidia.com/gpu`, who would request it, and where did the `llm-train` pod from that node go?
56. **Read the VM.** `virsh dumpxml tenant-vm-01` on the host: why 12 hostdevs and not 8, why NUMA cells, and what the
    `-fw_cfg` line is for.
57. **Passthrough drills.** `./lab.sh gpu vfio drill` until you've seen all six. For each, the first command that gave it away.
58. **Why not the override?** In `group-shared`, someone suggests `pcie_acs_override=downstream,multifunction`. Write the
    reply: what it does, and why a multi-tenant GPU cloud must not use it.
59. **The mode-change SOP.** Write the steps to take a node from container to VM mode and back with no failed customer pods:
    drain, label, verify (host and Kubernetes), start the VM, accept it (what do you run inside the guest?), hand over.

## Level 10 — CI/CD: GitHub Actions → Argo CD → canary (`./lab.sh cicd`)
Reference: `gitops/README.md`. Setup: `./lab.sh cicd up`, then `./lab.sh cicd watch` in a second terminal.
60. **Follow one release.** `./lab.sh cicd release 6.17.0`, open a PR and merge it once CI is green. Write a timeline
    with timestamps: PR opened, CI finished, merge, Argo CD sync, canary pod Ready, each analysis value, 60%, 100%. Where
    did the time go, and what would you change to make it faster without making it riskier?
61. **CI says no.** On a branch, remove the memory limit from `rollout.yaml` and push. Which check fails, what does it
    say, and why does that rule matter on a node that also runs other customers' pods? Then try `newTag: latest`.
62. **Bad release.** `./lab.sh cicd release 6.17.0 --buggy` and ship it. Which analysis values stopped it, how many users
    saw errors (estimate from the traffic split and duration), and what state are Argo CD and the Rollout left in?
    Recover the GitOps way.
63. **Drift.** `kubectl -n apps scale rollout web --replicas=1`, then `kubectl -n apps delete svc web-canary`. What
    happens, how fast, and where in Argo CD can you see it? When would you turn `selfHeal` off, and what replaces it?
64. **Tune the gate.** The analysis needs 30 s of delay and 2 failures to abort. Work out the worst case: how long a
    release that fails every request runs at 20%. Change one setting to halve it and say what it costs you.
65. **Upgrade the platform itself.** Write the PR plan for upgrading Argo CD by one minor version in this lab: what you read
    first, how you test it, what breaks if the controller is down for 5 minutes (and what doesn't), and the rollback.

## Level 11 — Delivery II: vendor evidence, BMCs, automation, IST
References: `gpu/README.md` (L10, BMC), `ansible/README.md`, `ist/README.md`.
66. **Read a vendor pack.** `./lab.sh gpu l10 show h100-03 --json`. Find, without the checker: the burn-in length, the
    hottest GPU, the intra-node NCCL busbw and the vendor's own pass mark. Why does the PO set a higher bar than the vendor?
67. **Reject with reasons.** `./lab.sh gpu l10 drill 3` three times. For every finding write the one-line message to the
    vendor and its category (RMA / RETEST / DATA / UPDATE) **before** you run `check`. Where did you disagree with the tool?
68. **The PASS that isn't.** Find a drill where the vendor's result says PASS and you still reject the server. Explain to
    a project manager, in two sentences, why a re-run that passed doesn't clear the first failure.
69. **New delivery.** `./lab.sh gpu bmc factory`, then `audit`. Which deviations affect performance, which security,
    which provisioning (MAAS)? `apply --dry-run`, read every request, then `apply`. Why does the audit still fail? Finish it.
70. **BMC drills.** `./lab.sh gpu bmc drill` until you've seen all thirteen. Solve each with Redfish GETs and `ipmi` first,
    and write the first path that gave it away. Which ones need a reboot to fix, and what must happen before that reboot?
71. **Dry run first.** `./lab.sh ansible setup`, then `./lab.sh ansible check`. Read the diff for cp1: which change has
    the biggest blast radius if it's wrong, and what in the playbook protects against it? Then `apply` and run it again:
    what does `changed=0` prove?
72. **Time the automation.** After an apply, `./lab.sh ansible report`. Which task is the slowest, and what would you change
    to make the next 100-node run faster? Inject `fw-drift` on a GPU node and run `./lab.sh ansible gpu`.
73. **First IST.** `./lab.sh ist`. For every FAIL and WARN: is it a real gap or a test problem? Fix the real ones (hint:
    exercise 5, a PodDisruptionBudget, Git) and rerun until it's clean. Which tests are simulated and which are real?
74. **IST under fault.** Inject one GPU, one Ceph and one NetBox fault, run `./lab.sh ist --quick`, and map each failure
    back to its fault. Which fault did the IST *not* catch, and which earlier stage (L10, BMC, ATP) should have?
75. **Restore for real.** Write the runbook to restore the k3s datastore from `/var/backups/k3s/` on cp1 (stop, copy,
    remove WAL/SHM, start, verify). Take a `./lab.sh snapshot` first, then do it. What is the RPO with one backup per IST run?

## Level 12 — Ansible at fleet scale, environments, supply chain
References: `ansible/README.md`, `gitops/README.md`.
76. **Vault.** `./lab.sh ansible vault-init`, then `git diff ansible/group_vars/gpu/`. What's in Git, what isn't, and
    who can read the BMC password? Run `./lab.sh ansible rollout --limit h100-01 -vvv`: find the password task's output.
    Then `rekey`: when would you do that on a real project?
77. **Canary rollout.** `./lab.sh gpu bmc factory`, `./lab.sh gpu bmc add job-fails h100-04`, `./lab.sh ansible rollout`.
    Which nodes changed, which didn't, and which line of the playbook made the difference? Diagnose h100-04 from Redfish
    (`./lab.sh gpu bmc get h100-04 ...`), fix it, rerun. How long would this rollout take on 64 nodes with
    `serial: [1, 3, "100%"]`, and what would you use instead?
78. **Tags.** Use `--list-tasks`, then run only the audit, then only the password rotation on h100-02. Why is the audit
    tagged `always`, and what would go wrong if it weren't?
79. **Two environments.** `./lab.sh cicd release 6.17.0`, PR, merge; watch staging only. Then hand-edit
    `gitops/envs/prod/kustomization.yaml` to `6.18.0` and run `./lab.sh cicd ci`. What does the gate say? Now do it
    properly with `./lab.sh cicd promote-prod`. What in the PR tells a reviewer this exact version already ran?
80. **A secret in Git.** `./lab.sh cicd seal staging API_TOKEN=...`, commit, and check `/var/run/secrets/web/` in a
    staging pod. Copy the sealed file into `envs/prod/`: what happens and why? Then `seal-backup`, and write the 3-line
    procedure for a rebuilt cluster.
81. **Supply chain.** Read `.github/workflows/image.yml`. Change the Dockerfile base to an old image (say
    `python:3.9-alpine3.15`) on a branch and open a PR: what does Trivy report, and does the job fail? After a merge to
    main, run the `cosign verify` from the job summary. What would stop an unsigned image from running in a cluster?

## Postmortem template
```
Title / date / severity
Impact:            who/what, duration, error budget consumed (%)
Timeline (UTC):    detection, escalation, mitigation, resolution
Root cause:        technical + contributing factors
What went well / what went poorly / where we got lucky
Action items:      owner, due date, prevent | detect | mitigate
```
