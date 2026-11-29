#!/usr/bin/env python3
"""sot.py - a NetBox-style source of truth for the lab's data centre, and the configs generated from it.

netbox/sot.json holds what NetBox would hold: site, racks, devices (with serials, rack units, status and
tenant), interfaces (MACs, InfiniBand GUIDs), cables, VLANs, prefixes and IP addresses. Nothing downstream
is written by hand: every config is rendered from it.

  validate                 data checks: duplicate IPs/MACs, IPs outside their prefix, ports cabled twice,
                           rail-optimized IB cabling (mlx5_N -> ib-rail-N), uncabled interfaces
  render                   generate every downstream config into netbox/out/ (and the MAAS fleet for Terraform):
                             terraform/maas/fleet.auto.tfvars.json   MAAS machines (iDRAC IP, PXE MAC, rack, pool)
                             netbox/out/netris.json                 Netris-style intent: per-tenant V-Nets + IB partitions
                             netbox/out/switches/<leaf>.nvue        leaf switch port config (Cumulus NVUE syntax)
                             netbox/out/topology.conf               Slurm topology, from the IB cabling
                             netbox/out/inventory.ini               Ansible inventory by role, rack and tenant
  plan | apply             diff the rendered network intent against what was last applied (like terraform plan)
  cabling                  compare NetBox cabling with what the devices see (LLDP on Ethernet, ibnetdiscover on IB)
  assign <tenant> <nodes>  give nodes to a customer tenant (h100-01,h100-02 or h100-0[1-4]); unassign <nodes>
  show <device>            one device: rack, serial, interfaces, cables, IPs
  faults | drill [level] | reveal | clear      cabling / data drills (state in netbox/state.json)
  seed                     regenerate netbox/sot.json from scratch (the as-designed DC)

Standard library only; Python 3.9.
"""
import ipaddress
import json
import os
import random
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SOT = os.environ.get("NETBOX_SOT", os.path.join(HERE, "sot.json"))
STATE = os.environ.get("NETBOX_STATE", os.path.join(HERE, "state.json"))
OUT = os.path.join(HERE, "out")
TFVARS = os.path.join(ROOT, "terraform", "maas", "fleet.auto.tfvars.json")
sys.path.insert(0, os.path.join(ROOT, "gpu"))
import gpusim as gs  # noqa: E402

# Same network plan as terraform/maas/variables.tf
PREFIXES = [
    dict(prefix="172.16.10.0/24", vlan=None, role="oob", description="iDRAC / BMC out-of-band"),
    dict(prefix="172.16.20.0/22", vlan=None, role="provisioning", description="PXE boot + OS install (MAAS)"),
    dict(prefix="172.16.30.0/24", vlan=30, role="k8s", description="Kubernetes / Slurm node traffic"),
    dict(prefix="172.16.40.0/24", vlan=40, role="ceph-public", description="Ceph public network"),
    dict(prefix="172.16.41.0/24", vlan=41, role="ceph-cluster", description="Ceph cluster network"),
    dict(prefix="172.16.50.0/24", vlan=50, role="gpu-storage", description="GPU nodes <-> storage (RoCE)"),
]
VLANS = [dict(vid=30, name="k8s"), dict(vid=40, name="ceph-public"), dict(vid=41, name="ceph-cluster"),
         dict(vid=50, name="gpu-storage")]

FAULTS = {
    "miscable": dict(level=1, title="Two InfiniBand cables swapped on a node",
        ticket="Remote hands finished re-cabling {node} after an HCA swap. Before it goes back to the customer, confirm the cabling.",
        answer="./lab.sh netbox cabling: {node} mlx5_{a} sees ib-rail-{b} and mlx5_{b} sees ib-rail-{a}. The two cables were "
               "swapped. Links are up and ibstat looks perfect, so nothing alarms, but the fabric is rail-optimized: rank traffic "
               "from GPU {a} now crosses to the wrong rail, through the spine, and on real hardware NCCL busbw drops for every job that uses the node "
               "(the simulator's NCCL doesn't model cabling, which is exactly why cabling is its own handover gate). "
               "Action: remote hands swap the two cables at the node (labels {node}-mlx5_{a} / {node}-mlx5_{b}), rerun the cabling "
               "check and the NCCL ATP. Prevent it: cable labels printed from NetBox, and a cabling check in the handover gate."),
    "wrong-port": dict(level=2, title="Node plugged into the wrong leaf port",
        ticket="{node} gets no DHCP address on the provisioning network after a chassis swap. MAAS doesn't see it PXE boot.",
        answer="./lab.sh netbox cabling: {node} eno1 is on {leaf} {seen} but NetBox (and the rendered switch config) expect {exp}. "
               "The port it's really on has the default config (shutdown / no PXE VLAN), so DHCP never reaches MAAS. Action: move "
               "the cable to {exp} (the switch config follows NetBox, never the other way round), or if the new port is the right "
               "design, change the cable in NetBox, ./lab.sh netbox render + plan + apply. Then retry commissioning."),
    "ip-dup": dict(level=1, title="Duplicate IP address in the source of truth",
        ticket="The nightly render job failed after someone reserved an address for a new jump host.",
        answer="./lab.sh netbox validate: {ip} is assigned twice: to {node} eno1 and to jump-01. Rendering would hand the same "
               "address to two machines (MAAS static IP + the jump host). Action: give jump-01 a free address from the prefix "
               "(NetBox 'next available IP'), validate, render. That is why validate runs before render in CI: bad data must not "
               "reach the switches or MAAS."),
    "mac-mismatch": dict(level=2, title="Motherboard swapped: PXE MAC no longer matches NetBox",
        ticket="{node} had a motherboard replacement. Now MAAS commissioning never starts: MAAS lists an unknown 'new' machine instead.",
        answer="./lab.sh netbox cabling (which also reads the NIC MACs from the iDRAC inventory): {node} eno1 reports {seen} but "
               "NetBox has {exp}. The new board has new onboard NICs. MAAS matches machines by PXE MAC, so it treats the node as "
               "unknown. Action: update the interface MAC in NetBox, render (fleet.auto.tfvars.json changes), ./lab.sh maas tf "
               "apply, delete the stray 'new' machine in MAAS, recommission. Add 'update MACs' to the part-swap runbook."),
}


# ---------------------------------------------------------------------------------------------
# The as-designed data centre
# ---------------------------------------------------------------------------------------------
def h(*p):
    return gs.h("netbox", *p)


def seed():
    devices, ifaces, cables, ips = [], [], [], []
    racks = [dict(name="rack-%s" % r, site="dc1", u_height=48, power_kw=40 if r != "c" else 17,
                  description="GPU rack" if r != "c" else "storage + network rack") for r in "abc"]

    def dev(name, role, dtype, rack, pos, tenant=None, status="active"):
        devices.append(dict(name=name, role=role, device_type=dtype, rack=rack, position=pos, status=status, tenant=tenant,
                            serial="%s%07d" % ("CN" if "Power" in dtype else "MT", h("sn", name) % 10**7),
                            asset_tag="DC1-%05d" % (h("tag", name) % 10**5)))

    def iface(device, name, kind, mac=None, guid=None, mtu=1500, mode=None, vlans=None):
        ifaces.append(dict(device=device, name=name, type=kind, mac=mac, guid=guid, mtu=mtu, mode=mode, vlans=vlans))

    def cable(a, b, ctype, length):
        cables.append(dict(id=len(cables) + 1, a=list(a), b=list(b), type=ctype, length_m=length,
                           label="%s-%s" % a, status="connected"))

    # network gear
    for r in "abc":
        dev("leaf-%s" % r, "leaf", "Spectrum-4 SN5600", "rack-%s" % r, 42)
        dev("oob-%s" % r, "oob-switch", "SN2201", "rack-%s" % r, 41)
        for p in range(1, 33):
            iface("leaf-%s" % r, "swp%d" % p, "400gbase-x-osfp", mtu=9216)
        for p in range(1, 49):
            iface("oob-%s" % r, "swp%d" % p, "1000base-t")
    for rail in range(8):
        dev("ib-rail-%d" % rail, "ib-leaf", "Quantum-2 QM9790", "rack-c", 30 + rail)
        for p in range(1, 33):
            iface("ib-rail-%d" % rail, "p%d" % p, "infiniband-ndr")

    # GPU nodes: 4 per rack (power density), rail-optimized IB, one leaf per rack for Ethernet
    for i in range(1, 9):
        n, r = "h100-%02d" % i, "a" if i <= 4 else "b"
        u = 2 + 8 * ((i - 1) % 4)                          # XE9680 is 6U; 8U pitch for airflow and cabling
        dev(n, "gpu-node", "PowerEdge XE9680", "rack-" + r, u)
        idx = (i - 1) % 4 + 1
        iface(n, "idrac", "1000base-t", mac="d0:8e:79:01:%02x:%02x" % (i, 1))
        iface(n, "eno1", "100gbase-x-qsfp28", mac="02:5e:10:01:00:%02x" % i, mtu=1500, mode="access")
        iface(n, "eno2", "200gbase-x-qsfp56", mac="02:5e:10:01:01:%02x" % i, mtu=9000, mode="tagged", vlans=[50])
        cable((n, "idrac"), ("oob-" + r, "swp%d" % idx), "cat6", 3)
        cable((n, "eno1"), ("leaf-" + r, "swp%d" % idx), "dac-100g", 2)
        cable((n, "eno2"), ("leaf-" + r, "swp%d" % (idx + 16)), "dac-200g", 2)
        ips += [dict(address="172.16.10.%d/24" % (10 + i), device=n, interface="idrac", role="oob"),
                dict(address="172.16.30.%d/24" % (100 + i), device=n, interface="eno1", role="primary"),
                dict(address="172.16.50.%d/24" % (100 + i), device=n, interface="eno2", role="storage")]
        for p in range(8):
            iface(n, "mlx5_%d" % p, "infiniband-ndr", guid=gs.guid(n, p), mtu=4096)
            cable((n, "mlx5_%d" % p), ("ib-rail-%d" % p, "p%d" % i), "osfp-aoc-400g", 15 if r == "a" else 10)

    # Ceph nodes: 2 per rack (CRUSH failure domain = rack)
    for i in range(1, 7):
        n, r = "ceph-%02d" % i, "abc"[(i - 1) % 3]
        idx = 5 + (i - 1) // 3
        dev(n, "storage-node", "PowerEdge R760xd", "rack-" + r, 36 + 2 * ((i - 1) // 3))
        iface(n, "idrac", "1000base-t", mac="d0:8e:79:02:%02x:%02x" % (i, 1))
        iface(n, "eno1", "100gbase-x-qsfp28", mac="02:5e:10:02:00:%02x" % i, mtu=9000, mode="tagged", vlans=[40])
        iface(n, "eno2", "100gbase-x-qsfp28", mac="02:5e:10:02:01:%02x" % i, mtu=9000, mode="tagged", vlans=[41])
        cable((n, "idrac"), ("oob-" + r, "swp%d" % idx), "cat6", 3)
        cable((n, "eno1"), ("leaf-" + r, "swp%d" % idx), "dac-100g", 2)
        cable((n, "eno2"), ("leaf-" + r, "swp%d" % (idx + 16)), "dac-100g", 2)
        ips += [dict(address="172.16.10.%d/24" % (40 + i), device=n, interface="idrac", role="oob"),
                dict(address="172.16.40.%d/24" % (100 + i), device=n, interface="eno1", role="primary"),
                dict(address="172.16.41.%d/24" % (100 + i), device=n, interface="eno2", role="cluster")]

    sot = dict(_comment="NetBox-style source of truth for the lab DC. Edit this (or NetBox), never the generated configs. "
                        "Validate + render: ./lab.sh netbox validate && ./lab.sh netbox render",
               site=dict(name="dc1", facility="Lab DC 1", time_zone="UTC"),
               tenants=[dict(slug="platform", name="Platform (unassigned capacity)"),
                        dict(slug="acme-ai", name="Acme AI (example customer)", vni=10101, pkey="0x8101",
                             prefix="10.101.0.0/24")],
               racks=racks, vlans=VLANS, prefixes=PREFIXES, devices=devices, interfaces=ifaces, cables=cables,
               ip_addresses=ips)
    return sot


def dump(sot, path):
    """JSON with one record per line in the big lists: readable diffs in git."""
    lines = ["{"]
    keys = list(sot)
    for k_i, k in enumerate(keys):
        v = sot[k]
        end = "," if k_i < len(keys) - 1 else ""
        if isinstance(v, list):
            lines.append('  "%s": [' % k)
            lines += ["    %s%s" % (json.dumps(x, sort_keys=False), "," if i < len(v) - 1 else "") for i, x in enumerate(v)]
            lines.append("  ]" + end)
        else:
            lines.append('  "%s": %s%s' % (k, json.dumps(v), end))
    lines.append("}")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")


def load_state():
    try:
        with open(STATE) as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    s.setdefault("faults", [])
    s.setdefault("hidden", False)
    s.setdefault("applied", None)
    return s


def save_state(s):
    with open(STATE, "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)
        f.write("\n")


def load_sot(s=None):
    with open(SOT) as f:
        sot = json.load(f)
    for flt in (s or {}).get("faults", []):           # data faults live in the SoT itself
        if flt["type"] == "ip-dup":
            sot["devices"].append(dict(name="jump-01", role="jump-host", device_type="PowerEdge R660", rack="rack-c", position=20,
                                       status="planned", tenant=None, serial="CN0000001", asset_tag="DC1-00001"))
            sot["ip_addresses"].append(dict(address=flt["ip"], device="jump-01", interface="eno1", role="primary"))
    return sot


def idx(sot):
    I = {}
    for i in sot["interfaces"]:
        I[(i["device"], i["name"])] = i
    D = {d["name"]: d for d in sot["devices"]}
    peer = {}
    for c in sot["cables"]:
        peer[tuple(c["a"])] = (tuple(c["b"]), c)
        peer[tuple(c["b"])] = (tuple(c["a"]), c)
    return D, I, peer


# ---------------------------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------------------------
def validate(sot):
    D, I, peer = idx(sot)
    errs, warns = [], []
    seen = {}
    nets = [(ipaddress.ip_network(p["prefix"]), p) for p in sot["prefixes"]]
    for a in sot["ip_addresses"]:
        ip = ipaddress.ip_interface(a["address"])
        key = str(ip.ip)
        if key in seen:
            errs.append("duplicate IP %s: %s %s and %s %s" % (key, seen[key]["device"], seen[key]["interface"], a["device"], a["interface"]))
        seen[key] = a
        if not any(ip.ip in n for n, _ in nets):
            errs.append("IP %s (%s %s) is outside every prefix" % (a["address"], a["device"], a["interface"]))
        elif not any(ip.network == n for n, _ in nets):
            errs.append("IP %s (%s) has the wrong mask for its prefix" % (a["address"], a["device"]))
        if a["device"] not in D:
            errs.append("IP %s assigned to unknown device %s" % (a["address"], a["device"]))
    macs = {}
    for i in sot["interfaces"]:
        if i.get("mac"):
            if i["mac"] in macs:
                errs.append("duplicate MAC %s on %s %s and %s %s" % (i["mac"], macs[i["mac"]][0], macs[i["mac"]][1], i["device"], i["name"]))
            macs[i["mac"]] = (i["device"], i["name"])
    used = {}
    for c in sot["cables"]:
        for end in (tuple(c["a"]), tuple(c["b"])):
            if end not in I:
                errs.append("cable %d: unknown interface %s %s" % (c["id"], end[0], end[1]))
            if end in used:
                errs.append("interface %s %s has two cables (%d and %d)" % (end[0], end[1], used[end], c["id"]))
            used[end] = c["id"]
    for d in sot["devices"]:
        if d["role"] not in ("gpu-node", "storage-node"):
            continue
        for i in [x for x in sot["interfaces"] if x["device"] == d["name"]]:
            if (d["name"], i["name"]) not in peer:
                (errs if d["status"] == "active" else warns).append("%s %s has no cable" % (d["name"], i["name"]))
            m = re.match(r"mlx5_(\d)$", i["name"])
            if m and (d["name"], i["name"]) in peer:
                far = peer[(d["name"], i["name"])][0]
                if far[0] != "ib-rail-%s" % m.group(1):
                    errs.append("%s %s is cabled to %s %s: rail-optimized design needs ib-rail-%s"
                                % (d["name"], i["name"], far[0], far[1], m.group(1)))
        if d.get("tenant") and d["tenant"] not in [t["slug"] for t in sot["tenants"]]:
            errs.append("%s: unknown tenant %s" % (d["name"], d["tenant"]))
        if d.get("tenant") not in (None, "platform") and d["status"] != "active":
            errs.append("%s is assigned to %s but its status is %s" % (d["name"], d["tenant"], d["status"]))
    return errs, warns


# ---------------------------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------------------------
def ip_of(sot, dev, iface):
    for a in sot["ip_addresses"]:
        if a["device"] == dev and a["interface"] == iface:
            return a["address"]
    return None


def render_fleet(sot):
    D, I, _ = idx(sot)
    fleet = {}
    for d in sot["devices"]:
        if d["role"] not in ("gpu-node", "storage-node"):
            continue
        n = d["name"]
        gpu = d["role"] == "gpu-node"
        fleet[n] = dict(role="gpu" if gpu else "storage", model=d["device_type"], pool="gpu-compute" if gpu else "ceph-storage",
                        rack=d["rack"].split("-")[1], idrac=ip_of(sot, n, "idrac").split("/")[0],
                        mac=I[(n, "eno1")]["mac"], ip=ip_of(sot, n, "eno1").split("/")[0])
    # tfvars JSON has no comment syntax (an extra key would be an undeclared variable): see netbox/README.md
    return {"fleet_inventory": fleet}


def render_netris(sot):
    """Netris-style network intent: what the network controller should configure per tenant."""
    D, I, peer = idx(sot)
    out = {"_comment": "GENERATED from netbox/sot.json: Netris-style intent (V-Nets on the Ethernet leafs, IB partitions for UFM).",
           "vnets": [], "ib_partitions": []}
    for t in sot["tenants"]:
        if t["slug"] == "platform":
            continue
        nodes = sorted(d["name"] for d in sot["devices"] if d.get("tenant") == t["slug"])
        net = ipaddress.ip_network(t["prefix"])
        ports = []
        for n in nodes:
            far = peer.get((n, "eno1"))
            if far:
                ports.append(dict(switch=far[0][0], port=far[0][1], device=n, interface="eno1", vlan="untagged"))
        out["vnets"].append(dict(name="%s-frontend" % t["slug"], tenant=t["slug"], vxlan_vni=t["vni"],
                                 vlan_id=3000 + (t["vni"] % 1000), gateway="%s/%d" % (next(net.hosts()), net.prefixlen),
                                 state="active" if nodes else "empty", ports=ports))
        guids = [dict(device=n, hca=i["name"], guid=i["guid"]) for n in nodes
                 for i in sot["interfaces"] if i["device"] == n and i["type"] == "infiniband-ndr"]
        out["ib_partitions"].append(dict(name="%s-compute" % t["slug"], tenant=t["slug"], pkey=t["pkey"], membership="full",
                                         ipoib=False, members=guids))
    return out


def render_leaf(sot, leaf):
    D, I, peer = idx(sot)
    tenant_vlan = {t["slug"]: 3000 + (t["vni"] % 1000) for t in sot["tenants"] if t.get("vni")}
    lines = ["# GENERATED by ./lab.sh netbox render from netbox/sot.json. Do not edit on the switch.",
             "# %s (%s, %s)" % (leaf, D[leaf]["device_type"], D[leaf]["rack"]),
             "nv set bridge domain br_default vlan 30,40-41,50,%s" % ",".join(str(v) for v in sorted(tenant_vlan.values())), ""]
    for p in sorted([i for i in sot["interfaces"] if i["device"] == leaf], key=lambda x: int(x["name"][3:])):
        far = peer.get((leaf, p["name"]))
        if not far:
            lines.append("nv set interface %s link state down        # unused" % p["name"])
            continue
        (fd, fi), _ = far
        nic = I[(fd, fi)]
        dev = D[fd]
        lines.append("nv set interface %s description '%s:%s'" % (p["name"], fd, fi))
        lines.append("nv set interface %s link mtu %d" % (p["name"], 9216 if nic["mtu"] > 1500 else 1500))
        if fi == "eno1" and dev["role"] == "gpu-node":
            vid = tenant_vlan.get(dev.get("tenant"), 30)
            lines.append("nv set interface %s bridge domain br_default vlan %d%s" % (
                p["name"], vid, "   # tenant %s" % dev["tenant"] if dev.get("tenant") in tenant_vlan else "   # k8s / platform"))
            lines.append("nv set interface %s bridge domain br_default untagged 1   # native = PXE / provisioning (MAAS)" % p["name"])
        else:
            lines.append("nv set interface %s bridge domain br_default vlan %s" % (p["name"], ",".join(str(v) for v in nic["vlans"] or [])))
    return "\n".join(lines) + "\n"


def render_topology(sot):
    D, I, peer = idx(sot)
    rails = {}
    for c in sot["cables"]:
        for a, b in ((c["a"], c["b"]), (c["b"], c["a"])):
            if a[0].startswith("ib-rail-") and b[0] in D and D[b[0]]["role"] == "gpu-node":
                rails.setdefault(a[0], set()).add(b[0])
    sys.path.insert(0, os.path.join(ROOT, "slurm"))
    from slurmsim import compress
    lines = ["# GENERATED by ./lab.sh netbox render from the InfiniBand cabling in netbox/sot.json.",
             "# Rail-optimized fabric: every node has one HCA on every rail switch, so all nodes are",
             "# equally close; one switch per rail and a spine above them."]
    for r in sorted(rails):
        lines.append("SwitchName=%s Nodes=%s" % (r, compress(rails[r])))
    lines.append("SwitchName=ib-spine Switches=ib-rail-[0-%d]" % (len(rails) - 1))
    return "\n".join(lines) + "\n"


def render_inventory(sot):
    groups = {}
    for d in sot["devices"]:
        if d["role"] not in ("gpu-node", "storage-node"):
            continue
        line = "%s ansible_host=%s idrac=%s serial=%s" % (d["name"], ip_of(sot, d["name"], "eno1").split("/")[0],
                                                          ip_of(sot, d["name"], "idrac").split("/")[0], d["serial"])
        for g in (d["role"].replace("-node", ""), d["rack"].replace("-", "_"), "tenant_" + (d.get("tenant") or "platform").replace("-", "_")):
            groups.setdefault(g, []).append(line if g in ("gpu", "storage") else d["name"])
    out = ["# GENERATED by ./lab.sh netbox render from netbox/sot.json."]
    for g in sorted(groups):
        out += ["", "[%s]" % g] + groups[g]
    return "\n".join(out) + "\n"


def render_all(sot):
    os.makedirs(os.path.join(OUT, "switches"), exist_ok=True)
    files = {TFVARS: json.dumps(render_fleet(sot), indent=2) + "\n",
             os.path.join(OUT, "netris.json"): json.dumps(render_netris(sot), indent=2) + "\n",
             os.path.join(OUT, "topology.conf"): render_topology(sot),
             os.path.join(OUT, "inventory.ini"): render_inventory(sot)}
    for d in sot["devices"]:
        if d["role"] == "leaf":
            files[os.path.join(OUT, "switches", d["name"] + ".nvue")] = render_leaf(sot, d["name"])
    changed = []
    for p, text in files.items():
        old = open(p).read() if os.path.exists(p) else None
        if old != text:
            with open(p, "w") as f:
                f.write(text)
            changed.append(p)
    return files, changed


def intent(sot):
    """The network state a controller would push: per switch port, per IB partition."""
    st = {}
    for d in sot["devices"]:
        if d["role"] == "leaf":
            for line in render_leaf(sot, d["name"]).split("\n"):
                m = re.match(r"nv set interface (\S+) (.*?)(\s+#.*)?$", line)
                if m:
                    st.setdefault("%s %s" % (d["name"], m.group(1)), []).append(m.group(2).strip())
    for p in render_netris(sot)["ib_partitions"]:
        st["ufm pkey %s (%s)" % (p["pkey"], p["name"])] = sorted("%s/%s" % (m["device"], m["hca"]) for m in p["members"])
    return st


# ---------------------------------------------------------------------------------------------
# cabling check: what the devices actually see
# ---------------------------------------------------------------------------------------------
def observed(sot, s):
    D, I, peer = idx(sot)
    seen = {}
    for c in sot["cables"]:
        a, b = tuple(c["a"]), tuple(c["b"])
        if a[0] in D and D[a[0]]["role"] in ("gpu-node", "storage-node"):
            seen[a] = dict(neighbor=b, mac=I[a].get("mac"))
    for f in s["faults"]:
        n = f.get("node")
        if f["type"] == "miscable":
            ka, kb = (n, "mlx5_%d" % f["a"]), (n, "mlx5_%d" % f["b"])
            seen[ka]["neighbor"], seen[kb]["neighbor"] = seen[kb]["neighbor"], seen[ka]["neighbor"]
        elif f["type"] == "wrong-port":
            seen[(n, "eno1")]["neighbor"] = (f["leaf"], f["seen"])
        elif f["type"] == "mac-mismatch":
            seen[(n, "eno1")]["mac"] = f["seen"]
    g = gs.load_state()                                 # a dead IB link shows no neighbour at all
    now = time.time()
    for (n, i), v in seen.items():
        m = re.match(r"mlx5_(\d)$", i)
        if m and n in gs.NODES and gs.port_state(g, n, int(m.group(1)), now)["state"] != 4:
            v["neighbor"] = None
    return seen


def cabling(sot, s):
    D, I, peer = idx(sot)
    seen = observed(sot, s)
    rows, bad = [], 0
    for (n, i), v in sorted(seen.items()):
        exp = peer[(n, i)][0]
        how = "ibnetdiscover" if i.startswith("mlx5") else ("iDRAC LLDP" if i == "idrac" else "LLDP")
        got = v["neighbor"]
        ok = got == exp
        note = ""
        if got is None:
            note = "no neighbour (link down?)"
        elif not ok:
            note = "expected %s %s" % exp
        if v["mac"] != I[(n, i)].get("mac"):
            ok = False
            note = (note + "; " if note else "") + "MAC %s, NetBox has %s (from Redfish inventory)" % (v["mac"], I[(n, i)]["mac"])
        if not ok:
            bad += 1
        rows.append((n, i, how, "%s %s" % got if got else "-", "ok" if ok else "MISMATCH", note))
    return rows, bad


# ---------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------
def expand(expr):
    sys.path.insert(0, os.path.join(ROOT, "slurm"))
    from slurmsim import expand as ex
    return [x for part in expr.split(",") for x in ex(part)] if "[" not in expr else ex(expr)


def show(sot, name):
    D, I, peer = idx(sot)
    if name not in D:
        return "no device %s\n" % name
    d = D[name]
    out = ["%s  %s  %s U%d  status=%s  tenant=%s  serial=%s  asset=%s" % (name, d["device_type"], d["rack"], d["position"],
           d["status"], d.get("tenant") or "-", d["serial"], d["asset_tag"]), ""]
    out.append("%-8s %-18s %-20s %-22s %-6s %s" % ("IFACE", "TYPE", "MAC / GUID", "CABLE TO", "MTU", "IP"))
    for i in [x for x in sot["interfaces"] if x["device"] == name]:
        far = peer.get((name, i["name"]))
        out.append("%-8s %-18s %-20s %-22s %-6d %s" % (i["name"], i["type"][:18], i.get("mac") or i.get("guid") or "-",
                   ("%s %s" % far[0]) if far else "-", i["mtu"], ip_of(sot, name, i["name"]) or ""))
    return "\n".join(out) + "\n"


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, a = argv[0], argv[1:]
    s = load_state()
    if cmd == "seed":
        dump(seed(), SOT)
        print("wrote %s" % os.path.relpath(SOT, os.getcwd()))
        return 0
    sot = load_sot(s)
    if cmd == "validate":
        errs, warns = validate(sot)
        print("%d devices, %d interfaces, %d cables, %d IPs, %d prefixes" % (len(sot["devices"]), len(sot["interfaces"]),
              len(sot["cables"]), len(sot["ip_addresses"]), len(sot["prefixes"])))
        for w in warns:
            print("  warn:  " + w)
        for e in errs:
            print("  ERROR: " + e)
        print("valid" if not errs else "%d error(s): fix the source of truth before rendering" % len(errs))
        return 1 if errs else 0
    if cmd == "render":
        errs, _ = validate(sot)
        if errs:
            print("validate failed (%d errors): refusing to render. Run ./lab.sh netbox validate" % len(errs))
            return 1
        files, changed = render_all(sot)
        for p in files:
            print("  %s %s" % ("changed  " if p in changed else "unchanged", os.path.relpath(p, os.getcwd())))
        return 0
    if cmd in ("plan", "apply"):
        new = intent(sot)
        old = s["applied"] or {}
        adds = [k for k in new if k not in old]
        dels = [k for k in old if k not in new]
        chg = [k for k in new if k in old and new[k] != old[k]]
        if not old:
            print("nothing applied yet: first apply pushes %d port/partition configs" % len(new))
        for k in chg:
            print("  ~ %s" % k)
            for x in old[k]:
                if x not in new[k]:
                    print("      - %s" % x)
            for x in new[k]:
                if x not in old[k]:
                    print("      + %s" % x)
        for k in adds if old else []:
            print("  + %s: %s" % (k, "; ".join(new[k])[:120]))
        for k in dels:
            print("  - %s" % k)
        print("Plan: %d to add, %d to change, %d to remove." % (len(adds), len(chg), len(dels)))
        if cmd == "apply":
            errs, _ = validate(sot)
            if errs:
                print("validate failed: not applying")
                return 1
            s["applied"] = new
            save_state(s)
            print("Applied (simulated push to the network controller and UFM).")
        return 0
    if cmd == "cabling":
        rows, bad = cabling(sot, s)
        verbose = "-v" in a
        print("%-8s %-7s %-14s %-16s %-9s %s" % ("DEVICE", "IFACE", "SOURCE", "SEES", "RESULT", "NOTE"))
        for r in rows:
            if verbose or r[4] != "ok":
                print("%-8s %-7s %-14s %-16s %-9s %s" % r)
        print("%d interfaces checked, %d mismatch(es)%s" % (len(rows), bad, "" if verbose else "   (-v lists every interface)"))
        return 1 if bad else 0
    if cmd in ("assign", "unassign"):
        tenant = a[0] if cmd == "assign" else None
        nodes = expand(a[1] if cmd == "assign" else a[0]) if a else []
        raw = json.load(open(SOT))
        if tenant and tenant not in [t["slug"] for t in raw["tenants"]]:
            sys.exit("unknown tenant %s (tenants: %s)" % (tenant, ", ".join(t["slug"] for t in raw["tenants"])))
        names = {d["name"] for d in raw["devices"]}
        for n in nodes:
            if n not in names:
                sys.exit("unknown device %s" % n)
        for d in raw["devices"]:
            if d["name"] in nodes:
                d["tenant"] = tenant
        dump(raw, SOT)
        print("%s %s -> %s. Next: ./lab.sh netbox render && ./lab.sh netbox plan" % (cmd, ",".join(nodes), tenant or "platform"))
        return 0
    if cmd == "show":
        sys.stdout.write(show(sot, a[0] if a else "h100-01"))
        return 0
    if cmd == "faults":
        for k, v in FAULTS.items():
            print("  %-13s L%d  %s" % (k, v["level"], v["title"]))
        return 0
    if cmd == "drill":
        lvl = int(a[0]) if a else 3
        t = random.choice([k for k, v in FAULTS.items() if v["level"] <= lvl])
        f = add_fault(s, t, sot)
        s["hidden"] = True
        save_state(s)
        print("TICKET (%s): %s" % (time.strftime("%H:%M"), FAULTS[t]["ticket"].format(**f)))
        return 0
    if cmd == "add":
        if not a or a[0] not in FAULTS:
            sys.exit("usage: add <type> [node]   (types: %s)" % " ".join(FAULTS))
        f = add_fault(s, a[0], sot, a[1] if len(a) > 1 else None)
        save_state(s)
        print("injected %s on %s" % (a[0], f["node"]))
        return 0
    if cmd == "reveal":
        for f in s["faults"]:
            print("%s  [%s]\n  %s\n" % (FAULTS[f["type"]]["title"], f["type"], FAULTS[f["type"]]["answer"].format(**f)))
        if not s["faults"]:
            print("no active NetBox/cabling faults")
        return 0
    if cmd == "clear":
        s["faults"], s["hidden"] = [], False
        save_state(s)
        print("cabling / data faults cleared")
        return 0
    sys.exit("unknown command %s\n%s" % (cmd, __doc__))


def add_fault(s, t, sot, node=None):
    node = node or random.choice(gs.NODES)
    f = dict(type=t, node=node, since=int(time.time()))
    if t == "miscable":
        a = random.randrange(7)
        f.update(a=a, b=a + 1)
    elif t == "wrong-port":
        r = "a" if gs.NODES.index(node) < 4 else "b"
        exp_port = (gs.NODES.index(node) % 4) + 1
        f.update(leaf="leaf-" + r, seen="swp%d" % (exp_port + 8), exp="leaf-%s swp%d" % (r, exp_port))
    elif t == "ip-dup":
        f["ip"] = "172.16.30.%d/24" % (100 + gs.NODES.index(node) + 1)
    elif t == "mac-mismatch":
        D, I, _ = idx(sot)
        f.update(exp=I[(node, "eno1")]["mac"], seen="b4:83:51:%02x:%02x:%02x" % tuple(h("mb", node, k) % 256 for k in range(3)))
    s["faults"] = [x for x in s["faults"] if x["type"] != t] + [f]
    return f


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
