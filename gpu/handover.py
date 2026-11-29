#!/usr/bin/env python3
"""handover.py - customer acceptance report: the document the customer signs before billing starts.

The internal ATP (gpu/atp.py) answers "is every node healthy and to spec?" for the engineers. This report
answers the customer's question, "did I get what I ordered?", and only goes out when every handover gate passes:

  1. ATP: every contracted node passes, and the results meet the contract SLA (gpu/contracts/<customer>.json)
  2. Build standard: locked versions on every node (part of the ATP)
  3. Source of truth: NetBox data validates, cabling matches what the devices see (netbox/sot.py)
  4. Tenant isolation: every node is assigned to the customer's tenant in NetBox, and the V-Net + IB partition
     for that tenant have been applied (./lab.sh netbox apply)
  5. Scheduler: every node is idle in Slurm, no drains (for a Slurm service)

  python3 gpu/handover.py [gpu/contracts/acme-ai.json] [--atp gpu/reports/atp-<stamp>.json] [--out DIR]
Without --atp it runs a fresh ATP first. Output: gpu/reports/acceptance-<tenant>-<stamp>.md and .html (print the
HTML to PDF for signature). Exit code 0 = ready to send, 1 = not ready (the report is marked DRAFT).
Standard library only; Python 3.9.
"""
import html
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [HERE, os.path.join(ROOT, "netbox"), os.path.join(ROOT, "slurm")]
import gpusim as gs   # noqa: E402
import sot as nb      # noqa: E402
import slurmsim as ss  # noqa: E402

NOW = time.time()


def num(text, rx=r"([\d.]+)"):
    m = re.search(rx, text or "")
    return float(m.group(1)) if m else None


def run_atp(nodes, outdir):
    cmd = [sys.executable, os.path.join(HERE, "atp.py"), "--out", outdir] + nodes
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    m = re.search(r"Report: (\S+)\.md", p.stdout)
    if not m:
        sys.exit("ATP run failed:\n" + p.stdout)
    path = m.group(1) if os.path.isabs(m.group(1)) else os.path.join(os.getcwd(), m.group(1))
    return path + ".json"


def gate(name, ok, detail):
    return dict(name=name, ok=bool(ok), detail=detail)


def main(argv):
    contract_path = next((a for a in argv if a.endswith(".json") and "contracts" in a), os.path.join(HERE, "contracts", "acme-ai.json"))
    outdir = argv[argv.index("--out") + 1] if "--out" in argv else os.path.join(HERE, "reports")
    C = {k: v for k, v in json.load(open(contract_path)).items() if not k.startswith("_")}
    sla = C["sla"]
    nodes = ss.expand(C["nodes"])
    atp_path = argv[argv.index("--atp") + 1] if "--atp" in argv else None
    if not atp_path:
        print("running the ATP on %s ..." % C["nodes"])
        atp_path = run_atp(nodes, outdir)
    A = json.load(open(atp_path))
    missing = [n for n in nodes if n not in A["results"]]
    if missing:
        sys.exit("ATP report %s doesn't cover %s" % (atp_path, " ".join(missing)))

    # ---------------- per-node results against the contract ----------------
    rows, node_ok = [], {}
    for n in nodes:
        r = A["results"][n]
        atp_pass = all(v["status"] == "PASS" for v in r.values())
        nccl = num(r["nccl"]["value"])
        hpl = num(r["hpl"]["value"])
        gds = [num(l, r"GPUD ([\d.]+)") for _, lines in r["gds"]["evidence"][:1] for l in lines]
        gds_min = min([g for g in gds if g is not None] or [0])
        gpus = num(r["inventory"]["value"]) if r["inventory"]["status"] == "PASS" else None
        checks = {
            "gpus": (gpus or 0) >= sla["gpus_per_node"],
            "nccl": (nccl or 0) >= sla["nccl_node_busbw_gbps_min"],
            "hpl": (hpl or 0) >= sla["hpl_tflops_per_node_min"],
            "gds": gds_min >= sla["gds_read_gibs_per_gpu_min"],
        }
        node_ok[n] = atp_pass and all(checks.values())
        rows.append(dict(node=n, atp=atp_pass, nccl=nccl, hpl=hpl, gds=gds_min, gpus=gpus, checks=checks,
                         version_ok=r["versions"]["status"] == "PASS", dcgm=r["dcgm"]["status"],
                         finding=next((d["finding"] for d in A["defects"] if d["node"] == n and d["role"] == "root cause"), "")))
    cl = A.get("cluster") or {}
    cl_bw = num(cl.get("value")) if cl.get("status") == "PASS" else None
    cl_ok = cl_bw is not None and cl_bw >= sla["nccl_cluster_busbw_gbps_min"]

    # ---------------- handover gates ----------------
    st = nb.load_state()
    sot = nb.load_sot(st)
    errs, _ = nb.validate(sot)
    cab_rows, cab_bad = nb.cabling(sot, st)
    cab_bad_rows = [r for r in cab_rows if r[0] in nodes and r[4] != "ok"]
    D, I, peer = nb.idx(sot)
    tenant = next((t for t in sot["tenants"] if t["slug"] == C["tenant"]), None)
    not_assigned = [n for n in nodes if D.get(n, {}).get("tenant") != C["tenant"]]
    applied = st.get("applied") or {}
    want = nb.intent(sot)
    pending = [k for k in want if applied.get(k) != want[k]]
    gates = [
        gate("ATP: every node passes", all(r["atp"] for r in rows),
             "%d/%d nodes pass the internal ATP (%s)" % (sum(r["atp"] for r in rows), len(rows), os.path.basename(atp_path))),
        gate("Contract SLA met", all(node_ok.values()) and cl_ok,
             "per-node SLA %d/%d, cluster NCCL %s" % (sum(node_ok.values()), len(nodes),
                                                      "%.0f GB/s" % cl_bw if cl_bw else cl.get("status", "not run"))),
        gate("Build standard (locked versions)", all(r["version_ok"] for r in rows),
             "driver %s, Fabric Manager %s, HCA FW %s, BIOS %s" % (A["locked"]["driver"], A["locked"]["fabricmanager"],
                                                                  A["locked"]["hca_fw"], A["locked"]["bios"])),
        gate("NetBox data valid", not errs, "no errors" if not errs else "; ".join(errs[:2])),
        gate("Cabling matches NetBox", not cab_bad_rows,
             "%d interfaces checked" % len([r for r in cab_rows if r[0] in nodes]) if not cab_bad_rows
             else "; ".join("%s %s: %s" % (r[0], r[1], r[5]) for r in cab_bad_rows[:3])),
        gate("Tenant assignment", tenant and not not_assigned,
             "all nodes in tenant %s" % C["tenant"] if not not_assigned else "not in tenant %s: %s" % (C["tenant"], ss.compress(not_assigned))),
        gate("Tenant network applied (V-Net + IB partition)", not pending and tenant,
             "pkey %s, VNI %s applied" % (tenant["pkey"], tenant["vni"]) if tenant and not pending
             else "%d network changes not applied: run ./lab.sh netbox render, plan, apply" % len(pending)),
    ]
    if C["service"] == "slurm":
        s = ss.load_state()
        ss.refresh(s, NOW)
        gst = ss.gpu_view(s, NOW)
        states = {n: ss.node_state(s, n, gst, NOW) for n in nodes}
        bad = {n: v for n, v in states.items() if v[0] != "idle"}
        gates.append(gate("Slurm: nodes idle in partition, no drains", not bad and "gpu" not in s["parts_down"],
                          "%d/%d idle" % (len(nodes) - len(bad), len(nodes)) if not bad
                          else "; ".join("%s %s %s" % (n, v[0], v[2]) for n, v in list(bad.items())[:3])))
    ready = all(g["ok"] for g in gates)

    # ---------------- report ----------------
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(NOW))
    date = time.strftime("%d %B %Y", time.localtime(NOW))
    ngpu = len(nodes) * sla["gpus_per_node"]
    worst = lambda k: min((r[k] or 0) for r in rows)  # noqa: E731
    md = []
    if not ready:
        md += ["> **DRAFT: NOT READY FOR CUSTOMER.** %d handover gate(s) failed. Fix them and regenerate; do not send this version." %
               sum(not g["ok"] for g in gates), ""]
    md += ["# Customer acceptance report: %s" % C["customer"], "",
           "| | |", "|---|---|",
           "| Order | %s |" % C["order"], "| Service | %s cluster `%s` |" % ("Slurm" if C["service"] == "slurm" else "Kubernetes", C["cluster"]),
           "| Delivered | %d nodes, %d x NVIDIA H100 80GB SXM5, NDR 400 Gb/s InfiniBand (rail-optimized), VAST storage |" % (len(nodes), ngpu),
           "| Nodes | `%s` |" % C["nodes"], "| Date | %s |" % date,
           "| Status | %s |" % ("**Ready for acceptance**" if ready else "**Not ready** (internal draft)"), "",
           "## Summary", ""]
    if ready:
        md.append("All %d nodes passed acceptance testing and every result meets or beats the contracted service levels. "
                  "The cluster is configured for tenant **%s**, isolated on its own network segment and InfiniBand partition, "
                  "and is ready for use. Please run any tests of your own during the %d-business-day acceptance window and "
                  "sign below." % (len(nodes), C["tenant"], C["acceptance_window_business_days"]))
    else:
        md.append("This draft is held back: the gates below show what must be fixed before the customer receives it.")
    md += ["", "## Results against the contract", "", "| Measure | Contract | Measured | Result |", "|---|---|---|---|",
           "| GPUs per node | %d | %s (worst node) | %s |" % (sla["gpus_per_node"], int(min((r["gpus"] or 0) for r in rows)),
                                                         "✅" if all(r["checks"]["gpus"] for r in rows) else "❌"),
           "| NCCL all-reduce within a node (8 GPUs, NVLink) | ≥ %d GB/s busbw | %.0f GB/s (worst node) | %s |" % (
               sla["nccl_node_busbw_gbps_min"], worst("nccl"), "✅" if all(r["checks"]["nccl"] for r in rows) else "❌"),
           "| NCCL all-reduce across the cluster (%d GPUs, InfiniBand) | ≥ %d GB/s busbw | %s | %s |" % (
               ngpu, sla["nccl_cluster_busbw_gbps_min"], "%.0f GB/s" % cl_bw if cl_bw else "not achieved", "✅" if cl_ok else "❌"),
           "| HPL (FP64) per node | ≥ %d TFLOPS | %.0f TFLOPS (worst node) | %s |" % (
               sla["hpl_tflops_per_node_min"], worst("hpl"), "✅" if all(r["checks"]["hpl"] for r in rows) else "❌"),
           "| GPUDirect Storage read per GPU | ≥ %.1f GiB/s | %.1f GiB/s (worst GPU) | %s |" % (
               sla["gds_read_gibs_per_gpu_min"], worst("gds"), "✅" if all(r["checks"]["gds"] for r in rows) else "❌"),
           "| InfiniBand link rate | %d Gb/s, 8 per node | %s | %s |" % (
               sla["ib_rate_gbps"], "all links" if all(A["results"][n]["ib"]["status"] == "PASS" for n in nodes) else "see exceptions",
               "✅" if all(A["results"][n]["ib"]["status"] == "PASS" for n in nodes) else "❌"),
           "", "## Per-node results", "",
           "| Node | Serial | Rack / U | GPUs | DCGM diag L3 | NCCL (GB/s) | HPL (TFLOPS) | GDS min (GiB/s) | Result |",
           "|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        d = D.get(r["node"], {})
        md.append("| %s | %s | %s / U%s | %s | %s | %s | %s | %.1f | %s |" % (
            r["node"], d.get("serial", "?"), d.get("rack", "?"), d.get("position", "?"), int(r["gpus"] or 0),
            "Pass" if r["dcgm"] == "PASS" else r["dcgm"].title(), "%.0f" % r["nccl"] if r["nccl"] else "-",
            "%.0f" % r["hpl"] if r["hpl"] else "-", r["gds"], "✅ Accepted" if node_ok[r["node"]] else "❌ Remediation"))
    exc = [r for r in rows if not node_ok[r["node"]]]
    md += ["", "## Exceptions", ""]
    if exc or not cl_ok:
        md += ["| Node | Issue | Plan |", "|---|---|---|"]
        for r in exc:
            md.append("| %s | %s | Remediation by the provider, re-test, then added to the cluster. Not billed until accepted. |" % (
                r["node"], r["finding"] or "below contracted level"))
        if not cl_ok:
            md.append("| cluster | cluster NCCL %s | Resolve with the node exceptions above, then re-run the cluster test. |" % (
                cl.get("finding") or cl.get("value") or "not run"))
    else:
        md.append("None.")
    md += ["", "## Your environment", "", "| | |", "|---|---|",
           "| Tenant | `%s` |" % C["tenant"]]
    if tenant:
        md += ["| Front-end network | VXLAN VNI %s, gateway %s (isolated per tenant) |" % (tenant["vni"],
               nb.render_netris(sot)["vnets"][[t["slug"] for t in sot["tenants"] if t["slug"] != "platform"].index(C["tenant"])]["gateway"]),
               "| InfiniBand partition | PKey %s, full membership for all %d HCAs |" % (tenant["pkey"], len(nodes) * 8)]
    for k, v in C["access"].items():
        md.append("| %s | %s |" % (k.title(), v))
    md += ["", "## Support", ""] + ["- **%s:** %s" % (k.replace("_", " ").title(), v) for k, v in C["support"].items()]
    md += ["", "## Pre-handover gates (provider)", "", "| Gate | Result | Detail |", "|---|---|---|"]
    md += ["| %s | %s | %s |" % (g["name"], "✅" if g["ok"] else "❌", g["detail"].replace("|", "/")) for g in gates]
    md += ["", "## Acceptance", "",
           "The customer has %d business days from the date above to run their own tests. Issues raised in that window are "
           "fixed and re-tested at no charge. Billing for each node starts at signature (or at the end of the window if no "
           "issue was raised). Nodes listed under Exceptions are not billed until they are accepted." % C["acceptance_window_business_days"], "",
           "| | Provider | Customer (%s) |" % C["customer"], "|---|---|---|",
           "| Name | | |", "| Signature | | |", "| Date | | |", "",
           "<sub>Generated %s by gpu/handover.py from %s, netbox/sot.json and %s. Internal evidence: the ATP report of the same "
           "name (.md). Hardware is simulated in this lab.</sub>" % (time.strftime("%Y-%m-%d %H:%M", time.localtime(NOW)),
                                                                    os.path.basename(atp_path), os.path.relpath(contract_path, ROOT))]

    os.makedirs(outdir, exist_ok=True)
    base = os.path.join(outdir, "acceptance-%s-%s" % (C["tenant"], stamp))
    with open(base + ".md", "w") as f:
        f.write("\n".join(md) + "\n")
    with open(base + ".html", "w") as f:
        f.write(to_html(md, "%s acceptance report" % C["customer"], draft=not ready))

    print("\nHandover gates for %s (%s):" % (C["customer"], C["order"]))
    for g in gates:
        print("  %s  %-48s %s" % ("ok  " if g["ok"] else "FAIL", g["name"], g["detail"][:90]))
    print("\n%s" % ("READY: send the report to the customer for signature." if ready
                    else "NOT READY: the report is marked DRAFT. Fix the failed gates and rerun."))
    rel = os.path.relpath(base, os.getcwd())
    print("Report: %s.md and .html" % (base if rel.startswith("..") else rel))
    return 0 if ready else 1


def inline(t):
    t = html.escape(t, quote=False)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"`(.+?)`", r"<code>\1</code>", t)
    return t.replace("&lt;sub&gt;", "<small>").replace("&lt;/sub&gt;", "</small>")


def to_html(md, title, draft):
    """Just enough Markdown -> HTML for this report (headings, tables, lists, paragraphs), printable to PDF."""
    out, i = [], 0
    while i < len(md):
        l = md[i]
        if l.startswith("|"):
            rows = []
            while i < len(md) and md[i].startswith("|"):
                rows.append([c.strip() for c in md[i].strip("|").split("|")])
                i += 1
            head, body = rows[0], [r for r in rows[1:] if not all(set(c) <= set("-:") for c in r)]
            th = "" if not any(head) else "<thead><tr>%s</tr></thead>" % "".join("<th>%s</th>" % inline(c) for c in head)
            out.append("<table>%s<tbody>%s</tbody></table>" % (th, "".join(
                "<tr>%s</tr>" % "".join("<td>%s</td>" % inline(c) for c in r) for r in body)))
            continue
        if l.startswith("# "):
            out.append("<h1>%s</h1>" % inline(l[2:]))
        elif l.startswith("## "):
            out.append("<h2>%s</h2>" % inline(l[3:]))
        elif l.startswith("> "):
            out.append('<p class="draft">%s</p>' % inline(l[2:]))
        elif l.startswith("- "):
            items = []
            while i < len(md) and md[i].startswith("- "):
                items.append("<li>%s</li>" % inline(md[i][2:]))
                i += 1
            out.append("<ul>%s</ul>" % "".join(items))
            continue
        elif l.strip():
            out.append("<p>%s</p>" % inline(l))
        i += 1
    css = """body{font:14px/1.5 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#1f2328;max-width:960px;margin:32px auto;padding:0 24px}
h1{font-size:24px;margin:8px 0 16px}h2{font-size:17px;margin:28px 0 8px;border-bottom:1px solid #d0d7de;padding-bottom:4px}
table{border-collapse:collapse;width:100%;margin:8px 0}td,th{border:1px solid #d0d7de;padding:5px 8px;text-align:left;vertical-align:top}
th{background:#f6f8fa}code{background:#f6f8fa;padding:1px 4px;border-radius:4px;font-size:13px}small{color:#59636e}
.draft{background:#fff1f0;border:2px solid #cf222e;color:#82071e;padding:10px 12px;border-radius:6px}
@media print{body{margin:0}h2{break-after:avoid}table{break-inside:avoid}}"""
    wm = '<div style="position:fixed;top:40%;left:0;right:0;text-align:center;font-size:120px;color:rgba(207,34,46,.08);transform:rotate(-20deg);pointer-events:none">DRAFT</div>' if draft else ""
    return "<!doctype html><html><head><meta charset=utf-8><title>%s</title><style>%s</style></head><body>%s%s</body></html>\n" % (
        html.escape(title), css, wm, "\n".join(out))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
