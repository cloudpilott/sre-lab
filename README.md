# SRE Lab — MacBook Pro M2 / 16 GB

A 3-node Kubernetes (k3s) cluster in Ubuntu VMs on your Mac, plus a working SRE toolchain:
metrics, logs, dashboards, SLOs with burn-rate alerts, chaos engineering and load testing. On top: a simulated
8x H100 GPU fleet and 24-OSD Ceph cluster for fault drills, GPU acceptance testing (ATP) against a locked build
standard, and a real MAAS controller driven by Terraform for bare-metal provisioning. Around those: a NetBox-style
source of truth that renders the MAAS fleet, switch and tenant-network configs, a simulated Slurm cluster on the GPU
nodes, and a customer acceptance report that only goes out when every handover gate passes.

![Architecture: Mac host, Multipass VMs (k3s + MAAS), k3s workloads, the simulated GPU and Ceph fleets, the Dell fleet modelled in Terraform, delivery (NetBox, L10, BMC, Ansible, IST, handover) and GitOps CI/CD](docs/architecture.png)

```
macOS (M2, 16 GB)
└── Multipass (QEMU + Apple Hypervisor.framework)
    ├── cp1  2 vCPU / 4 GB    k3s server (control plane + etcd/sqlite)
    ├── w1   2 vCPU / 3.5 GB  k3s agent
    ├── w2   2 vCPU / 3.5 GB  k3s agent
    │    ├── monitoring   Prometheus · Alertmanager · Grafana · Loki · Alloy · Sloth
    │    ├── chaos-mesh   Chaos Mesh controller + daemons + dashboard
    │    ├── demo         podinfo (2–6 replicas, HPA, ServiceMonitor, SLOs)
    │    ├── argocd / argo-rollouts / apps   GitOps + canary delivery of the 'web' app (./lab.sh cicd, optional)
    │    └── gpu-sim / ceph-sim   exporters for the KWOK fake fleets (h100-01..08, ceph-01..06)
    └── maas 2 vCPU / 4 GB    MAAS 3.7 region + rack, configured by Terraform (optional)
```
The k3s VMs take ~11 GB, ~5 GB stays with macOS. The optional `maas` VM adds 4 GB: stop it when you're not using it.
Close heavy apps (Chrome, Docker Desktop) while the lab runs.

## Quick start

```bash
./lab.sh prereqs     # brew: multipass, kubectl, helm, k9s, k6
./lab.sh all         # ~15–25 min: VMs -> k3s -> platform -> demo app -> 'baseline' snapshot
./lab.sh status      # prints URLs
export KUBECONFIG=$PWD/kubeconfig
k9s
```

URLs use `nip.io` (wildcard DNS that maps `grafana.<ip>.nip.io` -> `<ip>`). If your network blocks it,
add the hostnames from `./lab.sh status` to `/etc/hosts`, or `kubectl port-forward` instead.

**macOS 15 note:** the first time, macOS may ask to allow your terminal to find devices on the
local network. Allow it, or `kubectl` cannot reach the VMs (System Settings → Privacy & Security → Local Network).

## Daily use
| Command | What it does |
|---|---|
| `./lab.sh stop` / `start` | Pause the VMs to get RAM and battery back |
| `./lab.sh tls` | Trusted HTTPS for all lab URLs (mkcert wildcard cert; run `mkcert -install` once, rerun if cp1's IP changes) |
| `./lab.sh snapshot before-drill` | Save a known-good state |
| `./lab.sh restore baseline` | Roll back after you broke something |
| `./lab.sh load` | k6 ramp to 50 VUs against podinfo |
| `./lab.sh chaos` | List chaos experiments; `./lab.sh chaos network-delay` runs one |
| `./lab.sh down` | Delete everything |

## Layout
```
lab.sh                 bootstrap + day-2 helper
values/                Helm values (sized for 16 GB)
slo/                   Sloth SLO definitions -> Prometheus burn-rate alerts
dashboards/            Grafana dashboards as ConfigMaps
chaos/                 Chaos Mesh experiments
load/                  k6 scripts
runbooks/              alert runbooks
gpu/                   simulated H100 fleet: gpusim.py, atp.py (acceptance tests), handover.py (customer report), contracts/,
                       l10.py (manufacturer evidence review), bmc.py (Redfish/IPMI BMC standard)
ansible/               config push: base OS, security, monitoring agents, GPU build standard (inventory from NetBox)
ist/                   integrated system test: whole stack + HA + backup/recovery (ist.py)
ceph/                  simulated Ceph storage cluster: cephsim.py, k8s manifests, fault fixtures
maas/                  MAAS controller VM bootstrap + README
netbox/                source of truth (sot.json) + sot.py: validate, render, plan/apply, cabling check; out/ = generated
slurm/                 simulated Slurm on the GPU nodes: slurmsim.py, job scripts, rendered configs (etc/)
terraform/maas/        Terraform for MAAS: settings, zones, pools, network plan, tags, Dell fleet
gitops/                Argo CD app 'web' (kustomize: Rollout, canary analysis, SLO) + the Application definition
ci/                    CI checks (check.sh, policy.py), run by .github/workflows/ci.yml and ./lab.sh cicd ci
docs/                  architecture diagram (make_architecture.py -> .svg -> .png)
EXERCISES.md           guided SRE drills
```

## CI/CD: GitHub Actions → Argo CD → canary (`./lab.sh cicd`)
How a change reaches pods in production, end to end. The `web` app (podinfo) has a shared base
(`gitops/apps/web/base`) and one overlay per environment (`gitops/envs/staging`, `gitops/envs/prod`). A release is a
one-line diff (the image tag) in a pull request to staging; a promotion is the same diff to prod, in its own PR:

```
release PR ──> GitHub Actions: render both envs (kustomize) · kubeconform · policy · promotion gate · preview per env
merge ──> Argo CD app web-staging syncs apps-staging ──> canary + analysis (2 pods)
promote-prod PR ──> CI gate: prod may only move to what staging runs on main ──> review ──> merge
      ──> Argo CD app web syncs apps ──> Argo Rollouts canary:
          20% (1 of 5 pods) ── analysis: canary 5xx ratio from Prometheus ≤ 5% ──> 60% ──> 100%
          analysis fails twice ──> abort: canary scaled away, stable never stopped serving
```

```bash
./lab.sh cicd up                       # Argo CD + Argo Rollouts + Sealed Secrets (~0.6 GB), registers both apps
./lab.sh cicd release 6.17.0           # staging: edit Git like a developer; then commit, push / open a PR
./lab.sh cicd watch                    # per environment: sync, canary step, pods, analysis values
./lab.sh cicd promote-prod             # staging -> prod as a PR (CI promotion gate + review = the approval)
./lab.sh cicd seal staging K=V         # a secret in Git, encrypted for one namespace (kubeseal)
./lab.sh cicd release 6.17.0 --buggy   # a release that returns 5xx: watch the analysis abort it
./lab.sh cicd ci                       # the CI checks locally (same script as GitHub Actions)
```

Rollback is Git: `git revert` the release and push. Argo CD's `selfHeal` puts back any hand edit
(`kubectl scale`, `kubectl edit`) within seconds, so the cluster can't drift from Git.

The lab's own image (the gpusim exporter, `gpu/Dockerfile`) goes through `.github/workflows/image.yml`: build, smoke
test, Trivy scan (fixable CRITICAL fails it), SBOM, then on main push to GHCR and cosign keyless signing with the SBOM
as a signed attestation. Actions pinned to SHAs, Dependabot bumps them. Details: `gitops/README.md`.
Drills: `EXERCISES.md`, Level 10.

## Delivery: from vendor evidence to integrated system test
The steps between "the servers are on a truck" and "the customer signs", in order:

```
L10 evidence review ──> BMC standard (Redfish) ──> MAAS deploy ──> Ansible config push ──> ATP per node ──> IST ──> handover
 gpu/l10.py              gpu/bmc.py                  terraform/      ansible/                gpu/atp.py       ist/     gpu/handover.py
```

```bash
./lab.sh gpu l10 check          # vendor L10 packs vs the PO requirements and NetBox: RMA / RETEST / DATA findings
./lab.sh gpu bmc audit          # BIOS + iDRAC settings over Redfish; apply --dry-run, apply, reboot
./lab.sh ansible setup          # once: SSH key + inventory for the lab VMs
./lab.sh ansible check          # dry run with diff; then: ./lab.sh ansible apply   (every task timed)
./lab.sh ist                    # 15 tests: integration, HA, backup/restore -> ist/reports/ist-<time>.md
```
Ansible runs for real on cp1/w1/w2 (base OS, SSH hardening, auditd, monitoring checks) and checks the simulated GPU
fleet, whose inventory is rendered from NetBox, against the locked versions. The IST runs the GPU, fabric, storage and
scheduler tests on the simulators, and monitoring, logging, workload HA, GitOps and the datastore backup on the real
cluster. CI lints the playbooks and checks that a clean fleet passes the L10, BMC and IST standards.
Details: `ansible/README.md`, `ist/README.md`, `gpu/README.md`. Drills: EXERCISES.md level 11.

## Next layers (once the basics feel easy)
- **Argo CD for the platform**: the `web` app is GitOps already (`./lab.sh cicd`). Move everything in `values/` too,
  as an app-of-apps, and rebuild the lab from Git alone.
- **Tempo + OpenTelemetry Collector**: traces. The OpenTelemetry Demo is realistic, but it needs ~4 GB.
  Run it with chaos-mesh uninstalled, or give w1/w2 `W_MEM=4G`.
- **Velero + MinIO**: backup/restore of Kubernetes objects and volumes (the IST already backs up the k3s datastore).
- **Kyverno**: enforce in the cluster what `ci/policy.py` checks in CI (limits, probes, no `:latest`).
- **kubeadm rebuild**: redo the cluster with kubeadm + Cilium to practise cert rotation, etcd backup and upgrades.

## Simulated GPU fleet (8x H100 + InfiniBand)
Eight fake 8-GPU nodes join the k3s cluster through KWOK (a few MB of RAM, no real GPUs). A small exporter serves
DCGM and InfiniBand metrics, and a fake node shell prints realistic `nvidia-smi`, `dmesg`, `dcgmi`, `ibstat`, `perfquery`,
`ibdiagnet` and NCCL output. Inject GPU faults (Xid 79/94/95/64/31, ECC storms, thermal, power brake, NVLink, PCIe) and IB faults
(down, flapping, symbol errors, degraded width, congestion), or let `drill` pick a hidden one.

```bash
./lab.sh gpu up            # KWOK + h100-01..08 + exporter + alerts + dashboard + llm-train
./lab.sh gpu drill 1       # hidden fault + ticket; investigate, then: ./lab.sh gpu reveal
./lab.sh gpu ssh h100-03   # fake root shell on a GPU node (works even with the VMs stopped)
```
Details: `gpu/README.md`. Drills: EXERCISES.md level 5. Runbook: `runbooks/gpu-ib-faults.md`.

### GPU acceptance testing (ATP)
How a new or repaired node is proven before handover. The build standard is `gpu/locked-versions.json` (kernel, driver,
Fabric Manager, CUDA, DCGM, VBIOS, DOCA-OFED, HCA firmware, GDS, BIOS, iDRAC). Pass/fail targets are in `gpu/atp-thresholds.json`.
`gpu/atp.py` runs the real-style tools on each node and parses their output: versions, inventory, Fabric Manager,
`nvidia-smi topo -m`, PCIe width, ECC/row remap, InfiniBand, `dcgmi diag -r 3`, `nvbandwidth`, NCCL, HPL and GDS, plus a
64-GPU NCCL run. The report names the **root cause** per node, times every step and keeps the evidence.

```bash
./lab.sh gpu fault pcie-downtrain h100-02 3   # deployment faults: fw-drift, fm-mismatch, pcie-downtrain, gds-compat
./lab.sh gpu compliance    # locked-version check only (~1-2 min modelled)
./lab.sh gpu atp           # full ATP -> gpu/reports/atp-<time>.md + .json + .prom; exit 1 on any defect
./lab.sh gpu handover      # customer acceptance report (see below)
./lab.sh gpu vfio help     # GPU passthrough: put a node in VM mode (vfio-pci, libvirt guest), 6 drills
```
Drills: EXERCISES.md level 7.

### Customer handover: the acceptance report
The ATP tells engineers whether every node is healthy. The customer wants to know whether they got what they ordered.
`gpu/handover.py` compares the ATP with the contract SLA in `gpu/contracts/acme-ai.json` (an example order) and checks the
handover gates: build standard, NetBox data valid, cabling matches NetBox, every node in the customer's tenant, tenant
V-Net and IB partition applied, Slurm nodes idle with no drains. It writes `gpu/reports/acceptance-<tenant>-<time>.md`
and `.html` (print to PDF): contract-vs-measured table, per-node results with serials and rack positions, exceptions,
the customer's network/access details, support, and the sign-off block. If any gate fails, it's marked **DRAFT** and
exits 1.

```bash
./lab.sh gpu handover                                   # on a fresh lab: NOT READY (the tenant isn't onboarded yet)
./lab.sh netbox assign acme-ai 'h100-[01-08]' && ./lab.sh netbox render && ./lab.sh netbox plan && ./lab.sh netbox apply
./lab.sh gpu handover                                   # READY: send for signature
```

## Simulated Ceph storage (6 hosts, 24 NVMe OSDs)
Six fake storage hosts join the cluster through KWOK (no real Ceph: that needs 3-4 GB more RAM). An exporter serves
ceph-mgr metrics, and a fake admin shell prints realistic `ceph -s`, `ceph health detail`, `ceph osd df`, `rados`,
`smartctl`, `journalctl` and network output. CephFS `ckpt` is the GPU fleet's checkpoint store. Faults: OSD crash, dead NVMe,
nearfull/full OSD, host down, mon disk full, clock skew, maintenance flags left set, slow ops, inconsistent PG, MTU mismatch.

```bash
./lab.sh ceph up           # 6 storage nodes + exporter + alerts + dashboard
./lab.sh ceph drill 1      # hidden fault + ticket; investigate, then: ./lab.sh ceph reveal
./lab.sh ceph ssh          # fake admin shell on ceph-01 (works even with the VMs stopped)
```
Details: `ceph/README.md`. Drills: EXERCISES.md level 6. Runbook: `runbooks/ceph-faults.md`.

## Bare-metal provisioning: MAAS + Terraform
How the hardware under all of this would be built in a data centre: Terraform declares the machines and network,
MAAS powers servers on over Redfish (iDRAC), PXE-boots and commissions them, and deploys Ubuntu with cloud-init,
handing over to Ansible. Here MAAS 3.7 (region + rack) runs for real in the `maas` VM, and Terraform (`canonical/maas`
provider) configures it: settings, DNS domain, rack zones, resource pools, fabrics/VLANs/spaces/subnets with reserved and
PXE ranges, and XPath hardware tags. A Mac can't PXE-boot servers, so the 14-server Dell fleet (8x XE9680, 6x R760xd) is
modelled in Terraform and shown with `plan`, and the k3s VMs are imported as already-deployed machines.

```bash
brew install hashicorp/tap/terraform
./lab.sh maas up            # maas VM + MAAS + admin user + API key (kept in .maas/, gitignored)
./lab.sh maas tf init && ./lab.sh maas tf apply
./lab.sh maas enroll        # import cp1 w1 w2 as Deployed machines (then tf apply tags them k3s)
./lab.sh maas fleet-plan    # what Terraform would do to the Dell fleet
./lab.sh maas status        # API, image import, machines;  ./lab.sh maas ui for the web UI
```
Known limit: MAAS can't store the k3s nodes' hardware inventory (flannel/cni0 nested subnets). Details: `maas/README.md`.

## Source of truth: NetBox → MAAS, switches, tenant networks
`netbox/sot.json` holds the DC in NetBox's data model: racks, the 14 servers with serials and rack units, every interface
(MACs, IB GUIDs), every cable, VLANs, prefixes, IPs and tenants. `./lab.sh netbox render` generates the configs from it:
the MAAS fleet for Terraform (`terraform/maas/fleet.auto.tfvars.json`), leaf switch port configs, a Netris-style tenant
network intent (V-Net + InfiniBand PKey), Slurm's `topology.conf` and an Ansible inventory. `cabling` compares NetBox with
what the devices report (LLDP, ibnetdiscover, Redfish MACs). No NetBox server needed. Details: `netbox/README.md`.

```bash
./lab.sh netbox validate && ./lab.sh netbox render && ./lab.sh netbox plan
./lab.sh netbox cabling          # miscabling, wrong ports, changed MACs
./lab.sh netbox drill            # cabling / data drills
```

## Simulated Slurm (same GPU nodes)
The 8 H100 nodes as a Slurm cluster: `sinfo`, `squeue`, `sbatch`, `srun`, `scontrol`, `sacct`, plus `ssh <node>` into
slurmd, chrony and the gpusim tools. GPU faults reach Slurm the real way (`gres/gpu` count drains, NHC drains), and Slurm's
own faults are drills: slurmd down, MUNGE clock skew, stale gres.conf, unkillable jobs, partition down, stale maintenance
reservation. Uses no extra RAM. Details: `slurm/README.md`.

```bash
./lab.sh slurm shell             # [root@login-01 ~]# sinfo -R; sbatch slurm/jobs/nccl-2node.sbatch; squeue
./lab.sh slurm drill             # ticket from a customer's point of view
```

## OpenStack all-in-one (alternative to the k3s lab)
OpenStack 2026.2 via Kolla-Ansible in a 4th VM, `os-aio` (4 vCPU / 10 GB). Run it **instead of** k3s, not beside it.

```bash
./lab.sh stop                 # free the k3s VMs' RAM
./lab.sh openstack up         # create VM, network, install Kolla-Ansible
./lab.sh openstack deploy     # ~45 min: deploy + demo network, CirrOS image and test-vm
./lab.sh openstack status     # services, agents, servers, Horizon URL
```
Compute is emulated (`virt_type=qemu`; the M2 has no nested virtualization), so use tiny CirrOS guests.
Files: `openstack/aio.sh` (runs inside the VM), `openstack/globals.yml.tpl`.

---
© 2026 cloudpilott. All rights reserved. Personal portfolio project, not accepting contributions.
