# Simulated H100 fleet

8 fake nodes (`h100-01`…`h100-08`), each with 8 H100 80GB SXM5 GPUs and 8 ConnectX-7 NDR (400 Gb/s) HCAs, rail-optimized
(GPU *n* ↔ `mlx5_n`). Nothing is emulated at the hardware level. Three cheap layers make it look real:

| Layer | What | Cost |
|---|---|---|
| **KWOK** fake kubelets | Real Node objects with `nvidia.com/gpu: 8`, `rdma/ib: 8`, GPU labels and taints. Pods schedule, go Pending, get evicted, drain. | ~50 MB |
| **gpusim exporter** | DCGM-exporter metric names (`DCGM_FI_DEV_*`) and node_exporter IB names (`node_infiniband_*`) for all 64 GPUs / 64 ports | ~30 MB |
| **gpusim shell** | `nvidia-smi` (`-q`, `-L`, `topo -m`, `nvlink -e`), `dmesg`, `lspci -vv`, `dcgmi diag`, `ibstat`, `ibdev2netdev`, `perfquery`, `ibdiagnet`, `all_reduce_perf`, plus build/acceptance tools: `nvbandwidth`, `hpl.sh`, `gdsio`, `gdscheck`, `flint`, `racadm getversion`, `ofed_info`, `nv-fabricmanager`, `systemctl status nvidia-fabricmanager`, `lsmod` | runs on the Mac |
| **ATP runner** | `gpu/atp.py`: runs those tools on every node, parses the output against `gpu/locked-versions.json` and `gpu/atp-thresholds.json`, times each step, writes a report | runs on the Mac |

Everything reads one fault state (`gpu/state.json`), so metrics, kubectl, and the node tools all agree.

```bash
./lab.sh start && ./lab.sh gpu up      # once: KWOK, nodes, exporter, alerts, dashboard, llm-train StatefulSet
./lab.sh gpu drill 1                   # random hidden fault + ticket (levels 1-3)
./lab.sh gpu ssh h100-03               # poke around a node
./lab.sh gpu reveal && ./lab.sh gpu clear
```

## Faults
`./lab.sh gpu faults` lists them. `./lab.sh gpu fault <type> <node> [gpu|hca]` injects one where you choose.

| Type | Looks like | Lesson |
|---|---|---|
| `xid79` | GPU gone from DCGM/nvidia-smi, `rev ff`, allocatable 7, pod Pending | Device-plugin capacity ties hardware to scheduling |
| `xid94` / `xid95` | Uncorrectable ECC, row remap **pending** | Contained vs uncontained. A reset applies the remap |
| `row-remap-fail` | Xid 64, `Remapping Failure Occurred: Yes`, diag fails | When a reset won't help: RMA |
| `sbe-storm` | Correctable ECC climbing, Xid 92 later | Trend alerts and planned drains |
| `thermal` | 90C, HW thermal slowdown, half SM clock | Stragglers slow synchronous jobs |
| `power-brake` | All 8 GPUs on a node at ~250W / 700 MHz | External cause (PSU/BMC), not the GPUs |
| `nvlink` | CRC errors on link 7 → Xid 74 after 20 min | Catch it before it crashes |
| `pcie-replay` | Replays + AER RxErr in dmesg | Marginal PCIe link |
| `xid31` | MMU fault, but ECC clean and diag passes | Application bug: don't RMA |
| `ib-down` | Port Down/Polling, NCCL `status=12`, `rdma/ib` 7 | Physical link |
| `ib-flap` | LinkDowned every 3 min | Intermittent failures |
| `ib-symbol` | Symbol/rcv errors, link Active | Dirty/failing optic |
| `ib-degraded` | Active at 200 Gb/s (2X) | Slowest link sets ring speed |
| `ib-congestion` | PortXmitWait soaring, zero errors | Congestion is not a hardware fault |
| `fw-drift` | One HCA on older firmware after a card swap; no symptoms | Only a compliance check catches it |
| `fm-mismatch` | Driver ≠ Fabric Manager, FM failed, CUDA error 802 | Driver and FM must be pinned together |
| `pcie-downtrain` | GPU link at x8, half H2D bandwidth, no errors | ATP must check link width explicitly |
| `gds-compat` | New kernel, `nvidia_fs` not loaded, GDS ~1/3 speed | Silent fallbacks; pin the kernel |

## Acceptance testing (ATP)
How a new or repaired node is proven before handover. `./lab.sh gpu atp` runs, on each node:

| Step | Tool | Pass when | Real run time |
|---|---|---|---|
| versions | `uname`, `/proc/driver/nvidia/version`, `nv-fabricmanager`, `ofed_info`, `flint`, `gdscheck`, `racadm` | everything equals `locked-versions.json` | ~1 min |
| inventory | `nvidia-smi -L`, `lspci` | 8 GPUs, none `rev ff` | seconds |
| fabric | `systemctl`, `nvidia-smi -q -d FABRIC` | FM active, fabric Completed / Success | seconds |
| topology | `nvidia-smi topo -m` | NV18 between every GPU pair, GPU *n* ↔ NIC *n* = PIX | seconds |
| pcie | `nvidia-smi -q -d PCI` | Gen5 x16, replays under limit | seconds |
| ecc | `nvidia-smi -q -d ECC,ROW_REMAPPER` | no DBE, no pending or failed remap | seconds |
| ib | `ibstat`, `perfquery` | 8 ports Active at 400 Gb/s, 0 symbol errors | ~1 min |
| dcgm | `dcgmi diag -r 3` | Pass - All | ~15 min |
| nvbandwidth | `nvbandwidth` | H2D ≥ 50 GB/s per GPU, GPU↔GPU ≥ 350 GB/s | ~3 min |
| nccl | `all_reduce_perf -g 8` | ≥ 450 GB/s busbw over NVLink | ~5 min |
| hpl | `hpl.sh` | ≥ 390 TFLOPS and residual PASSED | ~9 min |
| gds | `gdsio` per GPU | ≥ 5.0 GiB/s read per GPU | ~7 min |
| cluster | `all_reduce_perf` over 64 GPUs | ≥ 180 GB/s busbw over IB | ~10 min |

The report (`gpu/reports/atp-<time>.md`, plus `.json` and a Prometheus `.prom` textfile) has a check matrix, a defect
list with the **root cause** per node (the first failing check; later failures are marked as consequences), the timing
of every step with its share of the critical path, and the evidence (command + key output lines) for every check.
The simulator answers instantly, so step durations are modelled on real run times. Tested nodes are treated as drained.

```bash
./lab.sh gpu fault fm-mismatch h100-04 && ./lab.sh gpu fault pcie-downtrain h100-02 3
./lab.sh gpu compliance                # 1-2 min: versions only
./lab.sh gpu atp                       # full ATP, exit code 1 on any defect
./lab.sh gpu atp h100-02 h100-04       # just the reworked nodes
```

## Customer acceptance report (`handover.py`)
`./lab.sh gpu handover [gpu/contracts/<customer>.json]` runs the ATP (or reuses one with `--atp <json>`) and compares it
with the contract SLA. The contract figures sit below the internal ATP thresholds, because internal targets carry margin.
It also checks the handover gates in NetBox (`netbox/sot.py`: data valid, cabling, tenant assigned and applied) and
in Slurm (`slurm/slurmsim.py`: nodes idle, no drains). Output: `gpu/reports/acceptance-<tenant>-<time>.md` + `.html`. Any failed
gate makes it a DRAFT and exits 1. The internal ATP report is the evidence. The acceptance report is what the customer signs.

## Manufacturer L10 evidence (`l10.py`)
Before servers ship, the manufacturer tests each one at rack level ("L10") and sends an evidence pack. `./lab.sh gpu l10 check`
reviews the 8 packs (`gpu/l10/<node>.json`) **before the trucks arrive**, against two things:

- the purchase order's requirements, `gpu/l10-requirements.json`: required tests, 24 h burn-in, DCGM level 3, NCCL ≥ 450 GB/s,
  inventory counts (32 DIMMs, 8 GPUs, 8 HCAs, 6 PSUs), evidence age, minimum firmware
- NetBox: serial for that rack position, BMC MAC, PXE MAC, every InfiniBand GUID

Each finding gets a category: **RMA** (faulty or missing part), **RETEST** (the evidence doesn't prove the requirement),
**DATA** (doesn't match NetBox), **UPDATE** (firmware below the design minimum) or **INFO** (recorded only: factory firmware
is always older than the locked version and is updated on site). The report (`gpu/reports/l10-<time>.md`) is the list you
send the vendor. The hard drills hide problems behind a vendor PASS: a re-run that passed after an uncorrectable memory error,
a GPU at x8 that the vendor's test calls fine, a pass mark lower than the PO's.

```bash
./lab.sh gpu l10 check               # review all packs; exit 1 if anything but INFO
./lab.sh gpu l10 show h100-03        # one pack summarised; --json for the raw pack
./lab.sh gpu l10 drill 3             # 3 hidden problems + the ticket; reveal / clear
```

## BMC standard settings (`bmc.py`)
Simulated iDRACs for the 8 nodes, read and changed over Redfish (and IPMI). The standard is `gpu/bmc-standard.json`
(BIOS: performance profile, C-states off, SR-IOV and MMIO above 4 GB on, AC power recovery, PXE; iDRAC: NTP, IPMI over LAN
off, syslog, Redfish event subscription, vault-managed password) plus BIOS and iDRAC firmware from `locked-versions.json`.

```bash
./lab.sh gpu bmc factory             # what a new delivery looks like: factory settings everywhere
./lab.sh gpu bmc audit               # 9 Redfish GETs per node -> gpu/reports/bmc-audit-<time>.md
./lab.sh gpu bmc apply --dry-run     # the PATCH/POST requests a reviewer approves
./lab.sh gpu bmc apply               # BIOS changes are staged + a config job; iDRAC settings apply at once
./lab.sh gpu bmc reboot h100-01      # the job runs in POST (drain first!), then audit again
./lab.sh gpu bmc get h100-01 /redfish/v1/Systems/System.Embedded.1/Bios          # any Redfish GET
./lab.sh gpu bmc ipmi h100-01 chassis status    # in-band; add -I lanplus to see IPMI over LAN refused
./lab.sh gpu bmc drill               # boot order, IPMI on, C-states, SR-IOV, NTP, no event subscription, AC recovery, ...
```
Read both `Bios` (current) and `Bios/Settings` (staged): a change that was staged and never rebooted is a drill of its own.
A config job can also **fail** in POST (`add job-fails <node>`): the settings stay old and a re-apply just queues behind
the failed job. `clear-jobs <node>` empties the queue (DellJobService `JID_CLEARALL`). `set-password <node>` reads the new
root password from stdin; `ansible/bmc-rollout.yml` drives all of these across the fleet in batches, with the password
from Ansible Vault.

## GPU passthrough to VMs (`vfiosim.py`)
`./lab.sh gpu vfio` puts a node into **VM mode**: the host binds its 8 GPUs and 4 NVSwitches to `vfio-pci` instead of the
NVIDIA driver, and libvirt passes them to `tenant-vm-01`, whose own driver and Fabric Manager drive them. In VM mode the
host `nvidia-smi` fails (that's correct), the ATP refuses the node, and Kubernetes sees `nvidia.com/gpu: 0` plus
`nvidia.com/GH100_H100_SXM5_80GB: 8` (the GPU Operator's sandbox plugin for KubeVirt), driven by the node label
`nvidia.com/gpu.workload.config`.

```bash
./lab.sh gpu vfio mode h100-08 vm        # relabel, move the training pod off, sync allocatable
./lab.sh gpu vfio status                 # mode, driver binding, VM, what Kubernetes sees, per node
./lab.sh gpu vfio host h100-08 'lspci -nnk -s 18:00.0'      # Kernel driver in use: vfio-pci
./lab.sh gpu vfio vm h100-08 'nvidia-smi'                   # the same GPUs, inside the guest
./lab.sh gpu vfio drill                  # iommu-off, group-shared, driver-grab, partial-fabric, bar-mmio, stale-plugin
./lab.sh gpu vfio mode h100-08 container
```
Runbook: `runbooks/gpu-passthrough.md`. Drills: EXERCISES.md level 9.

## Offline study
`gpu/faults/<NN-type>/` holds every tool's output for each fault on `h100-03` GPU/HCA 5, 25 min after onset, plus
a `README.md` with the ticket and a hidden answer. Diff any of them against `00-healthy/`. Regenerate with `./lab.sh gpu fixtures`.

## How it behaves
- Fault changes reach Prometheus in about 1-2 min (ConfigMap volume sync + 30s scrape).
- When a fault crashes the job, `lab.sh` deletes that node's `llm-train` pod (the "torchrun restart"). It reschedules,
  or stays Pending when the node lost a GPU or HCA.
- A node with no running `llm-train` pod (drained) counts as idle, so `dcgmi diag` only runs after you
  `kubectl drain <node> --ignore-daemonsets`, as on real hardware.
- KWOK nodes can't run containers. The exporter runs on w1/w2 and serves all 8 fake nodes (label `Hostname`).

### The fake kubelet (KWOK) and what talks to it
One `kwok-controller` pod plays the kubelet for all 14 fake nodes (GPU and Ceph). Kubernetes components connect to it
like to a kubelet, so `lab.sh` (`kwok_kubelet`) wires it like one:

| Problem out of the box | What the lab does |
|---|---|
| Its TLS certificate is a placeholder (`O=Acme Co`, valid for `127.0.0.1` only), so metrics-server rejects it | A serving certificate from the **cluster CA** via the CSR API (`signerName: kubernetes.io/kubelet-serving`), valid for every pod IP the workers can assign. A KWOK restart doesn't invalidate it |
| Fake nodes keep the pod IP KWOK had when they were created: after a KWOK restart they point at an address that no longer exists (`no route to host`) | `kwok_kubelet_sync` sets every fake node's `InternalIP` to KWOK's current pod IP. It runs on `./lab.sh start` and on every `gpu`/`ceph` command |
| metrics-server asks for `/metrics/resource`, which KWOK serves per node under another path (`404`) | KWOK's `metrics-usage.yaml` plus a `metrics.k8s.io/resource-metrics-path` annotation per node. `llm-train` pods declare their usage (`kwok.x-k8s.io/usage-cpu`), so `kubectl top nodes` shows the H100 nodes busy |
| KWOK on cp1 meant a busy control plane stalled every fake node's lease at once (pods stuck NotReady) | KWOK runs on the workers |

Known limit: `kubectl logs` / `exec` on pods of fake nodes fail with `proxy error ... 502`. The k3s API server reaches
kubelets through a tunnel to the agent on the named node, and fake nodes have no agent. Use `./lab.sh gpu ssh`.
Ceph nodes run no pods, so `kubectl top nodes` shows `<unknown>` for them: there is no usage to report.
- The output formats follow the real tools closely, but they aren't byte-exact. The kernel `mlx5` lines in particular are approximate.
