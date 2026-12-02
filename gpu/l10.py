#!/usr/bin/env python3
"""l10.py - review the manufacturer's L10 test evidence before the servers are accepted on site.

Before a GPU server ships, the manufacturer integrates and tests it at rack level ("L10"): inventory, memory test,
CPU stress, GPU burn-in, DCGM diagnostics, NCCL inside the node, PCIe and InfiniBand links, power supplies. They send
an evidence pack per server. The deployment engineer checks it against two things before the trucks arrive:

  1. the purchase order's test requirements      gpu/l10-requirements.json
  2. the source of truth                         netbox/sot.json (serial, BMC MAC, PXE MAC, InfiniBand GUIDs, rack/U)

and records each finding with a category:
  RMA     a part is faulty or missing: the vendor replaces it (DIMM, GPU, PSU)
  RETEST  the evidence doesn't prove the requirement: test missing, too short, too old, below our threshold
  DATA    the evidence doesn't match NetBox: wrong box, swapped labels or a part changed after the inventory
  UPDATE  firmware below the minimum the design allows: update it before ATP
  INFO    expected and recorded only (e.g. factory firmware older than the locked version: updated on site)

  check [node...] [--no-files]   review the packs -> gpu/reports/l10-<stamp>.md/.json (exit 1 if anything but INFO)
  show <node> [--json]           one evidence pack, summarised (or the raw JSON the vendor sent)
  faults | add <type> [node]     list / inject an evidence problem
  drill [level 1-3] [count]      inject hidden problems (default 3) and print the ticket
  reveal | clear                 answer key / fresh, clean evidence packs
Evidence packs: gpu/l10/<node>.json (regenerated from gpu/l10/state.json). The format is fictional but modelled on
real rack-integration reports. Standard library only; Python 3.9.
"""
import calendar
import json
import os
import random
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [HERE, os.path.join(ROOT, "netbox")]
import gpusim as gs  # noqa: E402
import sot as nb     # noqa: E402

EVDIR = os.environ.get("L10_DIR", os.path.join(HERE, "l10"))
STATE = os.path.join(EVDIR, "state.json")
NOW = time.time()
DAY = 86400
DIMM_SLOTS = ["A%d" % i for i in range(1, 17)] + ["B%d" % i for i in range(1, 17)]
FACTORY_FW = {"bios": "2.5.2", "idrac": "7.10.90.00", "hca_fw": gs.CX7_FW_OLD, "vbios": "96.00.99.00.01"}

FAULTS = {
    "psu-fail": dict(level=1, title="PSU failed during the factory test",
        answer="{node}: tests.psu is FAIL: PSU {x} reports 'Critical: input lost / output failed' and only 5 of 6 PSUs were "
               "OK. An 8x H100 node needs its PSUs for full-power redundancy. Category RMA: the vendor replaces the PSU and "
               "re-runs the psu test before shipping."),
    "missing-test": dict(level=1, title="A required test is missing from the pack",
        answer="{node}: the pack has no '{x}' test, but l10-requirements.json requires it. Category RETEST: no evidence means "
               "no acceptance. Ask the vendor to run it and resend the pack (don't accept 'it passed, we just didn't attach it')."),
    "short-burnin": dict(level=1, title="GPU burn-in shorter than the PO requires",
        answer="{node}: gpu_burnin ran {x} h; the PO requires 24 h. The result says PASS, but infant-mortality faults (memory, "
               "VRMs, NVLink) need the full soak to appear. Category RETEST: the vendor re-runs the full 24 h burn-in."),
    "dimm-ecc": dict(level=2, title="Uncorrectable memory error, hidden by a passing re-run",
        answer="{node}: memtest's final result is PASS, but run 1 FAILED with an uncorrectable error on DIMM {x}; the vendor "
               "reseated it and run 2 passed. An uncorrectable error is a hardware fault even if a re-run passes: it comes "
               "back in production as a machine-check and kills a customer job. Category RMA: replace DIMM {x}, re-run memtest."),
    "dimm-missing": dict(level=2, title="31 of 32 DIMMs",
        answer="{node}: inventory has 31 DIMMs, slot {x} is empty; the PO says 32 x 64 GB. memtest passes because it tests what "
               "is there. 2 TB becomes 1.94 TB and the memory channels are unbalanced (lower bandwidth). Category RMA: missing part."),
    "serial-mismatch": dict(level=2, title="System serial doesn't match NetBox",
        answer="{node}: the pack's system serial is {x}, NetBox says {exp} for that rack position. Either the vendor tested a "
               "different box, or the labels were swapped. Category DATA: don't power it on until the vendor confirms which "
               "chassis is in {rack} U{pos}. If the box is right, NetBox is fixed through a reviewed change, never by hand."),
    "stale": dict(level=2, title="Evidence older than 90 days",
        answer="{node}: every test in the pack ran {x} days ago (limit 90). The server sat in a warehouse: firmware, parts and "
               "the test itself are no longer evidence of today's state. Category RETEST: re-run the L10 suite."),
    "dcgm-level1": dict(level=2, title="DCGM diagnostic at level 1, not level 3",
        answer="{node}: dcgm_diag ran at level 1 (a ~1 minute deployment check), not level 3 (~30 min: memory, PCIe, "
               "targeted stress and power). Level 1 can't find the faults the PO asks for. Category RETEST: run dcgmi diag -r 3."),
    "gpu-xid": dict(level=3, title="Xid 79 in burn-in, hidden by a passing re-run",
        answer="{node}: gpu_burnin final result PASS, but run 1 stopped with Xid 79 (GPU {x} fell off the bus) and the vendor "
               "rebooted and re-ran. A GPU that drops off the bus under load will do it again in production. Category RMA: "
               "vendor investigates GPU {x} / baseboard, replaces, re-runs the full burn-in."),
    "pcie-x8": dict(level=3, title="GPU at PCIe x8, but the vendor marked it PASS",
        answer="{node}: pcie_link result is PASS, but GPU {x} trained at Gen5 x8 (the vendor's test only checks the link is up). "
               "Our requirement is x16: half the host-to-device bandwidth, and our ATP would fail it on site. Category RETEST: "
               "vendor reseats the GPU / riser, re-runs. Lesson: check the values, not the vendor's PASS."),
    "nccl-low": dict(level=3, title="NCCL inside the node below our threshold, vendor PASS",
        answer="{node}: nccl_intra busbw is {x} GB/s with result PASS: the vendor's pass mark is 300, the PO says 450. 8 GPUs on "
               "NVLink/NVSwitch should reach ~480. Low intra-node busbw points at an NVLink/NVSwitch or baseboard problem. "
               "Category RETEST: vendor diagnoses (nvidia-smi nvlink -e, fabric manager log) and re-runs; RMA the baseboard if it stays low."),
    "guid-mismatch": dict(level=3, title="InfiniBand GUID changed after the NetBox import",
        answer="{node}: mlx5_{x} has GUID {got}, NetBox has {exp}. The HCA was swapped at the factory after the inventory was "
               "sent. Everything works, but UFM partitions (PKeys) are built from NetBox GUIDs: the tenant's IB partition would "
               "miss this port and NCCL would fail on day one. Category DATA: confirm with the vendor, then update NetBox through "
               "a reviewed change and re-render (./lab.sh netbox render)."),
    "bmc-mac": dict(level=3, title="BMC MAC doesn't match NetBox",
        answer="{node}: the pack's BMC MAC is {got}, NetBox has {exp}. The motherboard (and its iDRAC) was replaced at the "
               "factory. On site the DHCP reservation and MAAS (power driver, PXE) are rendered from NetBox, so the BMC would "
               "get no address and the node can't be enrolled. Category DATA: update NetBox from the vendor's confirmation, re-render."),
    "fw-below-min": dict(level=3, title="iDRAC firmware below the design minimum",
        answer="{node}: iDRAC {x} is older than firmware_min (7.10.70.00). Factory firmware older than the locked version is "
               "normal (INFO), but below the minimum the Redfish settings and the update path the BMC audit uses aren't "
               "supported. Category UPDATE: ask the vendor to update before shipping, or plan a staged iDRAC update on site."),
}


def vt(v):
    return tuple(int(x) for x in v.replace("-", ".").split(".") if x.isdigit())


def load_req():
    with open(os.path.join(HERE, "l10-requirements.json")) as f:
        return json.load(f)


def load_state():
    try:
        with open(STATE) as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    s.setdefault("faults", [])
    s.setdefault("hidden", False)
    s.setdefault("ship", int(NOW - 12 * DAY))
    return s


def save_state(s):
    os.makedirs(EVDIR, exist_ok=True)
    with open(STATE, "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)
        f.write("\n")


def sot_view():
    sot = nb.load_sot(nb.load_state())
    D, I, _ = nb.idx(sot)
    return D, I


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def parse(t):
    return calendar.timegm(time.strptime(t, "%Y-%m-%dT%H:%M:%SZ"))


def fake_mac(*seed):
    return "b4:83:51:%02x:%02x:%02x" % tuple(gs.h("l10mac", *seed, k) % 256 for k in range(3))


# ---------------------------------------------------------------------------------------------
# Evidence packs
# ---------------------------------------------------------------------------------------------
def clean_pack(node, D, I, ship):
    d = D[node]
    t0 = ship - 3 * DAY                         # the test run started three days before shipping
    tests = [
        dict(name="memtest", start=iso(t0), hours=4.5, tool="memtest (2 passes)", result="PASS",
             runs=[dict(run=1, result="PASS", errors={})]),
        dict(name="cpu_stress", start=iso(t0 + 5 * 3600), hours=6.0, tool="stress-ng --cpu 224", result="PASS"),
        dict(name="gpu_burnin", start=iso(t0 + 12 * 3600), hours=24.0, tool="dcgmproftester12 / gpu-burn", result="PASS",
             runs=[dict(run=1, result="PASS", events=[])],
             gpus=[dict(index=g, max_temp_c=round(gs.jitter(71, 79, node, "l10t", g)), max_power_w=round(gs.jitter(688, 700, node, "l10p", g)),
                        throttle_events=[]) for g in range(gs.NGPU)]),
        dict(name="dcgm_diag", start=iso(t0 + 37 * 3600), hours=0.6, tool="dcgmi diag -r 3", level=3, result="PASS",
             tests=["software", "pcie", "gpu_memory", "memory_bandwidth", "diagnostic", "targeted_stress", "targeted_power"]),
        dict(name="nccl_intra", start=iso(t0 + 38 * 3600), hours=0.2, tool="all_reduce_perf -b 8 -e 8G -f 2 -g 8",
             busbw_gbps=round(gs.jitter(472, 486, node, "l10nccl"), 1), vendor_pass_mark_gbps=300, result="PASS"),
        dict(name="pcie_link", start=iso(t0 + 38.5 * 3600), hours=0.1, tool="lspci -vv (LnkSta)", result="PASS",
             gpus=[dict(index=g, bus="0000:%s:00.0" % gs.GPU_BUS[g], gen=5, width=16) for g in range(gs.NGPU)]),
        dict(name="ib_link", start=iso(t0 + 38.6 * 3600), hours=0.1, tool="ibstat + loopback cable", result="PASS",
             ports=[dict(hca="mlx5_%d" % p, state="Active", rate_gbps=400) for p in range(gs.NGPU)]),
        dict(name="psu", start=iso(t0 + 39 * 3600), hours=0.5, tool="AC redundancy pull test", result="PASS",
             psus=[dict(id=i, model="2800W Titanium", status="OK") for i in range(1, 7)]),
    ]
    return {
        "format": "L10 rack integration test report (simulated vendor format v2)",
        "order": "PO-2026-0193", "factory": "integration site 3 (simulated)", "operator": "L10-OP-%02d" % (gs.h("op", node) % 40),
        "shipped": iso(ship), "rack": d["rack"], "position": d["position"],
        "system": dict(model=d["device_type"], hostname_label=node, serial=d["serial"],
                       bmc_mac=I[(node, "idrac")]["mac"], pxe_mac=I[(node, "eno1")]["mac"]),
        "firmware": dict(FACTORY_FW),
        "inventory": dict(
            cpus=["Intel Xeon Platinum 8480+"] * 2,
            dimms=[dict(slot=sl, size_gb=64, serial="80CE%08X" % (gs.h("dimm", node, sl) % (1 << 32)), status="OK") for sl in DIMM_SLOTS],
            gpus=[dict(index=g, model=gs.GPU_NAME, serial=gs.serial(node, g), bus="0000:%s:00.0" % gs.GPU_BUS[g]) for g in range(gs.NGPU)],
            hcas=[dict(name="mlx5_%d" % p, guid=I[(node, "mlx5_%d" % p)]["guid"], fw=FACTORY_FW["hca_fw"]) for p in range(gs.NGPU)],
            psus=[dict(id=i, model="2800W Titanium") for i in range(1, 7)],
            nvme=[dict(slot=i, model="3.84TB NVMe U.2 Gen4", size_tb=3.84) for i in range(8)]),
        "tests": tests,
    }


def test_of(p, name):
    return next((t for t in p["tests"] if t["name"] == name), None)


def apply_fault(p, f, D, I):
    t, x = f["type"], f.get("x")
    if t == "psu-fail":
        ps = test_of(p, "psu")
        ps["result"] = "FAIL"
        ps["psus"][x - 1]["status"] = "Critical: input lost / output failed"
    elif t == "missing-test":
        p["tests"] = [y for y in p["tests"] if y["name"] != x]
    elif t == "short-burnin":
        test_of(p, "gpu_burnin")["hours"] = float(x)
    elif t == "dimm-ecc":
        m = test_of(p, "memtest")
        m["runs"] = [dict(run=1, result="FAIL", errors={x: dict(correctable=212, uncorrectable=1)},
                          note="operator: reseated DIMM %s, re-run" % x), dict(run=2, result="PASS", errors={})]
        m["hours"] = 9.0
    elif t == "dimm-missing":
        p["inventory"]["dimms"] = [dm for dm in p["inventory"]["dimms"] if dm["slot"] != x]
    elif t == "serial-mismatch":
        p["system"]["serial"] = x
    elif t == "stale":
        shift = (NOW - x * DAY) - min(parse(y["start"]) for y in p["tests"])
        for y in p["tests"]:
            y["start"] = iso(parse(y["start"]) + shift)
    elif t == "dcgm-level1":
        dg = test_of(p, "dcgm_diag")
        dg.update(level=1, tool="dcgmi diag -r 1", hours=0.02, tests=["software", "pcie"])
    elif t == "gpu-xid":
        b = test_of(p, "gpu_burnin")
        b["runs"] = [dict(run=1, result="FAIL", events=["Xid 79 on GPU %d (bus %s): GPU has fallen off the bus" % (x, gs.GPU_BUS[x])],
                          note="operator: power-cycled, re-run"), dict(run=2, result="PASS", events=[])]
        b["hours"] = 31.0
    elif t == "pcie-x8":
        test_of(p, "pcie_link")["gpus"][x]["width"] = 8
    elif t == "nccl-low":
        test_of(p, "nccl_intra")["busbw_gbps"] = float(x)
    elif t == "guid-mismatch":
        hc = p["inventory"]["hcas"][x]
        hc["guid"] = "0x946dae0300%06x" % (gs.h("l10guid", f["node"], x) % (1 << 24))
    elif t == "bmc-mac":
        p["system"]["bmc_mac"] = fake_mac(f["node"])
    elif t == "fw-below-min":
        p["firmware"]["idrac"] = x


def packs(s):
    D, I = sot_view()
    out = {}
    for n in gs.NODES:
        p = clean_pack(n, D, I, s["ship"])
        for f in s["faults"]:
            if f["node"] == n:
                apply_fault(p, f, D, I)
        out[n] = p
    return out


def write_packs(s):
    os.makedirs(EVDIR, exist_ok=True)
    for n, p in packs(s).items():
        with open(os.path.join(EVDIR, n + ".json"), "w") as f:
            json.dump(p, f, indent=1)
            f.write("\n")


def read_pack(node):
    try:
        with open(os.path.join(EVDIR, node + ".json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def add_fault(s, t, node=None):
    if t not in FAULTS:
        sys.exit("unknown type %s (see: faults)" % t)
    node = node or random.choice([n for n in gs.NODES if n not in [f["node"] for f in s["faults"]]] or gs.NODES)
    f = dict(type=t, node=node)
    r = random.Random("%s%s%s" % (t, node, NOW))
    f["x"] = {"psu-fail": r.randint(1, 6), "missing-test": r.choice(["dcgm_diag", "nccl_intra", "ib_link"]),
              "short-burnin": r.choice([6, 8, 12]), "dimm-ecc": r.choice(DIMM_SLOTS), "dimm-missing": r.choice(DIMM_SLOTS),
              "serial-mismatch": "CN%07d" % r.randrange(10**7), "stale": r.choice([118, 140, 163]),
              "gpu-xid": r.randrange(8), "pcie-x8": r.randrange(8), "nccl-low": r.choice([352.4, 371.9, 398.0]),
              "guid-mismatch": r.randrange(8), "fw-below-min": "6.10.30.00"}.get(t)
    s["faults"] = [x for x in s["faults"] if not (x["node"] == node and x["type"] == t)] + [f]
    return f


# ---------------------------------------------------------------------------------------------
# Review
# ---------------------------------------------------------------------------------------------
def review(node, p, D, I, R, L):
    F = []

    def find(cat, check, finding, where, action):
        F.append(dict(node=node, category=cat, check=check, finding=finding, evidence=where, action=action))

    if p is None:
        find("RETEST", "pack", "no evidence pack received", "gpu/l10/%s.json" % node, "Ask the vendor for the L10 pack; don't accept without it")
        return F
    d, sysm = D[node], p["system"]
    # identity against NetBox
    if sysm["serial"] != d["serial"]:
        find("DATA", "identity", "serial %s, NetBox %s (%s U%s)" % (sysm["serial"], d["serial"], d["rack"], d["position"]),
             "system.serial", "Vendor confirms which chassis is in the position; fix NetBox via reviewed change if needed. Don't power on.")
    if sysm["bmc_mac"] != I[(node, "idrac")]["mac"]:
        find("DATA", "identity", "BMC MAC %s, NetBox %s" % (sysm["bmc_mac"], I[(node, "idrac")]["mac"]), "system.bmc_mac",
             "Board replaced after inventory: update NetBox from vendor confirmation, re-render (DHCP, MAAS)")
    if sysm["pxe_mac"] != I[(node, "eno1")]["mac"]:
        find("DATA", "identity", "PXE MAC %s, NetBox %s" % (sysm["pxe_mac"], I[(node, "eno1")]["mac"]), "system.pxe_mac",
             "Update NetBox, re-render the MAAS fleet")
    for hc in p["inventory"]["hcas"]:
        exp = I.get((node, hc["name"]), {}).get("guid")
        if hc["guid"] != exp:
            find("DATA", "identity", "%s GUID %s, NetBox %s" % (hc["name"], hc["guid"], exp), "inventory.hcas[%s].guid" % hc["name"],
                 "HCA swapped after inventory: confirm, update NetBox (UFM PKeys are built from it), re-render")
    if (p.get("rack"), p.get("position")) != (d["rack"], d["position"]):
        find("DATA", "identity", "pack says %s U%s, NetBox %s U%s" % (p.get("rack"), p.get("position"), d["rack"], d["position"]),
             "rack/position", "Confirm the physical location before cabling")
    # inventory
    inv, RI = p["inventory"], R["inventory"]
    if sysm["model"] != RI["model"]:
        find("DATA", "inventory", "model %s, PO %s" % (sysm["model"], RI["model"]), "system.model", "Wrong product shipped: escalate to the vendor")
    for key, want, what in (("gpus", RI["gpus"], "GPUs"), ("dimms", RI["dimms"], "DIMMs"), ("hcas", RI["hcas"], "HCAs"),
                            ("psus", RI["psus"], "PSUs"), ("nvme", RI["nvme"], "NVMe drives")):
        if len(inv[key]) != want:
            missing = ""
            if key == "dimms":
                missing = " (empty: %s)" % ", ".join(sorted(set(DIMM_SLOTS) - {x["slot"] for x in inv["dimms"]}))
            find("RMA", "inventory", "%d %s, PO says %d%s" % (len(inv[key]), what, want, missing), "inventory.%s" % key,
                 "Missing part: vendor supplies and fits it, re-runs the affected tests")
    for dm in inv["dimms"]:
        if dm["size_gb"] != RI["dimm_gb"]:
            find("RMA", "inventory", "DIMM %s is %d GB (PO %d GB)" % (dm["slot"], dm["size_gb"], RI["dimm_gb"]), "inventory.dimms", "Replace with the ordered part")
    for g in inv["gpus"]:
        if g["model"] != RI["gpu_model"]:
            find("RMA", "inventory", "GPU %d is %s" % (g["index"], g["model"]), "inventory.gpus", "Wrong GPU fitted")
    # required tests and age
    names = [t["name"] for t in p["tests"]]
    for t in R["required_tests"]:
        if t not in names:
            find("RETEST", "tests", "required test '%s' not in the pack" % t, "tests", "Vendor runs it and resends the pack")
    starts = [parse(t["start"]) for t in p["tests"]]
    if starts:
        age = (NOW - min(starts)) / DAY
        if age > R["evidence_max_age_days"]:
            find("RETEST", "age", "tests ran %.0f days ago (limit %d)" % (age, R["evidence_max_age_days"]), "tests[*].start",
                 "Re-run the L10 suite: the evidence no longer describes the server")
    # each test
    m = test_of(p, "memtest")
    if m:
        if m["hours"] < R["memtest_hours_min"]:
            find("RETEST", "memtest", "%.1f h (min %d)" % (m["hours"], R["memtest_hours_min"]), "tests.memtest.hours", "Re-run full memtest")
        for run in m.get("runs", []):
            for slot, e in run.get("errors", {}).items():
                if e.get("uncorrectable"):
                    find("RMA", "memtest", "run %d: %d uncorrectable error(s) on DIMM %s (final result %s)" % (run["run"], e["uncorrectable"], slot, m["result"]),
                         "tests.memtest.runs[%d]" % (run["run"] - 1), "Replace DIMM %s, re-run memtest. A passing re-run doesn't clear a UE." % slot)
        if m["result"] != "PASS":
            find("RMA", "memtest", "result %s" % m["result"], "tests.memtest.result", "Vendor diagnoses and replaces the failing DIMM")
    c = test_of(p, "cpu_stress")
    if c and c["hours"] < R["cpu_stress_hours_min"]:
        find("RETEST", "cpu_stress", "%.1f h (min %d)" % (c["hours"], R["cpu_stress_hours_min"]), "tests.cpu_stress.hours", "Re-run")
    b = test_of(p, "gpu_burnin")
    if b:
        if b["hours"] < R["gpu_burnin_hours_min"]:
            find("RETEST", "gpu_burnin", "%.0f h burn-in (PO %d h), result %s" % (b["hours"], R["gpu_burnin_hours_min"], b["result"]),
                 "tests.gpu_burnin.hours", "Re-run the full burn-in")
        for run in b.get("runs", []):
            for e in run.get("events", []):
                if "Xid" in e:
                    find("RMA", "gpu_burnin", "run %d: %s (final result %s)" % (run["run"], e, b["result"]), "tests.gpu_burnin.runs[%d]" % (run["run"] - 1),
                         "Vendor investigates/replaces the GPU or baseboard, re-runs the full burn-in")
        for g in b.get("gpus", []):
            if g["max_temp_c"] > R["gpu_max_temp_c"]:
                find("RETEST", "gpu_burnin", "GPU %d peaked at %d C (max %d)" % (g["index"], g["max_temp_c"], R["gpu_max_temp_c"]),
                     "tests.gpu_burnin.gpus[%d]" % g["index"], "Vendor checks heatsink/fans, re-runs burn-in")
        if b["result"] != "PASS":
            find("RMA", "gpu_burnin", "result %s" % b["result"], "tests.gpu_burnin.result", "Vendor diagnoses the failing GPU")
    dg = test_of(p, "dcgm_diag")
    if dg:
        if dg.get("level", 0) < R["dcgm_level"]:
            find("RETEST", "dcgm_diag", "level %d (PO: level %d)" % (dg.get("level", 0), R["dcgm_level"]), "tests.dcgm_diag.level", "Run dcgmi diag -r 3")
        if dg["result"] != "PASS":
            find("RMA", "dcgm_diag", "result %s" % dg["result"], "tests.dcgm_diag.result", "Replace the failing GPU")
    nc = test_of(p, "nccl_intra")
    if nc and nc["busbw_gbps"] < R["nccl_intra_busbw_gbps_min"]:
        find("RETEST", "nccl_intra", "busbw %.1f GB/s < %d (vendor marked %s at %d)" % (nc["busbw_gbps"], R["nccl_intra_busbw_gbps_min"],
             nc["result"], nc.get("vendor_pass_mark_gbps", 0)), "tests.nccl_intra.busbw_gbps",
             "Vendor diagnoses NVLink/NVSwitch/baseboard and re-runs; RMA the baseboard if it stays low")
    pc = test_of(p, "pcie_link")
    if pc:
        for g in pc["gpus"]:
            if g["gen"] < R["pcie"]["gen"] or g["width"] < R["pcie"]["width"]:
                find("RETEST", "pcie_link", "GPU %d at Gen%d x%d (need Gen%d x%d), vendor result %s" % (
                    g["index"], g["gen"], g["width"], R["pcie"]["gen"], R["pcie"]["width"], pc["result"]),
                    "tests.pcie_link.gpus[%d]" % g["index"], "Vendor reseats GPU/riser and re-runs; our ATP would fail it on site")
    ib = test_of(p, "ib_link")
    if ib:
        for pt in ib["ports"]:
            if pt["state"] != "Active" or pt["rate_gbps"] < R["ib_rate_gbps"]:
                find("RETEST", "ib_link", "%s %s %d Gb/s" % (pt["hca"], pt["state"], pt["rate_gbps"]), "tests.ib_link.ports", "Vendor checks HCA/cable, re-runs")
    ps = test_of(p, "psu")
    if ps:
        for x in ps["psus"]:
            if x["status"] != "OK":
                find("RMA", "psu", "PSU %d: %s" % (x["id"], x["status"]), "tests.psu.psus[%d]" % (x["id"] - 1), "Replace the PSU, re-run the redundancy test")
    # firmware
    for k, v in p["firmware"].items():
        mn = R["firmware_min"].get(k)
        if mn and vt(v) < vt(mn):
            find("UPDATE", "firmware", "%s %s below the design minimum %s" % (k, v, mn), "firmware.%s" % k,
                 "Update before shipping, or a staged update on site before the BMC audit")
        elif L.get(k) and v != L[k]:
            find("INFO", "firmware", "%s %s from the factory, locked %s" % (k, v, L[k]), "firmware.%s" % k, "Updated on site to the locked version")
    return F


def check(argv):
    nofiles = "--no-files" in argv
    nodes = [a for a in argv if a in gs.NODES] or list(gs.NODES)
    R = load_req()
    with open(os.path.join(HERE, "locked-versions.json")) as f:
        L = json.load(f)
    L = {"bios": L["bios"], "idrac": L["idrac"], "hca_fw": L["hca_fw"], "vbios": L["vbios"]}
    s = load_state()
    if not os.path.exists(os.path.join(EVDIR, nodes[0] + ".json")):
        write_packs(s)
        save_state(s)
    D, I = sot_view()
    t0 = time.time()
    findings = []
    for n in nodes:
        findings += review(n, read_pack(n), D, I, R, L)
    for i, f in enumerate(findings):
        f["id"] = "L10-%03d" % (i + 1)
    took = time.time() - t0
    blocking = [f for f in findings if f["category"] != "INFO"]
    order = ["RMA", "DATA", "RETEST", "UPDATE", "INFO"]
    print("L10 evidence review: %s   (requirements: gpu/l10-requirements.json, identity: netbox/sot.json)\n" % " ".join(nodes))
    print("%-9s %-8s %s" % ("node", "result", "findings"))
    for n in nodes:
        mine = [f for f in findings if f["node"] == n and f["category"] != "INFO"]
        cats = {}
        for f in mine:
            cats[f["category"]] = cats.get(f["category"], 0) + 1
        print("%-9s %-8s %s" % (n, "accept" if not mine else "REJECT", ", ".join("%d %s" % (cats[c], c) for c in order if c in cats) or "-"))
    print()
    for f in sorted(findings, key=lambda f: (order.index(f["category"]), f["node"])):
        if f["category"] != "INFO":
            print("  %s %-8s %-7s %-11s %s" % (f["id"], f["node"], f["category"], f["check"], f["finding"][:100]))
    info = [f for f in findings if f["category"] == "INFO"]
    if info:
        print("  (+%d INFO: factory firmware older than locked versions, updated on site)" % len(info))
    print("\nResult: %d/%d nodes acceptable. %d blocking finding(s). Reviewed in %.1f s (a person takes ~20 min per pack)." % (
        sum(1 for n in nodes if not [f for f in blocking if f["node"] == n]), len(nodes), len(blocking), took))
    if nofiles:
        return 1 if blocking else 0
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(NOW))
    outdir = os.path.join(HERE, "reports")
    os.makedirs(outdir, exist_ok=True)
    base = os.path.join(outdir, "l10-%s" % stamp)
    with open(base + ".json", "w") as f:
        json.dump(dict(generated=stamp, nodes=nodes, requirements=R, findings=findings), f, indent=2)
    md = ["# L10 evidence review: %s" % ", ".join(nodes), "",
          "Generated %s by `gpu/l10.py`. Requirements: `gpu/l10-requirements.json` (from the purchase order). "
          "Identity checked against `netbox/sot.json`. Evidence: `gpu/l10/<node>.json` (simulated vendor packs)." % time.strftime("%Y-%m-%d %H:%M", time.localtime(NOW)), "",
          "## Summary", "", "| Node | Serial (NetBox) | Rack / U | Decision | Blocking findings |", "|---|---|---|---|---|"]
    for n in nodes:
        mine = [f for f in blocking if f["node"] == n]
        md.append("| %s | %s | %s / U%s | %s | %s |" % (n, D[n]["serial"], D[n]["rack"], D[n]["position"],
                                                       "✅ Accept" if not mine else "❌ Reject", len(mine) or "-"))
    md += ["", "## Findings for the vendor", ""]
    if blocking:
        md += ["| ID | Node | Category | Check | Finding | Evidence | Requested action |", "|---|---|---|---|---|---|---|"]
        for f in sorted(blocking, key=lambda f: (order.index(f["category"]), f["node"])):
            md.append("| %s | %s | %s | %s | %s | `%s` | %s |" % (f["id"], f["node"], f["category"], f["check"], f["finding"].replace("|", "/"),
                                                              f["evidence"], f["action"]))
    else:
        md.append("None. All packs meet the purchase-order requirements.")
    md += ["", "## Recorded (INFO)", ""]
    md += ["- %s %s: %s" % (f["id"], f["node"], f["finding"]) for f in info] or ["None."]
    md += ["", "Categories: **RMA** part faulty or missing · **RETEST** evidence doesn't prove the requirement · "
           "**DATA** evidence doesn't match NetBox · **UPDATE** firmware below the design minimum · **INFO** recorded only."]
    with open(base + ".md", "w") as f:
        f.write("\n".join(md) + "\n")
    rel = os.path.relpath(base, os.getcwd())
    print("Report: %s.md  (+ .json)" % (base if rel.startswith("..") else rel))
    return 1 if blocking else 0


def show(argv):
    if not argv or argv[0] not in gs.NODES:
        sys.exit("usage: l10.py show <node> [--json]   (nodes: %s)" % " ".join(gs.NODES))
    s = load_state()
    if not os.path.exists(os.path.join(EVDIR, argv[0] + ".json")):
        write_packs(s)
        save_state(s)
    p = read_pack(argv[0])
    if "--json" in argv:
        print(json.dumps(p, indent=1))
        return 0
    sy = p["system"]
    print("L10 pack %s  order %s  shipped %s  %s U%s" % (argv[0], p["order"], p["shipped"][:10], p["rack"], p["position"]))
    print("  system    %s  serial %s  BMC MAC %s  PXE MAC %s" % (sy["model"], sy["serial"], sy["bmc_mac"], sy["pxe_mac"]))
    print("  firmware  " + "  ".join("%s %s" % kv for kv in p["firmware"].items()))
    inv = p["inventory"]
    print("  inventory %d CPUs, %d DIMMs, %d GPUs, %d HCAs, %d PSUs, %d NVMe" % tuple(len(inv[k]) for k in ("cpus", "dimms", "gpus", "hcas", "psus", "nvme")))
    print("  %-11s %-20s %-7s %-6s %s" % ("test", "started", "hours", "result", "key values"))
    for t in p["tests"]:
        kv = ""
        if t["name"] == "gpu_burnin":
            kv = "max temp %d C, runs %d" % (max(g["max_temp_c"] for g in t["gpus"]), len(t["runs"]))
        elif t["name"] == "memtest":
            kv = "runs %d" % len(t["runs"])
        elif t["name"] == "dcgm_diag":
            kv = "level %d" % t["level"]
        elif t["name"] == "nccl_intra":
            kv = "busbw %.1f GB/s (vendor pass mark %d)" % (t["busbw_gbps"], t["vendor_pass_mark_gbps"])
        elif t["name"] == "pcie_link":
            kv = "widths " + ",".join("x%d" % g["width"] for g in t["gpus"])
        elif t["name"] == "psu":
            kv = "%d/6 OK" % sum(1 for x in t["psus"] if x["status"] == "OK")
        print("  %-11s %-20s %-7.1f %-6s %s" % (t["name"], t["start"], t["hours"], t["result"], kv))
    print("\nThe summary line hides details: read the raw pack with --json (runs, per-GPU values, GUIDs).")
    return 0


def main(argv):
    cmd = argv[0] if argv else "help"
    a = argv[1:]
    if cmd == "check":
        return check(a)
    if cmd == "show":
        return show(a)
    if cmd == "faults":
        for k, v in FAULTS.items():
            print("  %-16s L%d  %s" % (k, v["level"], v["title"]))
        return 0
    s = load_state()
    if cmd == "add":
        if not a:
            sys.exit("usage: l10.py add <type> [node]")
        f = add_fault(s, a[0], a[1] if len(a) > 1 else None)
        s["hidden"] = False
        save_state(s)
        write_packs(s)
        print("L10 evidence for %s now has: %s" % (f["node"], FAULTS[f["type"]]["title"]))
        return 0
    if cmd == "drill":
        lvl = int(a[0]) if a and a[0].isdigit() else 3
        count = int(a[1]) if len(a) > 1 and a[1].isdigit() else 3
        s = dict(load_state(), faults=[], ship=int(NOW - 12 * DAY))
        pool = [k for k, v in FAULTS.items() if v["level"] <= lvl]
        for t in random.sample(pool, min(count, len(pool))):
            add_fault(s, t)
        s["hidden"] = True
        save_state(s)
        write_packs(s)
        print("TICKET  The vendor's L10 evidence packs for the 8 XE9680s on PO-2026-0193 are in gpu/l10/. The servers")
        print("        arrive on site on Monday. Review every pack and send the vendor the list of what you won't accept.\n")
        print("Start:  ./lab.sh gpu l10 check, then ./lab.sh gpu l10 show <node> [--json] for the details.")
        print("        Decide each finding's category yourself before you read the report's suggestion.")
        print("Answer: ./lab.sh gpu l10 reveal    Reset: ./lab.sh gpu l10 clear")
        return 0
    if cmd == "reveal":
        if not s["faults"]:
            print("No problems injected: every pack is clean (only INFO: factory firmware).")
        D, I = sot_view()
        for f in s["faults"]:
            n, x = f["node"], f.get("x")
            got = exp = ""
            if f["type"] == "guid-mismatch":
                got = packs(s)[n]["inventory"]["hcas"][x]["guid"]
                exp = I[(n, "mlx5_%d" % x)]["guid"]
            if f["type"] == "bmc-mac":
                got, exp = fake_mac(n), I[(n, "idrac")]["mac"]
            if f["type"] == "serial-mismatch":
                exp = D[n]["serial"]
            print("- [%s] %s" % (f["type"], FAULTS[f["type"]]["answer"].format(node=n, x=x, got=got, exp=exp,
                                                                              rack=D[n]["rack"], pos=D[n]["position"])))
        return 0
    if cmd == "show-faults":
        for f in s["faults"]:
            print("  %-16s %s" % (f["type"], f["node"]))
        return 0
    if cmd == "clear":
        s = dict(faults=[], hidden=False, ship=int(NOW - 12 * DAY))
        save_state(s)
        write_packs(s)
        print("L10 evidence packs regenerated: clean (gpu/l10/*.json).")
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
