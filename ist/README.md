# Integrated system test (IST)

The ATP proves each node on its own. The IST proves the delivered system works **as a whole**, the way the customer
will use it, and that it survives failures and can be restored. Run it after the ATP, before the handover report.

```bash
./lab.sh ist                     # all 15 tests (~30 s with the cluster up)
./lab.sh ist --quick             # simulator tests only, no cluster needed
./lab.sh ist --only IST-07,IST-09
./lab.sh ist list
```

| ID | Area | Test | Runs on |
|---|---|---|---|
| IST-01 | Integration | NetBox data valid, cabling matches LLDP / ibnetdiscover / Redfish | simulator |
| IST-02 | Integration | Manufacturer L10 evidence accepted (`gpu/l10.py`) | simulator |
| IST-03 | Integration | BMCs at the standard settings (`gpu/bmc.py`) | simulator |
| IST-04 | Integration | Every node on the locked versions, a clean ATP on record | simulator |
| IST-05 | Integration | A customer-style 2-node NCCL job through Slurm reaches the InfiniBand baseline | simulator |
| IST-06 | Integration | GPUDirect Storage to VAST from every GPU, Ceph healthy | simulator |
| IST-07 | Integration | Prometheus scrapes the exporters, GPU rules evaluate, a critical probe alert reaches Alertmanager **and is routed to a real receiver** | real cluster |
| IST-08 | Integration | A container's log line reaches Loki (container → Alloy → Loki) | real cluster |
| IST-09 | HA | podinfo keeps serving while a pod is deleted, recovers, has a PodDisruptionBudget | real cluster |
| IST-10 | HA | Argo CD recreates a deleted Service from Git (selfHeal) | real cluster |
| IST-11 | HA | Losing a storage host (4 OSDs + a monitor): data still served, quorum kept | simulator |
| IST-12 | HA | A GPU fails under a running job: the job fails, the node leaves service, the rerun completes elsewhere | simulator |
| IST-13 | Backup | Online backup of the k3s datastore on cp1 (`/var/backups/k3s/`, last 3 kept), integrity check | real cluster |
| IST-14 | Recovery | The backup contains every live namespace (restorable) | real cluster |
| IST-15 | Recovery | Every config re-renders identically from NetBox, and the design files are committed to Git | simulator |

**Results.** PASS, WARN (works, but a gap remains), FAIL, or SKIP (the cluster or component isn't there; never counted
as a pass). Every test is timed: the waits in IST-08/09/10 are real recovery times. Report: `ist/reports/ist-<time>.md`
and `.json`, with the evidence for each test. Exit 1 if anything fails.

**What it touches.** HA tests on the simulators run on in-memory copies (your fault state is untouched). On the cluster it
deletes one podinfo pod, deletes `apps/web-canary` (Argo CD puts it back), runs a 20-second busybox pod in `default`,
sends a probe alert that expires after 2 minutes, and writes a backup file on cp1.

**The full restore** isn't run automatically because it stops the API server. The steps (exercise 75):
`systemctl stop k3s` → copy the backup over `/var/lib/rancher/k3s/server/db/state.db` → remove `state.db-wal` and
`state.db-shm` → `systemctl start k3s` → verify. Take a `./lab.sh snapshot` first.
