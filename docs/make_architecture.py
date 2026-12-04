#!/usr/bin/env python3
"""Generate docs/architecture.svg (the lab architecture diagram). Every arrow is placed by hand.

    python3 docs/make_architecture.py
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new --disable-gpu --hide-scrollbars \
        --force-device-scale-factor=1.5 --window-size=1600,1860 --screenshot=docs/architecture.png "file://$PWD/docs/architecture.svg"
"""
import os
from xml.sax.saxutils import escape

W, H = 1600, 1860
FONT = "Helvetica Neue, Helvetica, Arial, sans-serif"
MONO = "Menlo, SF Mono, Consolas, monospace"

C = dict(
    ink="#1f2937", muted="#4b5563", faint="#6b7280",
    real="#2563eb", real_bg="#eff6ff", real_box="#dbeafe", layer_bg="#f8fafc",
    gpu="#7c3aed", gpu_bg="#f5f3ff", gpu_box="#ede9fe",
    ceph="#d97706", ceph_bg="#fffbeb", ceph_box="#fef3c7",
    stop="#9ca3af", stop_bg="#f3f4f6",
    fault="#dc2626", data="#ea580c", read="#6b7280",
    plan="#0d9488", plan_bg="#f0fdfa",
    tool="#475569", tool_bg="#f1f5f9",
    ci="#16a34a", ci_bg="#f0fdf4",
)

out = []


def rect(x, y, w, h, fill, stroke, dash=False, r=8, sw=1.5):
    d = ' stroke-dasharray="6 4"' if dash else ""
    out.append('<rect x="%g" y="%g" width="%g" height="%g" rx="%g" fill="%s" stroke="%s" stroke-width="%g"%s/>'
               % (x, y, w, h, r, fill, stroke, sw, d))


def text(x, y, s, size=13, weight="normal", color=None, anchor="start", mono=False, italic=False):
    out.append('<text x="%g" y="%g" font-family="%s" font-size="%g" font-weight="%s" fill="%s" text-anchor="%s"%s xml:space="preserve">%s</text>'
               % (x, y, MONO if mono else FONT, size, weight, color or C["ink"], anchor,
                  ' font-style="italic"' if italic else "", escape(s)))


def box(x, y, w, h, title, lines=(), fill=None, stroke=None, dash=False, size=12, tsize=13, mono_lines=False, lh=16):
    rect(x, y, w, h, fill or C["real_box"], stroke or C["real"], dash)
    text(x + 10, y + 19, title, tsize, "bold")
    for i, l in enumerate(lines):
        text(x + 10, y + 19 + lh * (i + 1) + 2, l, size, color=C["muted"], mono=mono_lines)


def path(points, color, dash=False, width=2, head=True, label=None, lx=None, ly=None, lanchor="start", lcolor=None):
    d = "M " + " L ".join("%g %g" % p for p in points)
    marker = ' marker-end="url(#h-%s)"' % color.strip("#") if head else ""
    da = ' stroke-dasharray="7 5"' if dash else ""
    out.append('<path d="%s" fill="none" stroke="%s" stroke-width="%g"%s%s/>' % (d, color, width, da, marker))
    if label:
        lines = label.split("\n")
        for i, l in enumerate(lines):
            # white halo so labels stay readable where they cross lines
            out.append('<text x="%g" y="%g" font-family="%s" font-size="11.5" fill="%s" text-anchor="%s" '
                       'stroke="#ffffff" stroke-width="4" paint-order="stroke">%s</text>'
                       % (lx, ly + 14 * i, FONT, lcolor or color, lanchor, escape(l)))


TITLES = []


def layer(y, h, title):
    rect(20, y, 1220, h, C["layer_bg"], "#94a3b8", r=10, sw=1.2)
    TITLES.append((36, y + 24, title))


# --------------------------------------------------------------------------------------------------------------
out.append('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d">' % (W, H, W, H))
out.append("<defs>")
for col in (C["real"], C["fault"], C["data"], C["read"], C["gpu"], C["plan"], C["tool"], C["ci"]):
    out.append('<marker id="h-%s" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
               '<path d="M0 0 L10 5 L0 10 z" fill="%s"/></marker>' % (col.strip("#"), col))
out.append("</defs>")
out.append('<rect width="100%" height="100%" fill="#ffffff"/>')
text(20, 38, "Home SRE Lab", 24, "bold")
text(205, 38, "k3s on a 16 GB Mac: simulated H100 + Ceph fleets, MAAS + Terraform, NetBox, Ansible, ATP + IST, handover, GitOps CI/CD", 14, color=C["muted"])

# ---- Layer 1: host ------------------------------------------------------------------------------------------
layer(55, 175, "LAYER 1 — Host: MacBook Pro M2, 16 GB RAM (k3s VMs 11 GB + maas VM 4 GB: stop maas when idle)")
box(40, 95, 200, 110, "Control & CLI", ["lab.sh (control script)", "kubectl · helm · k9s · k6", "ansible-playbook · git · gh", "atp.py · ist.py · handover.py"],
    size=11.5, lh=15)
box(300, 95, 220, 110, "Fault state (JSON files)", ["gpu · ceph · slurm · netbox", "/state.json: source of truth", "for metrics, shells and", "the Slurm / cabling views"],
    size=11.5, lh=15)
box(550, 95, 250, 110, "Fake node shells (on the Mac)",
    ["gpusim: nvidia-smi, dcgmi, ibstat,", "  hpl, nvbandwidth, gdsio, flint",
     "cephsim: ceph, rados, smartctl,", "  journalctl, chronyc, ip, ping"], size=11.5, lh=15)
box(820, 95, 170, 110, "Terraform", ["terraform/maas", "network · zones", "pools · tags", "fleet from NetBox"], size=11.5, lh=15)
box(1010, 95, 210, 110, "Browser", ["Grafana · Prometheus", "Alertmanager · MAAS UI", "Argo CD · Rollouts dashboard", "via nip.io / :5240"])

path([(240, 150), (298, 150)], C["fault"], dash=True, label="drill / fault\n/ clear", lx=269, ly=128, lanchor="middle")
path([(520, 150), (548, 150)], C["read"])

# ---- Layer 2: VMs ------------------------------------------------------------------------------------------
layer(250, 100, "LAYER 2 — Virtualization: Multipass VMs on Apple Hypervisor.framework")
# lab.sh -> Kubernetes API (drawn before cp1 so it disappears into it: the API server runs on cp1)
path([(200, 205), (200, 403)], C["real"])
path([(200, 366), (200, 366)], C["real"], head=False, label="kubectl → API: node status patches, cordon, pod restarts", lx=208, ly=368)
box(40, 278, 250, 60, "cp1 · 2 vCPU / 4 GB", ["k3s server · taint NoSchedule", "MAAS: Deployed, tag k3s"], size=11.5, lh=15)
box(310, 278, 190, 60, "w1 · 2 vCPU / 3.5 GB", ["k3s agent", "MAAS: Deployed, tag k3s"], size=11.5, lh=15)
box(520, 278, 190, 60, "w2 · 2 vCPU / 3.5 GB", ["k3s agent", "MAAS: Deployed, tag k3s"], size=11.5, lh=15)
box(730, 278, 260, 60, "maas · 2 vCPU / 4 GB + swap", ["MAAS 3.7 region + rack (snap)", "PostgreSQL (maas-test-db)"], size=11.5, lh=15)
box(1010, 278, 210, 60, "os-aio · 4 vCPU / 10 GB", ["OpenStack AIO · stopped,", "runs instead of k3s"],
    fill=C["stop_bg"], stroke=C["stop"], dash=True, size=11.5, lh=15)
# Terraform -> MAAS API, and the brownfield import of the k3s VMs
path([(905, 205), (905, 276)], C["plan"], label="MAAS API", lx=912, ly=262)
path([(730, 330), (712, 330)], C["read"], dash=True)

# ---- Layer 3: Kubernetes -----------------------------------------------------------------------------------
layer(375, 255, "LAYER 3 — Kubernetes (k3s) workloads on w1 / w2 (cp1 tainted: control plane only)")
# kube-system, chaos-mesh, demo column
box(40, 405, 200, 92, "kube-system", ["API server (on cp1)", "KWOK controller:", "fakes 14 kubelets"])
box(40, 505, 200, 50, "chaos-mesh", ["controller + daemons"])
box(40, 563, 200, 55, "demo", ["podinfo 2–6 replicas, HPA,", "SLOs · k6 load from the Mac"], size=11.5, lh=15)
# monitoring
rect(260, 405, 330, 213, C["real_box"], C["real"])
text(270, 424, "monitoring", 13, "bold")
box(275, 438, 150, 48, "Alertmanager", ["routes alerts"], fill="#ffffff")
box(440, 438, 135, 48, "Prometheus", ["rules: gpu, ceph"], fill="#ffffff")
box(440, 500, 135, 48, "Grafana", ["GPU · Ceph · SLO"], fill="#ffffff")
box(275, 500, 150, 48, "Loki · Alloy · Sloth", ["logs, SLO rules"], fill="#ffffff", tsize=12.5)
path([(440, 462), (427, 462)], C["real"])
path([(507, 486), (507, 498)], C["real"])
# gpu-sim
rect(610, 405, 280, 213, C["gpu_bg"], C["gpu"])
text(655, 424, "gpu-sim", 13, "bold")
box(625, 438, 250, 45, "ConfigMap gpusim-state", [], fill="#ffffff", stroke=C["gpu"])
box(625, 505, 250, 62, "gpusim-exporter :9400", ["DCGM + InfiniBand metrics", "for h100-01..08 (runs on a worker)"],
    fill="#ffffff", stroke=C["gpu"], size=11.5, lh=15)
path([(750, 483), (750, 503)], C["fault"], dash=True, label="mounted", lx=758, ly=497)
# ceph-sim
rect(910, 405, 310, 213, C["ceph_bg"], C["ceph"])
text(920, 424, "ceph-sim", 13, "bold")
box(925, 438, 280, 45, "ConfigMap cephsim-state", [], fill="#ffffff", stroke=C["ceph"])
box(925, 505, 280, 62, "cephsim-exporter :9283 (job=\"ceph\")", ["ceph-mgr metrics for 24 OSDs,", "3 mons, pools, PGs (runs on a worker)"],
    fill="#ffffff", stroke=C["ceph"], size=11.5, lh=15, tsize=12.5)
path([(1065, 483), (1065, 503)], C["fault"], dash=True, label="mounted", lx=1073, ly=497)

# state.json -> ConfigMaps (lab.sh syncs them): through the gap between w1 and w2
path([(510, 205), (510, 358), (700, 358), (700, 436)], C["fault"], dash=True)
path([(700, 358), (1000, 358), (1000, 436)], C["fault"], dash=True, head=True,
     label="lab.sh syncs state.json → ConfigMaps", lx=850, ly=353, lanchor="middle")
# exporters -> Prometheus (scrape)
path([(625, 536), (600, 536), (600, 462), (577, 462)], C["real"])
path([(1065, 567), (1065, 600), (600, 600), (600, 536)], C["real"], head=False,
     label="ServiceMonitor scrape every 30s", lx=835, ly=594, lanchor="middle")
# Grafana / Prometheus -> browser
path([(300, 405), (300, 240), (1180, 240), (1180, 207)], C["real"],
     label="dashboards, PromQL, alerts", lx=700, ly=235, lanchor="middle")

# ---- Layer 4: simulated fleets ----------------------------------------------------------------------------
layer(650, 370, "LAYER 4 — Simulated fleets: 14 KWOK fake nodes (real Node objects, no real hardware)")
# KWOK -> fake nodes
path([(40, 450), (30, 450), (30, 700), (38, 700)], C["read"], label="KWOK fakes the kubelets", lx=36, ly=644)

# GPU fleet
rect(40, 685, 570, 320, C["gpu_bg"], C["gpu"], dash=True)
text(52, 707, "GPU fleet · 8 nodes (simulated)", 14, "bold", color=C["gpu"])
for row, (rack, first) in enumerate((("rack-a", 1), ("rack-b", 5))):
    y = 722 + row * 44
    text(52, y + 23, rack, 12, "bold", color=C["muted"])
    for i in range(4):
        rect(110 + i * 72, y, 64, 34, "#ffffff", C["gpu"], r=5)
        text(142 + i * 72, y + 22, "h100-%02d" % (first + i), 11.5, anchor="middle", mono=True)
text(410, 735, "per node:", 12, "bold", color=C["muted"])
text(410, 752, "8x H100 80GB SXM5", 12, color=C["muted"])
text(410, 768, "8x ConnectX-7 NDR 400 Gb/s", 12, color=C["muted"])
text(410, 784, "rail-optimized: GPU n ↔ mlx5_n", 12, color=C["muted"])
text(410, 800, "zone rack-a / rack-b", 12, color=C["muted"])
text(410, 816, "ATP: ./lab.sh gpu atp", 12, "bold", color=C["gpu"])
box(52, 822, 330, 72, "ns ml · StatefulSet llm-train", ["8 pods, one per node", "each requests 8 nvidia.com/gpu + 8 rdma/ib"],
    fill="#ffffff", stroke=C["gpu"])
rect(52, 940, 546, 40, C["gpu_box"], C["gpu"], r=6)
text(325, 965, "InfiniBand NDR 400G fabric · 8 rails · GPU-to-GPU (NCCL) traffic only", 12.5, "bold", anchor="middle")
for x in (142, 214, 286, 358):
    pass
path([(217, 894), (217, 938)], C["gpu"], head=False, width=3)
text(225, 922, "all-reduce", 11.5, color=C["gpu"])

# Ceph cluster
rect(650, 685, 570, 320, C["ceph_bg"], C["ceph"], dash=True)
text(662, 707, "Ceph Squid 19.2 · 6 nodes (simulated)", 14, "bold", color=C["ceph"])
for row, (rack, first) in enumerate((("rack-c", 1), ("rack-d", 4))):
    y = 722 + row * 44
    text(662, y + 23, rack, 12, "bold", color=C["muted"])
    for i in range(3):
        rect(720 + i * 76, y, 68, 34, "#ffffff", C["ceph"], r=5)
        text(754 + i * 76, y + 22, "ceph-%02d" % (first + i), 11.5, anchor="middle", mono=True)
text(960, 735, "per node: 4x 7.68 TB NVMe OSDs", 12, "bold", color=C["muted"])
text(960, 752, "24 OSDs · ~168 TiB raw · 833 PGs", 12, color=C["muted"])
text(960, 768, "replica 3 · failure domain host", 12, color=C["muted"])
text(960, 784, "MON ceph-01/02/03 · MGR 01 (+02)", 12, color=C["muted"])
text(960, 800, "MDS ceph-04 (+ standby 05)", 12, color=C["muted"])
box(780, 822, 425, 72, "Pools & CephFS", ["rbd · cephfs.ckpt.data · cephfs.ckpt.meta", "CephFS \"ckpt\" = llm-train's checkpoint store"],
    fill="#ffffff", stroke=C["ceph"])
rect(662, 940, 546, 40, C["ceph_box"], C["ceph"], r=6)
text(935, 958, "public net 10.10.0.0/24 · cluster (back) net 10.20.0.0/24", 12.5, "bold", anchor="middle")
text(935, 974, "MTU 9000 on both", 11.5, color=C["muted"], anchor="middle")

# checkpoints: llm-train -> CephFS over the public network (not over InfiniBand)
path([(382, 858), (778, 858)], C["data"], width=2.5,
     label="checkpoints (CephFS over public net)", lx=580, ly=850, lanchor="middle")

# ---- Layer 5: bare-metal target modelled in Terraform ----------------------------------------------------------
layer(1040, 190, "LAYER 5 — Bare-metal target, modelled in Terraform (plan-only): Dell fleet + DC network plan")
text(1225, 1064, "./lab.sh maas fleet-plan", 12.5, "bold", color=C["plan"], anchor="end", mono=True)
box(40, 1078, 370, 138, "8x Dell PowerEdge XE9680 (h100-01..08)",
    ["8x H100 SXM5 each · pool gpu-compute", "zones dc1-rack-a / dc1-rack-b",
     "power: Redfish via iDRAC 172.16.10.11-18", "deploy: Ubuntu noble + cloud-init → Ansible",
     "tags: role-gpu · gpu-h100 (iommu=pt)"], fill=C["plan_bg"], stroke=C["plan"], dash=True, size=11.5, lh=16)
box(430, 1078, 330, 138, "6x Dell PowerEdge R760xd (ceph-01..06)",
    ["NVMe · pool ceph-storage", "2 per rack: dc1-rack-a / b / c", "power: Redfish via iDRAC .41-.46",
     "commissioning: update_firmware,", "  configure_hba"], fill=C["plan_bg"], stroke=C["plan"], dash=True, size=11.5, lh=16)
box(780, 1078, 440, 138, "MAAS network plan (terraform/maas/network.tf)",
    ["oob       untagged  172.16.10.0/24  MTU 1500",
     "pxe       untagged  172.16.20.0/22  MTU 1500",
     "k8s       VLAN 30   172.16.30.0/24  MTU 1500",
     "ceph-pub  VLAN 40   172.16.40.0/24  MTU 9000",
     "ceph-clu  VLAN 41   172.16.41.0/24  MTU 9000",
     "gpu-stor  VLAN 50   172.16.50.0/24  MTU 9000"], fill=C["plan_bg"], stroke=C["plan"], dash=True, size=11, lh=16,
    mono_lines=True, tsize=12.5)
# maas VM -> the modelled fleet, down the corridor between the layers and the side panel
path([(960, 338), (960, 345), (1249, 345), (1249, 1147), (1222, 1147)], C["plan"], dash=True)

# ---- Layer 6: delivery tooling (runs on the Mac, no VM) -------------------------------------------------
layer(1250, 345, "LAYER 6 — Delivery: source of truth, build standard, acceptance, handover (on the Mac)")
box(40, 1288, 262, 126, "NetBox source of truth",
    ["netbox/sot.json: racks, 14 servers,", "interfaces, MACs, IB GUIDs,", "106 cables, IPs, tenants",
     "validate · cabling check", "(LLDP, ibnetdiscover, Redfish)"], fill=C["tool_bg"], stroke=C["tool"], size=11.5, lh=16)
box(326, 1288, 310, 126, "Rendered from it (./lab.sh netbox render)",
    ["MAAS fleet → fleet.auto.tfvars.json", "leaf ports → switches/*.nvue",
     "tenant V-Net + IB PKey → netris.json", "Slurm topology.conf · Ansible inventory", "plan / apply: switch + UFM changes"],
    fill=C["tool_bg"], stroke=C["tool"], size=11.5, lh=16, tsize=12.5)
box(668, 1288, 250, 126, "Slurm view (slurmsim)",
    ["same h100-01..08 as Layer 4", "slurmctld · slurmd · NHC",
     "GPU faults → gres / NHC drains", "6 Slurm faults · sbatch jobs", "slurm.conf, gres.conf rendered"],
    fill=C["gpu_bg"], stroke=C["gpu"], dash=True, size=11.5, lh=16)
box(950, 1288, 270, 126, "Customer handover (handover.py)",
    ["ATP results vs contract SLA", "gates: build standard, NetBox,", "cabling, tenant network applied,",
     "Slurm nodes idle, no drains", "→ acceptance report + sign-off"], fill=C["tool_bg"], stroke=C["tool"], size=11.5, lh=16)
path([(302, 1351), (324, 1351)], C["tool"])
path([(918, 1351), (948, 1351)], C["tool"])
# rendered MAAS fleet -> Terraform (Layer 5 models what Terraform would enroll)
path([(600, 1288), (600, 1218)], C["plan"], dash=True, label="fleet → Terraform", lx=608, ly=1244)
# handover reads the NetBox side too: drawn under the boxes' row
path([(171, 1414), (171, 1432), (1085, 1432), (1085, 1416)], C["tool"], dash=True,
     label="tenant + cabling gates", lx=640, ly=1436, lanchor="middle")

# second row: build standard and acceptance, in delivery order
R2 = 1452
box(40, R2, 262, 126, "Manufacturer L10 evidence",
    ["./lab.sh gpu l10 check", "vendor burn-in pack per node:", "HPL · DCGM · NCCL · inventory",
     "findings → RMA / RETEST / DATA", "before a node is accepted"], fill=C["tool_bg"], stroke=C["tool"], size=11.5, lh=16)
box(326, R2, 310, 126, "BMC standard (bmc.py: Redfish + IPMI)",
    ["BIOS: performance, C-states off,", "  SR-IOV, MMIO above 4 GB, PXE", "iDRAC: NTP, IPMI over LAN, password",
     "audit → apply --dry-run → apply", "BIOS jobs · reboot · 13 drills"],
    fill=C["gpu_bg"], stroke=C["gpu"], dash=True, size=11.5, lh=16, tsize=12.5)
box(668, R2, 250, 126, "Ansible (VMs real, GPU fleet sim)",
    ["site.yml: base · security ·", "  monitoring · gpu-standard", "bmc-rollout.yml: serial 1→3→rest,",
     "  max_fail 0 · drain throttle 1", "Vault: BMC password encrypted"], fill=C["tool_bg"], stroke=C["tool"], size=11.5, lh=16, tsize=12.5)
box(950, R2, 270, 126, "Integrated system test (IST)",
    ["./lab.sh ist · 15 tests", "NetBox · L10 · BMC · NCCL via Slurm", "GDS · alerts routed · logs in Loki",
     "HA: PDB · selfHeal · OSD host · GPU", "backup + restore of the k3s datastore"], fill=C["tool_bg"], stroke=C["tool"], size=11.5, lh=16)
path([(302, R2 + 63), (324, R2 + 63)], C["tool"])
path([(636, R2 + 63), (666, R2 + 63)], C["tool"])
path([(918, R2 + 63), (948, R2 + 63)], C["tool"])
path([(1190, R2), (1190, 1416)], C["tool"], label="IST passed", lx=1186, ly=1444, lanchor="end")

# ---- Layer 7: CI/CD ---------------------------------------------------------------------------------------
layer(1615, 225, "LAYER 7 — CI/CD: GitHub Actions checks, Argo CD (GitOps) deploys, Argo Rollouts canaries")
R7 = 1655
box(40, R7, 250, 130, "Git repo (GitHub)",
    ["gitops/apps/web/base", "gitops/envs/staging ← release", "gitops/envs/prod ← promote PR",
     "+ ansible/ · terraform/ · gpu/", "every change is a reviewed PR"], fill=C["ci_bg"], stroke=C["ci"], size=11.5, lh=16)
box(320, R7, 300, 130, "GitHub Actions (never touches k3s)",
    ["ci.yml: lint · render both envs ·", "  kubeconform · policy ·", "  promotion gate (prod ≤ staging)",
     "image.yml: build · Trivy · SBOM", "  → GHCR · cosign sign + attest"], fill=C["ci_bg"], stroke=C["ci"], size=11.5, lh=16)
box(650, R7, 270, 130, "Argo CD (in k3s, ns argocd)",
    ["apps web-staging + web", "polls Git every 30 s (pull)", "automated · prune · selfHeal",
     "Sealed Secrets: decrypted", "  in-cluster (kube-system)"], size=11.5, lh=16)
box(950, R7, 270, 130, "Argo Rollouts canary",
    ["apps-staging (2 pods) → apps (5)", "20% → 60% → 100%", "analysis: canary 5xx ≤ 5%",
     "  from Prometheus (Layer 3)", "fails twice → abort, stable serves"], size=11.5, lh=16)
path([(290, R7 + 45), (318, R7 + 45)], C["ci"])
path([(920, R7 + 65), (948, R7 + 65)], C["real"])
path([(785, R7 + 130), (785, R7 + 150), (165, R7 + 150), (165, R7 + 132)], C["ci"],
     label="Argo CD pulls Git: nothing outside pushes into the cluster", lx=475, ly=R7 + 168, lanchor="middle")

# ---- side panel --------------------------------------------------------------------------------------------
rect(1260, 55, 320, H - 75, "#ffffff", "#cbd5e1", r=10, sw=1.2)
text(1278, 82, "Legend", 15, "bold")
items = [("box", C["real_box"], C["real"], False, "Real infrastructure & workloads"),
         ("box", C["gpu_bg"], C["gpu"], True, "Simulated GPU fleet"),
         ("box", C["ceph_bg"], C["ceph"], True, "Simulated Ceph cluster"),
         ("box", C["stop_bg"], C["stop"], True, "Stopped / alternative VM"),
         ("box", C["plan_bg"], C["plan"], True, "Modelled in Terraform (plan only)"),
         ("box", C["tool_bg"], C["tool"], False, "Delivery tools + generated configs"),
         ("box", C["ci_bg"], C["ci"], False, "GitHub: repo, CI, image registry"),
         ("arrow", C["fault"], None, True, "Fault injection path"),
         ("arrow", C["real"], None, False, "Telemetry & control"),
         ("arrow", C["data"], None, False, "Data (checkpoints)"),
         ("arrow", C["read"], None, False, "Reads / fakes / enrolls"),
         ("arrow", C["plan"], None, False, "Provisioning (MAAS API)"),
         ("arrow", C["tool"], None, False, "Render / handover gates"),
         ("arrow", C["ci"], None, False, "Git / GitOps flow")]
for i, (kind, a, b, dash, label) in enumerate(items):
    y = 100 + i * 26
    if kind == "box":
        rect(1280, y, 30, 18, a, b, dash, r=3)
    else:
        path([(1280, y + 9), (1310, y + 9)], a, dash=dash)
    text(1322, y + 14, label, 12.5)

text(1278, 484, "Fault drills", 15, "bold")
blocks = [("GPU (19 with IB)", ["Xid 79 / 94 / 95 / 64 / 31", "ECC storm · thermal · power brake", "NVLink → Xid 74 · PCIe replays",
                                "FW drift · FM mismatch · PCIe x8", "GDS compat mode"]),
          ("InfiniBand", ["port down · flapping · symbol errors", "degraded width · congestion"]),
          ("Ceph (11)", ["OSD crash · dead NVMe · nearfull", "full OSD · host down · slow ops", "mon disk full · clock skew",
                         "flags left set · inconsistent PG", "MTU mismatch"]),
          ("Slurm (6) · NetBox (4)", ["slurmd · MUNGE skew · gres.conf", "stuck CG · partition · reservation",
                                       "miscable · wrong port · dup IP · MAC"])]
y = 510
for title, lines in blocks:
    text(1278, y, title, 13, "bold", color=C["muted"])
    for l in lines:
        y += 17
        text(1278, y, l, 12)
    y += 28

text(1278, y + 4, "Workflow", 15, "bold")
y += 18
rect(1278, y, 284, 104, "#f8fafc", "#cbd5e1", r=6)
for i, l in enumerate(["./lab.sh gpu drill 2", "./lab.sh ceph drill 2", "investigate: Grafana,", "  alerts, kubectl, fake shells", "→ reveal → clear"]):
    text(1290, y + 20 + i * 18, l, 12, mono=True)
y += 140
text(1278, y, "Acceptance (ATP)", 15, "bold")
y += 18
rect(1278, y, 284, 104, "#f8fafc", "#cbd5e1", r=6)
for i, l in enumerate(["./lab.sh gpu compliance", "./lab.sh gpu atp", "12 checks/node + NCCL 64 GPU", "root cause · timings ·", "  evidence → gpu/reports/"]):
    text(1290, y + 20 + i * 18, l, 12, mono=True)
y += 140
text(1278, y, "Provisioning", 15, "bold")
y += 18
rect(1278, y, 284, 86, "#f8fafc", "#cbd5e1", r=6)
for i, l in enumerate(["./lab.sh maas up", "./lab.sh maas tf apply", "./lab.sh maas enroll", "./lab.sh maas fleet-plan"]):
    text(1290, y + 20 + i * 18, l, 12, mono=True)
y += 112
text(1278, y, "Delivery", 15, "bold")
y += 18
rect(1278, y, 284, 86, "#f8fafc", "#cbd5e1", r=6)
for i, l in enumerate(["./lab.sh netbox render", "./lab.sh netbox plan|apply", "./lab.sh slurm shell", "./lab.sh gpu handover"]):
    text(1290, y + 20 + i * 18, l, 12, mono=True)
y += 112
text(1278, y, "Build standard & CI/CD", 15, "bold")
y += 18
rect(1278, y, 284, 104, "#f8fafc", "#cbd5e1", r=6)
for i, l in enumerate(["./lab.sh gpu l10 check", "./lab.sh ansible rollout", "./lab.sh ist",
                       "./lab.sh cicd release 6.17.0", "./lab.sh cicd promote-prod"]):
    text(1290, y + 20 + i * 18, l, 12, mono=True)
y += 130
text(1278, y, "github.com/cloudpilott/sre-lab", 12, color=C["faint"])

for x, y, s in TITLES:
    rect(x - 6, y - 16, len(s) * 7.9 + 10, 20, C["layer_bg"], C["layer_bg"], r=4, sw=0)
    out.append('<text x="%g" y="%g" font-family="%s" font-size="15" font-weight="bold" fill="%s" '
               'stroke="%s" stroke-width="6" paint-order="stroke">%s</text>' % (x, y, FONT, C["ink"], C["layer_bg"], escape(s)))
out.append("</svg>")
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "architecture.svg"), "w") as f:
    f.write("\n".join(out) + "\n")
print("wrote docs/architecture.svg")
