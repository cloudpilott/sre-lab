#!/usr/bin/env python3
"""bmc.py - simulated BMCs (Dell iDRAC style) for the 8 H100 nodes: Redfish/IPMI views, standard-settings audit and apply.

Every server arrives with factory BMC and BIOS settings. Before the OS is installed, the deployment engineer sets them
to the design standard (gpu/bmc-standard.json + BIOS/iDRAC firmware from gpu/locked-versions.json) over Redfish, and
audits them again before handover. BIOS changes don't take effect until a reboot: Redfish stages them in
Bios/Settings and creates a configuration job that runs during the next POST.

  get <node> [path]               a Redfish GET (what curl -sku root:*** https://<idrac>/redfish/v1/... returns)
  ipmi <node> [-I lanplus] <args> ipmitool: in-band from the OS (works always) or over the LAN (only if IPMI is on)
                                  sel list | chassis status | lan print | mc info
  audit [node...] [--no-files]    compare every node with the standard -> gpu/reports/bmc-audit-<stamp>.md/.json
  apply [node...] [--dry-run]     PATCH/POST what differs (BIOS changes become pending jobs until a reboot)
  reboot <node...> [--drained]    GracefulRestart: run pending jobs (drain the node first!)
  clear-jobs <node...>            delete the job queue and reset the iDRAC (after a failed job)
  set-password <node>             rotate the root password; reads it from stdin (Ansible passes it from Vault)
  factory [node...]               reset to factory settings (a new delivery: audit fails everywhere)
  faults | add <type> [node] | drill [level] | reveal | clear      drills, same workflow as the other simulators
State: gpu/bmc-state.json. Standard library only; Python 3.9.
"""
import copy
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

STATE = os.environ.get("BMC_STATE", os.path.join(HERE, "bmc-state.json"))
NOW = time.time()
SYS, MGR = "/redfish/v1/Systems/System.Embedded.1", "/redfish/v1/Managers/iDRAC.Embedded.1"
FACTORY = {
    "bios": {"BootMode": "Uefi", "SysProfile": "PerfPerWattOptimizedDapc", "ProcCStates": "Enabled", "LogicalProc": "Enabled",
             "ProcVirtualization": "Enabled", "SriovGlobalEnable": "Disabled", "MmioAbove4Gb": "Enabled", "AcPwrRcvry": "Last",
             "PxeDev1EnDis": "Disabled"},
    "boot": ["Disk.BOSS.1-1", "NIC.PxeDevice.1-1"],
    "manager": {"NTP.ProtocolEnabled": False, "NTP.NTPServers": [], "IPMI.ProtocolEnabled": False, "SSH.ProtocolEnabled": True,
                "Syslog.Server": "", "TimeZone": "UTC"},
    "subscription": None, "password_source": "factory-tag", "fw": {"bios": "2.5.2", "idrac": "7.10.90.00"},
}
GET_COST = 0.4          # modelled seconds per Redfish GET
FAULTS = {
    "boot-order": dict(level=1, title="Local disk first in the boot order",
        ticket="MAAS says the redeploy of {node} finished, but the node came back with its old OS and old hostname.",
        answer="{node}: Systems Boot.BootOrder starts with Disk.BOSS.1-1, not NIC.PxeDevice.1-1. MAAS power-cycles the node and "
               "expects it to PXE boot; it booted the old OS from disk instead. Usually after a BIOS reset or board swap. "
               "Fix: apply (PATCH Boot.BootOrder, pending job), reboot, redeploy from MAAS."),
    "ipmi-on": dict(level=1, title="IPMI over LAN enabled",
        ticket="The security team's scan of the out-of-band network flags UDP 623 open on {node}.",
        answer="{node}: NetworkProtocol IPMI.ProtocolEnabled is true. IPMI over LAN has well-known weaknesses (RAKP hash "
               "disclosure, cipher 0 on old firmware) and the standard says Redfish only. 'ipmi {node} -I lanplus chassis status' "
               "now works from the network, which it shouldn't. Fix: apply (takes effect at once, no reboot). In-band IPMI from the OS still works."),
    "cstates": dict(level=1, title="CPU C-states enabled",
        ticket="Since its motherboard was replaced, {node} shows the highest NCCL latency jitter in the cluster. The GPUs look fine.",
        answer="{node}: BIOS ProcCStates is Enabled (factory default came back with the new board). Cores going into deep C-states "
               "add wake-up latency to the CPU threads that feed the GPUs and drive NCCL's proxy: jitter in a synchronous job. "
               "Fix: apply (pending job) + reboot, then rerun the ATP. Add 'BMC audit' to the board-swap runbook."),
    "sysprofile": dict(level=2, title="Performance-per-watt system profile",
        ticket="HPL on {node} is a few percent below the others, and its CPU frequency graph moves around a lot.",
        answer="{node}: BIOS SysProfile is PerfPerWattOptimizedDapc (the factory default): the BIOS manages CPU power (DAPC) to save "
               "energy, which costs throughput and adds variance. Standard: PerfOptimized. Fix: apply + reboot, rerun HPL."),
    "sriov-off": dict(level=2, title="SR-IOV disabled in the BIOS",
        ticket="Tenant VMs on {node} get no InfiniBand virtual functions; the same VM template works on the other nodes.",
        answer="{node}: BIOS SriovGlobalEnable is Disabled, so the BIOS doesn't reserve PCIe resources for virtual functions and "
               "the ConnectX-7 can't create VFs for VMs. Fix: apply + reboot, then check 'lspci | grep Virtual' on the host."),
    "ntp-off": dict(level=2, title="BMC time not synced (NTP off)",
        ticket="The SEL on {node} says the PSU failed at 03:12, dmesg shows the Xid at 06:40. Ops can't line the events up.",
        answer="{node}: NetworkProtocol NTP.ProtocolEnabled is false and there are no NTP servers: the BMC clock has drifted, so "
               "SEL and Redfish event times don't match the OS. Correlating hardware events with job failures needs one clock. "
               "Fix: apply (immediate)."),
    "no-subscription": dict(level=2, title="No Redfish event subscription",
        ticket="A PSU on {node} failed last night and nobody was told. It was found the next morning in a walk-through.",
        answer="{node}: /redfish/v1/EventService/Subscriptions has no members, so the BMC sends hardware events (PSU, fan, "
               "temperature, memory) nowhere. Every node must push to the alert receiver (and syslog). Fix: apply (POST a "
               "subscription), then test it (SubmitTestEvent)."),
    "password": dict(level=2, title="Factory BMC password still in use",
        ticket="Audit question: has every BMC credential been rotated into the vault? Prove it for {node}.",
        answer="{node}: the root account still uses the password from the factory label (AccountService Accounts/2, "
               "Oem.Lab.PasswordSource = factory-tag). Anyone who saw the server's label has admin on the BMC. Fix: rotate "
               "into the vault (apply), never paste it into a ticket or a repo."),
    "power-policy": dict(level=3, title="AC power recovery set to Off",
        ticket="After last night's PDU maintenance every node came back except {node}, which stayed powered off.",
        answer="{node}: BIOS AcPwrRcvry is Off: after AC power returns the server stays off (standard: Last). 'ipmi {node} "
               "chassis status' shows 'Power Restore Policy: always-off' and the SEL shows the AC lost/restored events. "
               "Fix: apply + reboot (it's a BIOS attribute), then add the check to the post-maintenance checklist."),
    "mmio-off": dict(level=3, title="Memory-mapped I/O above 4 GB disabled",
        ticket="{node} had its BIOS reset to defaults by remote hands. Now it boots, but nvidia-smi says 'No devices were found'.",
        answer="{node}: BIOS MmioAbove4Gb is Disabled. Each H100 has a 128 GiB BAR1; without MMIO above 4 GB the BIOS can't "
               "map them, so the GPUs don't come up (dmesg: 'BAR 1: no space'). Fix: apply + reboot. Any 'reset BIOS to "
               "defaults' must be followed by a full BMC audit."),
    "bios-fw": dict(level=3, title="BIOS firmware older than the build standard",
        ticket="{node} came back from a motherboard replacement. The ATP compliance check hasn't run yet.",
        answer="{node}: UpdateService FirmwareInventory shows BIOS 2.5.2; locked is 2.7.4. The replacement board shipped with "
               "older firmware. Fix: apply (SimpleUpdate with the locked BIOS image, staged) + reboot, then audit and ATP."),
    "pending-job": dict(level=3, title="Setting changed but never applied (pending job)",
        ticket="Someone 'fixed' SR-IOV on {node} last week, but tenant VMs still get no virtual functions there.",
        answer="{node}: Bios Attributes still say SriovGlobalEnable Disabled, but Bios/Settings holds Enabled and the job "
               "queue has a scheduled config job: the change was staged and the node was never rebooted. Redfish shows "
               "both: always read Bios (current) and Bios/Settings (pending). Fix: drain, reboot, audit."),
    "job-fails": dict(level=3, title="BIOS configuration job fails during POST",
        ticket="The BMC rollout stopped at {node}: apply and reboot ran, but the audit still fails there.",
        answer="{node}: Managers/iDRAC.Embedded.1/Jobs shows the BIOSConfiguration job as Failed, so the staged settings were "
               "never written and Bios still holds the old values. Re-running apply only queues another job behind the failed "
               "one. Fix: clear the job queue and reset the iDRAC (./lab.sh gpu bmc clear-jobs {node}), then apply, reboot, audit. "
               "If it fails again, open a vendor case with the Lifecycle log. The rollout stopping here is the point: "
               "max_fail_percentage 0 kept the other nodes untouched."),
}


def load_std():
    with open(os.path.join(HERE, "bmc-standard.json")) as f:
        S = json.load(f)
    with open(os.path.join(HERE, "locked-versions.json")) as f:
        L = json.load(f)
    S["fw"] = {"bios": L["bios"], "idrac": L["idrac"]}
    return S


def compliant_node():
    S = load_std()
    return {"bios": dict(S["bios"]), "boot": [S["boot_order_first"], "Disk.BOSS.1-1"], "manager": copy.deepcopy(S["manager"]),
            "subscription": S["event_subscription"], "password_source": S["accounts"]["password_source"], "fw": dict(S["fw"]),
            "pending": {}, "pending_boot": None, "pending_fw": None, "jobs": [], "sel": []}


def factory_node():
    n = copy.deepcopy(FACTORY)
    n.update(pending={}, pending_boot=None, pending_fw=None, jobs=[], sel=[])
    return n


def load_state():
    try:
        with open(STATE) as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    s.setdefault("nodes", {})
    for n in gs.NODES:
        s["nodes"].setdefault(n, compliant_node())
    s.setdefault("faults", [])
    s.setdefault("hidden", False)
    s.setdefault("next_job", 100)
    return s


def save_state(s):
    with open(STATE, "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)
        f.write("\n")


def netbox():
    sot = nb.load_sot(nb.load_state())
    D, I, _ = nb.idx(sot)
    ips = {(a["device"], a["interface"]): a["address"].split("/")[0] for a in sot["ip_addresses"]}
    return D, I, ips


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(t))


# ---------------------------------------------------------------------------------------------
# Redfish and IPMI views
# ---------------------------------------------------------------------------------------------
def redfish(s, node, path):
    b = s["nodes"][node]
    D, I, ips = netbox()
    d = D[node]
    path = path.rstrip("/") or "/redfish/v1"
    if path == "/redfish/v1":
        return {"@odata.id": "/redfish/v1", "RedfishVersion": "1.20.1", "Product": "Integrated Dell Remote Access Controller",
                "Systems": {"@odata.id": "/redfish/v1/Systems"}, "Managers": {"@odata.id": "/redfish/v1/Managers"},
                "UpdateService": {"@odata.id": "/redfish/v1/UpdateService"}, "EventService": {"@odata.id": "/redfish/v1/EventService"},
                "AccountService": {"@odata.id": "/redfish/v1/AccountService"},
                "_lab_paths": [SYS, SYS + "/Bios", SYS + "/Bios/Settings", MGR, MGR + "/NetworkProtocol", MGR + "/Attributes",
                               MGR + "/Jobs", "/redfish/v1/EventService/Subscriptions", "/redfish/v1/AccountService/Accounts/2",
                               "/redfish/v1/UpdateService/FirmwareInventory"]}
    if path == SYS:
        return {"@odata.id": SYS, "Id": "System.Embedded.1", "Manufacturer": "Dell Inc.", "Model": d["device_type"],
                "SerialNumber": d["serial"], "HostName": node, "PowerState": b.get("power", "On"), "BiosVersion": b["fw"]["bios"],
                "Boot": {"BootOrder": b["boot"], "BootSourceOverrideEnabled": "Disabled", "BootSourceOverrideTarget": "None"},
                "ProcessorSummary": {"Count": 2, "Model": "Intel(R) Xeon(R) Platinum 8480+"},
                "MemorySummary": {"TotalSystemMemoryGiB": 2048}, "Status": {"Health": "OK", "State": "Enabled"},
                "Bios": {"@odata.id": SYS + "/Bios"}}
    if path == SYS + "/Bios":
        attrs = dict(b["bios"], MemTest="Disabled", ProcTurboMode="Enabled", EmbSata="Off", SerialComm="OnConRedirAuto")
        return {"@odata.id": path, "Id": "Bios", "AttributeRegistry": "BiosAttributeRegistry.v1_0_3",
                "Attributes": dict(sorted(attrs.items())), "@Redfish.Settings": {"SettingsObject": {"@odata.id": path + "/Settings"}}}
    if path == SYS + "/Bios/Settings":
        return {"@odata.id": path, "Id": "Settings", "Attributes": b["pending"],
                "_lab_note": "staged values: applied by the scheduled config job at the next reboot" if b["pending"] else "nothing staged"}
    if path == MGR:
        return {"@odata.id": MGR, "Id": "iDRAC.Embedded.1", "Model": "16G Monolithic", "FirmwareVersion": b["fw"]["idrac"],
                "DateTime": iso(NOW if b["manager"]["NTP.ProtocolEnabled"] else NOW - 11520), "DateTimeLocalOffset": "+00:00",
                "Status": {"Health": "OK"}}
    if path == MGR + "/NetworkProtocol":
        m = b["manager"]
        return {"@odata.id": path, "HostName": "%s-idrac" % node, "FQDN": "%s-idrac.dc1.lab" % node,
                "NTP": {"ProtocolEnabled": m["NTP.ProtocolEnabled"], "NTPServers": m["NTP.NTPServers"]},
                "IPMI": {"ProtocolEnabled": m["IPMI.ProtocolEnabled"], "Port": 623},
                "SSH": {"ProtocolEnabled": m["SSH.ProtocolEnabled"], "Port": 22}, "HTTPS": {"ProtocolEnabled": True, "Port": 443},
                "SNMP": {"ProtocolEnabled": False, "Port": 161}}
    if path == MGR + "/Attributes":
        m = b["manager"]
        return {"@odata.id": path, "Attributes": {"SysLog.1.Server1": m["Syslog.Server"],
                                                 "SysLog.1.SysLogEnable": "Enabled" if m["Syslog.Server"] else "Disabled",
                                                 "Time.1.Timezone": m["TimeZone"], "IPv4.1.Address": ips.get((node, "idrac"), ""),
                                                 "NIC.1.MACAddress": I[(node, "idrac")]["mac"]}}
    if path == MGR + "/Jobs":
        return {"@odata.id": path, "Members@odata.count": len(b["jobs"]),
                "Members": [{"Id": j["id"], "JobType": j["type"], "JobState": j.get("state", "Scheduled"),
                             "Message": j.get("message", "Task successfully scheduled."),
                             "TargetSettingsURI": j.get("target")} for j in b["jobs"]]}
    if path == "/redfish/v1/EventService/Subscriptions":
        mem = [{"@odata.id": "/redfish/v1/EventService/Subscriptions/c7a1", "Destination": b["subscription"],
                "Protocol": "Redfish", "EventFormatType": "Event", "Context": "dc1-hw-alerts"}] if b["subscription"] else []
        return {"@odata.id": path, "Members@odata.count": len(mem), "Members": mem}
    if path == "/redfish/v1/AccountService/Accounts/2":
        return {"@odata.id": path, "Id": "2", "UserName": "root", "Enabled": True, "RoleId": "Administrator", "Locked": False,
                "Password": None, "Oem": {"Lab": {"PasswordSource": b["password_source"],
                                                   "_note": "lab-only field: where the current password came from"}}}
    if path == "/redfish/v1/UpdateService/FirmwareInventory":
        return {"@odata.id": path, "Members": [
            {"Id": "Installed-159-%s" % b["fw"]["bios"], "Name": "BIOS", "Version": b["fw"]["bios"], "Updateable": True},
            {"Id": "Installed-25227-%s" % b["fw"]["idrac"], "Name": "Integrated Dell Remote Access Controller",
             "Version": b["fw"]["idrac"], "Updateable": True}]
            + ([{"Id": "Previous-159-%s" % b["pending_fw"], "Name": "BIOS (staged)", "Version": b["pending_fw"]}] if b["pending_fw"] else [])}
    return {"error": {"code": "Base.1.12.ResourceNotFound", "message": "The requested resource %s was not found." % path}}


def ipmi(s, node, args):
    b = s["nodes"][node]
    D, I, ips = netbox()
    lan = "-I" in args and "lanplus" in args
    args = [a for a in args if a not in ("-I", "lanplus") and not a.startswith("-H") and not a.startswith("-U") and not a.startswith("-P")]
    if lan and not b["manager"]["IPMI.ProtocolEnabled"]:
        return ("Error: Unable to establish IPMI v2 / RMCP+ session\n"
                "(IPMI over LAN is disabled on this BMC: use Redfish, or ipmitool in-band from the host OS)\n")
    cmd = " ".join(args)
    if cmd.startswith("chassis status"):
        pol = {"Last": "previous", "On": "always-on", "Off": "always-off"}[b["bios"]["AcPwrRcvry"]]
        return ("System Power         : %s\n" % b.get("power", "On").lower() + "Power Overload       : false\nPower Interlock      : inactive\nMain Power Fault     : false\n"
                "Power Control Fault  : false\nPower Restore Policy : %s\nLast Power Event     : %s\nChassis Intrusion    : inactive\n"
                "Drive Fault          : false\nCooling/Fan Fault    : false\n" % (pol, "ac-failed" if b["sel"] else ""))
    if cmd.startswith("sel list"):
        base = ["   1 | %s | Event Logging Disabled SEL | Log area reset/cleared | Asserted" % time.strftime("%m/%d/%Y | %H:%M:%S", time.gmtime(gs.T0))]
        return "\n".join(base + ["%4d | %s" % (i + 2, e) for i, e in enumerate(b["sel"])]) + "\n"
    if cmd.startswith("lan print"):
        return ("Set in Progress         : Set Complete\nIP Address Source       : Static Address\nIP Address              : %s\n"
                "Subnet Mask             : 255.255.255.0\nMAC Address             : %s\nDefault Gateway IP      : 172.16.10.1\n"
                "Cipher Suite Priv Max   : Xaaaaaaaaaaaaaa\n" % (ips.get((node, "idrac"), "?"), I[(node, "idrac")]["mac"]))
    if cmd.startswith("mc info"):
        return ("Device ID                 : 32\nFirmware Revision         : %s\nIPMI Version              : 2.0\n"
                "Manufacturer Name         : DELL Inc\nProduct Name              : iDRAC\n" % ".".join(b["fw"]["idrac"].split(".")[:2]))
    return "usage: ipmi <node> [-I lanplus] sel list | chassis status | lan print | mc info\n"


# ---------------------------------------------------------------------------------------------
# Audit and apply
# ---------------------------------------------------------------------------------------------
def checks(s, node, S):
    """[(check, expected, actual, fix-kind)] for every setting; fix-kind says how apply fixes it."""
    b = s["nodes"][node]
    out = []
    for k, v in S["bios"].items():
        out.append(("BIOS %s" % k, v, b["bios"].get(k), "bios"))
    out.append(("Boot order first", S["boot_order_first"], b["boot"][0], "boot"))
    for k, v in S["manager"].items():
        out.append(("iDRAC %s" % k, v, b["manager"].get(k), "manager"))
    out.append(("Event subscription", S["event_subscription"], b["subscription"], "subscription"))
    out.append(("Root password source", S["accounts"]["password_source"], b["password_source"], "password"))
    out.append(("BIOS firmware", S["fw"]["bios"], b["fw"]["bios"], "fw-bios"))
    out.append(("iDRAC firmware", S["fw"]["idrac"], b["fw"]["idrac"], "fw-idrac"))
    out.append(("Config jobs queued or failed", 0, len(b["jobs"]), "reboot"))
    return out


def fmtv(v):
    if isinstance(v, list):
        return ",".join(v) or "(none)"
    if v is None or v == "":
        return "(none)"
    return str(v).lower() if isinstance(v, bool) else str(v)


def audit(argv):
    nofiles = "--no-files" in argv
    nodes = [a for a in argv if a in gs.NODES] or list(gs.NODES)
    S, s = load_std(), load_state()
    res = {n: checks(s, n, S) for n in nodes}
    bad = {n: [c for c in res[n] if c[1] != c[2]] for n in nodes}
    gets = 9
    print("BMC audit: %s   (standard: gpu/bmc-standard.json + locked firmware)\n" % " ".join(nodes))
    print("%-9s %-8s %s" % ("node", "result", "deviations"))
    for n in nodes:
        print("%-9s %-8s %s" % (n, "ok" if not bad[n] else "FAIL", "; ".join("%s=%s" % (c[0], fmtv(c[2])) for c in bad[n])[:110] or "-"))
    nbad = sum(1 for n in nodes if bad[n])
    print("\nResult: %d/%d nodes match the standard. %d Redfish GETs per node, modelled %.0f s (nodes in parallel)." % (
        len(nodes) - nbad, len(nodes), gets, gets * GET_COST))
    if nbad:
        print("Fix: ./lab.sh gpu bmc apply %s --dry-run   (review the requests), then without --dry-run, then reboot the nodes "
              "that get pending jobs." % " ".join(n for n in nodes if bad[n]))
    if nofiles:
        return 1 if nbad else 0
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(NOW))
    outdir = os.path.join(HERE, "reports")
    os.makedirs(outdir, exist_ok=True)
    base = os.path.join(outdir, "bmc-audit-%s" % stamp)
    with open(base + ".json", "w") as f:
        json.dump(dict(generated=stamp, nodes=nodes, results={n: [dict(check=c[0], expected=c[1], actual=c[2], ok=c[1] == c[2])
                                                                   for c in res[n]] for n in nodes}), f, indent=2)
    md = ["# BMC audit: %s" % ", ".join(nodes), "",
          "Generated %s by `gpu/bmc.py` over Redfish (simulated iDRACs). Standard: `gpu/bmc-standard.json`, firmware from "
          "`gpu/locked-versions.json`." % time.strftime("%Y-%m-%d %H:%M", time.localtime(NOW)), "",
          "**%d of %d nodes match the standard.**" % (len(nodes) - nbad, len(nodes)), "",
          "| Check | Standard | " + " | ".join(nodes) + " |", "|---|---" + "|---" * len(nodes) + "|"]
    for i, c in enumerate(res[nodes[0]]):
        md.append("| %s | %s | " % (c[0], fmtv(c[1])) + " | ".join(
            ("✅" if res[n][i][1] == res[n][i][2] else "❌ " + fmtv(res[n][i][2])) for n in nodes) + " |")
    with open(base + ".md", "w") as f:
        f.write("\n".join(md) + "\n")
    rel = os.path.relpath(base, os.getcwd())
    print("Report: %s.md  (+ .json)" % (base if rel.startswith("..") else rel))
    return 1 if nbad else 0


def job(s, b, kind, target=None):
    jid = "JID_%d%06d" % (int(NOW) % 1000, s["next_job"])
    s["next_job"] += 1
    if not any(j["type"] == kind and j.get("state", "Scheduled") == "Scheduled" for j in b["jobs"]):
        b["jobs"].append(dict(id=jid, type=kind, target=target))
    return jid


def apply(argv):
    dry = "--dry-run" in argv
    nodes = [a for a in argv if a in gs.NODES] or list(gs.NODES)
    S, s = load_std(), load_state()
    D, I, ips = netbox()
    total_reboot = []
    for n in nodes:
        b = s["nodes"][n]
        host = "https://%s" % ips.get((n, "idrac"), n + "-idrac")
        todo = [c for c in checks(s, n, S) if c[1] != c[2] and c[3] != "reboot"]
        bios = {c[0][5:]: c[1] for c in todo if c[3] == "bios" and b["pending"].get(c[0][5:]) != c[1]}
        reqs = []
        if bios:
            reqs.append(("PATCH", SYS + "/Bios/Settings", {"Attributes": bios}))
            reqs.append(("POST", MGR + "/Jobs", {"TargetSettingsURI": SYS + "/Bios/Settings"}))
        if any(c[3] == "boot" for c in todo) and b["pending_boot"] is None:
            reqs.append(("PATCH", SYS, {"Boot": {"BootOrder": [S["boot_order_first"]] + [x for x in b["boot"] if x != S["boot_order_first"]]}}))
        mgr = {c[0][6:]: c[1] for c in todo if c[3] == "manager"}
        np = {}
        for k, v in mgr.items():
            grp, key = k.split(".", 1) if "." in k else (k, None)
            if grp in ("NTP", "IPMI", "SSH"):
                np.setdefault(grp, {})[key] = v
        if np:
            reqs.append(("PATCH", MGR + "/NetworkProtocol", np))
        attrs = {}
        if "Syslog.Server" in mgr:
            attrs.update({"SysLog.1.Server1": mgr["Syslog.Server"], "SysLog.1.SysLogEnable": "Enabled"})
        if "TimeZone" in mgr:
            attrs["Time.1.Timezone"] = mgr["TimeZone"]
        if attrs:
            reqs.append(("PATCH", MGR + "/Attributes", {"Attributes": attrs}))
        if any(c[3] == "subscription" for c in todo):
            reqs.append(("POST", "/redfish/v1/EventService/Subscriptions",
                         {"Destination": S["event_subscription"], "Protocol": "Redfish", "EventFormatType": "Event", "Context": "dc1-hw-alerts"}))
        if any(c[3] == "password" for c in todo):
            reqs.append(("PATCH", "/redfish/v1/AccountService/Accounts/2", {"Password": "<from vault: secret/bmc/%s/root>" % n}))
        if any(c[3] == "fw-bios" for c in todo) and b["pending_fw"] != S["fw"]["bios"]:
            reqs.append(("POST", "/redfish/v1/UpdateService/Actions/UpdateService.SimpleUpdate",
                         {"ImageURI": "http://repo.dc1.lab/firmware/BIOS_XE9680_%s.EXE" % S["fw"]["bios"], "@Redfish.OperationApplyTime": "OnReset"}))
        if any(c[3] == "fw-idrac" for c in todo):
            reqs.append(("POST", "/redfish/v1/UpdateService/Actions/UpdateService.SimpleUpdate",
                         {"ImageURI": "http://repo.dc1.lab/firmware/iDRAC_%s.d9" % S["fw"]["idrac"], "@Redfish.OperationApplyTime": "Immediate"}))
        print("== %s (%s)%s" % (n, host, "  already matches the standard" if not reqs and not b["jobs"] else ""))
        for m, p, body in reqs:
            print("  %-5s %s%s\n        %s" % (m, host, p, json.dumps(body)))
        if dry:
            continue
        for c in todo:
            k = c[3]
            if k == "bios":
                b["pending"][c[0][5:]] = c[1]
                job(s, b, "BIOSConfiguration", SYS + "/Bios/Settings")
            elif k == "boot":
                b["pending_boot"] = [S["boot_order_first"]] + [x for x in b["boot"] if x != S["boot_order_first"]]
                job(s, b, "BIOSConfiguration", SYS + "/Bios/Settings")
            elif k == "manager":
                b["manager"][c[0][6:]] = c[1]
            elif k == "subscription":
                b["subscription"] = S["event_subscription"]
            elif k == "password":
                b["password_source"] = "vault"
            elif k == "fw-bios":
                b["pending_fw"] = S["fw"]["bios"]
                job(s, b, "FirmwareUpdate")
            elif k == "fw-idrac":
                b["fw"]["idrac"] = S["fw"]["idrac"]
        if b["jobs"]:
            total_reboot.append(n)
            print("  -> %d job(s) scheduled: %s. They run at the next reboot." % (len(b["jobs"]), ", ".join(j["id"] for j in b["jobs"])))
        if any(c[3] == "fw-idrac" for c in todo):
            print("  -> iDRAC firmware updated; the BMC restarted (~4 min without Redfish). The host kept running.")
    if dry:
        print("\n(dry run: nothing sent. These are the requests a reviewer approves before they run on site.)")
        return 0
    save_state(s)
    if total_reboot:
        print("\nReboot needed: %s. Drain first (kubectl drain / scontrol update state=drain), then: ./lab.sh gpu bmc reboot %s"
              % (" ".join(total_reboot), " ".join(total_reboot)))
    return 0


def reboot(argv):
    nodes = [a for a in argv if a in gs.NODES]
    if not nodes:
        sys.exit("usage: bmc.py reboot <node...>")
    s = load_state()
    gst = gs.load_state()
    for n in nodes:
        b = s["nodes"][n]
        if gs.pod_of(gst, n) and "--drained" not in argv:
            print("WARNING %s: llm-train pod %s is running on it. In real life: drain it first. (Rebooting anyway in the lab.)"
                  % (n, gs.pod_of(gst, n)))
        print("POST https://%s-idrac%s/Actions/ComputerSystem.Reset {\"ResetType\": \"GracefulRestart\"}" % (n, SYS))
        flash = any(j["type"] == "FirmwareUpdate" for j in b["jobs"])
        if b.get("job_fail"):
            for j in b["jobs"]:
                j.update(state="Failed", message="Unable to apply the BIOS settings (simulated Lifecycle Controller error)")
                print("  %s %s: Failed" % (j["id"], j["type"]))
            b["power"] = "On"
            print("  %s back up with the OLD settings: the job failed in POST. Check %s/Jobs." % (n, MGR))
            continue
        for j in b["jobs"]:
            print("  %s %s: Completed (runs in POST)" % (j["id"], j["type"]))
        b["bios"].update(b["pending"])
        if b["pending_boot"]:
            b["boot"] = b["pending_boot"]
        if b["pending_fw"]:
            b["fw"]["bios"] = b["pending_fw"]
        b.update(pending={}, pending_boot=None, pending_fw=None, jobs=[], power="On")
        print("  %s back up. Modelled time: ~%d min (POST with 2 TB RAM and 8 GPUs%s)." % (n, 9 if flash else 6, ", plus BIOS flash" if flash else ""))
    save_state(s)
    return 0


# ---------------------------------------------------------------------------------------------
# Faults
# ---------------------------------------------------------------------------------------------
def add_fault(s, t, node=None):
    if t not in FAULTS:
        sys.exit("unknown type %s (see: faults)" % t)
    node = node or random.choice(gs.NODES)
    b = s["nodes"][node]
    if t == "boot-order":
        b["boot"] = ["Disk.BOSS.1-1", "NIC.PxeDevice.1-1"]
    elif t == "ipmi-on":
        b["manager"]["IPMI.ProtocolEnabled"] = True
    elif t == "cstates":
        b["bios"].update(ProcCStates="Enabled")
    elif t == "sysprofile":
        b["bios"]["SysProfile"] = "PerfPerWattOptimizedDapc"
    elif t == "sriov-off":
        b["bios"]["SriovGlobalEnable"] = "Disabled"
    elif t == "ntp-off":
        b["manager"].update({"NTP.ProtocolEnabled": False, "NTP.NTPServers": []})
    elif t == "no-subscription":
        b["subscription"] = None
    elif t == "password":
        b["password_source"] = "factory-tag"
    elif t == "power-policy":
        b["bios"]["AcPwrRcvry"] = "Off"
        b["power"] = "Off"
        ts = time.strftime("%m/%d/%Y | %H:%M:%S", time.gmtime(NOW - 9 * 3600))
        ts2 = time.strftime("%m/%d/%Y | %H:%M:%S", time.gmtime(NOW - 8 * 3600))
        b["sel"] = ["%s | Power Unit #0x2c | AC lost | Asserted" % ts, "%s | Power Supply #0x62 | Power Supply AC lost | Asserted" % ts,
                    "%s | Power Supply #0x62 | Power Supply AC lost | Deasserted" % ts2,
                    "%s | System ACPI Power State #0x1d | S5/G2: soft-off | Asserted" % ts2]
    elif t == "mmio-off":
        b["bios"]["MmioAbove4Gb"] = "Disabled"
    elif t == "bios-fw":
        b["fw"]["bios"] = FACTORY["fw"]["bios"]
    elif t == "job-fails":
        b["bios"]["ProcCStates"] = "Enabled"
        b["job_fail"] = True
    elif t == "pending-job":
        b["bios"]["SriovGlobalEnable"] = "Disabled"
        b["pending"]["SriovGlobalEnable"] = "Enabled"
        job(s, b, "BIOSConfiguration", SYS + "/Bios/Settings")
    s["faults"] = [f for f in s["faults"] if not (f["node"] == node and f["type"] == t)] + [dict(type=t, node=node)]
    return node


def main(argv):
    cmd = argv[0] if argv else "help"
    a = argv[1:]
    if cmd == "audit":
        return audit(a)
    if cmd == "apply":
        return apply(a)
    if cmd == "reboot":
        return reboot(a)
    if cmd == "faults":
        for k, v in FAULTS.items():
            print("  %-16s L%d  %s" % (k, v["level"], v["title"]))
        return 0
    s = load_state()
    if cmd == "get":
        if not a or a[0] not in gs.NODES:
            sys.exit("usage: bmc.py get <node> [/redfish/v1/...]")
        print(json.dumps(redfish(s, a[0], a[1] if len(a) > 1 else "/redfish/v1"), indent=2))
        return 0
    if cmd == "ipmi":
        if not a or a[0] not in gs.NODES:
            sys.exit("usage: bmc.py ipmi <node> [-I lanplus] sel list|chassis status|lan print|mc info")
        sys.stdout.write(ipmi(s, a[0], " ".join(a[1:]).split()))
        return 0
    if cmd == "set-password":
        if not a or a[0] not in gs.NODES:
            sys.exit("usage: echo <password> | bmc.py set-password <node>   (reads stdin, never prints it)")
        pw = sys.stdin.readline().rstrip("\n")
        if len(pw) < 16:
            sys.exit("refused: the password must come from the vault and be at least 16 characters")
        b = s["nodes"][a[0]]
        b["password_source"] = "vault"
        b["password_rotated"] = int(NOW)
        save_state(s)
        print("PATCH https://%s-idrac/redfish/v1/AccountService/Accounts/2 {\"Password\": \"<redacted>\"}  -> 200 OK" % a[0])
        return 0
    if cmd == "clear-jobs":
        for n in [x for x in a if x in gs.NODES]:
            b = s["nodes"][n]
            print("POST https://%s-idrac%s/Oem/Dell/DellJobService/Actions/DellJobService.DeleteJobQueue {\"JobID\": \"JID_CLEARALL\"}" % (n, MGR))
            b.update(jobs=[], pending={}, pending_boot=None, pending_fw=None, job_fail=False)
            print("  %s: job queue cleared, iDRAC reset. Staged settings dropped: run apply again." % n)
        save_state(s)
        return 0
    if cmd == "factory":
        for n in [x for x in a if x in gs.NODES] or gs.NODES:
            s["nodes"][n] = factory_node()
        s["faults"] = []
        save_state(s)
        print("BMCs reset to factory settings: this is what a new delivery looks like. Next: ./lab.sh gpu bmc audit")
        return 0
    if cmd == "add":
        if not a:
            sys.exit("usage: bmc.py add <type> [node]")
        n = add_fault(s, a[0], a[1] if len(a) > 1 else None)
        s["hidden"] = False
        save_state(s)
        print("BMC on %s now has: %s" % (n, FAULTS[a[0]]["title"]))
        return 0
    if cmd == "drill":
        lvl = int(a[0]) if a and a[0].isdigit() else 3
        s = dict(s, nodes={n: compliant_node() for n in gs.NODES}, faults=[])
        t = random.choice([k for k, v in FAULTS.items() if v["level"] <= lvl])
        n = add_fault(s, t)
        s["hidden"] = True
        save_state(s)
        print("TICKET  " + FAULTS[t]["ticket"].format(node=n) + "\n")
        print("Investigate over Redfish first (./lab.sh gpu bmc get %s [path]; ipmi %s ...). Use the audit to confirm, not to start." % (n, n))
        print("Answer: ./lab.sh gpu bmc reveal    Reset: ./lab.sh gpu bmc clear")
        return 0
    if cmd == "reveal":
        if not s["faults"]:
            print("No drill faults injected.")
        for f in s["faults"]:
            print("- [%s] %s" % (f["type"], FAULTS[f["type"]]["answer"].format(node=f["node"])))
        return 0
    if cmd == "clear":
        save_state(dict(nodes={n: compliant_node() for n in gs.NODES}, faults=[], hidden=False, next_job=s["next_job"]))
        print("All 8 BMCs match the standard.")
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    # One state file stands in for 8 separate BMCs. Ansible runs a batch of nodes in parallel, so serialise
    # the read-modify-write of that file (a real fleet has no such lock: each BMC is its own box).
    import fcntl
    with open(STATE + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sys.exit(main(sys.argv[1:]))
