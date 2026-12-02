#!/usr/bin/env python3
"""ist.py - integrated system test (IST): the delivered system tested as a whole, plus HA and backup/recovery checks.

The ATP proves each node on its own. The IST proves the pieces work together, the way a customer will use them:
source of truth -> hardware evidence -> BMCs -> build standard -> scheduler -> GPUs -> fabric -> storage ->
monitoring -> logging, then that the system survives a failure and can be restored.

  python3 ist/ist.py [--quick] [--only IST-05,IST-09] [--no-files]
  python3 ist/ist.py list

  --quick   simulator tests only (no Kubernetes): IST-01..06, 11, 12, 15
Tests that need the cluster are SKIPPED when it isn't reachable, never passed. Every test is timed.
Destructive-looking tests are safe by design: HA tests run on in-memory copies of the simulator state, the
workload test deletes one pod of a 6-replica Deployment, the GitOps test deletes one Service that Argo CD owns,
and the backup is an online SQLite backup of the k3s datastore (the cluster keeps running).
Report: ist/reports/ist-<stamp>.md/.json. Exit 1 if any test FAILS. Standard library only; Python 3.9.
"""
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [os.path.join(ROOT, d) for d in ("gpu", "netbox", "slurm", "ceph")]
import gpusim as gs    # noqa: E402
import sot as nb       # noqa: E402
import slurmsim as ss  # noqa: E402
import cephsim as cs   # noqa: E402
import atp             # noqa: E402
import l10             # noqa: E402
import bmc             # noqa: E402

KCFG = os.path.join(ROOT, "kubeconfig")
NOW = time.time()
PROM = "/api/v1/namespaces/monitoring/services/mon-kube-prometheus-stack-prometheus:9090/proxy"
AM = "/api/v1/namespaces/monitoring/services/mon-kube-prometheus-stack-alertmanager:9093/proxy"
LOKI = "/api/v1/namespaces/monitoring/services/loki:3100/proxy"


class Skip(Exception):
    pass


class Warn(Exception):
    pass


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------
def kc(*args, timeout=25, check=True):
    env = dict(os.environ, KUBECONFIG=KCFG)
    try:
        p = subprocess.run(["kubectl", "--request-timeout=%ds" % min(timeout, 60)] + list(args), env=env, timeout=timeout + 5,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        if check:
            raise RuntimeError("kubectl %s: %s" % (" ".join(args[:3]), e))
        return 1, ""
    if check and p.returncode:
        raise RuntimeError("kubectl %s: %s" % (" ".join(args[:4]), (p.stderr or p.stdout).strip()[:200]))
    return p.returncode, p.stdout


def raw(path, timeout=25):
    return json.loads(kc("get", "--raw", path, timeout=timeout)[1])


def cluster_up():
    if not os.path.exists(KCFG):
        return False
    rc, out = kc("get", "--raw", "/readyz", timeout=8, check=False)
    return rc == 0 and out.strip() == "ok"


def need_cluster(ctx):
    if not ctx["cluster"]:
        raise Skip("cluster not reachable (./lab.sh start)")


def has_ns(ns):
    return kc("get", "ns", ns, check=False)[0] == 0


def vm(name, script, timeout=120):
    p = subprocess.run(["multipass", "exec", name, "--", "sudo", "python3", "-c", script], timeout=timeout,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if p.returncode:
        raise RuntimeError("on %s: %s" % (name, (p.stderr or p.stdout).strip()[-300:]))
    return p.stdout


# ---------------------------------------------------------------------------------------------
# the tests: each returns (value, [evidence lines]); raises AssertionError (FAIL), Warn, Skip
# ---------------------------------------------------------------------------------------------
def t_sot(ctx):
    st = nb.load_state()
    sot = nb.load_sot(st)
    errs, _ = nb.validate(sot)
    rows, _ = nb.cabling(sot, st)
    bad = [r for r in rows if r[4] != "ok"]
    ev = ["netbox validate: %s" % ("no errors" if not errs else "; ".join(errs[:3])),
          "cabling: %d interfaces compared with LLDP / ibnetdiscover / Redfish, %d mismatches" % (len(rows), len(bad))]
    ev += ["  %s %s: %s" % (r[0], r[1], r[5]) for r in bad[:5]]
    assert not errs and not bad, "source of truth and the devices disagree (%d data errors, %d cabling mismatches)" % (len(errs), len(bad))
    return "%d devices, %d interfaces consistent" % (len(sot["devices"]), len(rows)), ev


def t_l10(ctx):
    s = l10.load_state()
    if not os.path.exists(os.path.join(l10.EVDIR, gs.NODES[0] + ".json")):
        l10.write_packs(s)
        l10.save_state(s)
    D, I = l10.sot_view()
    with open(os.path.join(ROOT, "gpu", "locked-versions.json")) as f:
        L = json.load(f)
    F = []
    for n in gs.NODES:
        F += l10.review(n, l10.read_pack(n), D, I, l10.load_req(), L)
    blocking = [f for f in F if f["category"] != "INFO"]
    ev = ["%s %s %s: %s" % (f["node"], f["category"], f["check"], f["finding"]) for f in blocking[:6]] or ["8/8 packs meet the PO requirements"]
    assert not blocking, "%d open L10 finding(s): ./lab.sh gpu l10 check" % len(blocking)
    return "8/8 vendor evidence packs accepted", ev


def t_bmc(ctx):
    S, s = bmc.load_std(), bmc.load_state()
    bad = {n: [c for c in bmc.checks(s, n, S) if c[1] != c[2]] for n in gs.NODES}
    ev = ["%s: %s" % (n, "; ".join("%s=%s" % (c[0], bmc.fmtv(c[2])) for c in v)) for n, v in bad.items() if v] or \
         ["8/8 BMCs: BIOS, boot order, NTP, IPMI off, syslog, event subscription, vault password, firmware"]
    nb_ = sum(1 for v in bad.values() if v)
    assert not nb_, "%d node(s) off the BMC standard: ./lab.sh gpu bmc audit" % nb_
    return "8/8 BMCs match the standard", ev


def t_build(ctx):
    L, T = atp.load("locked-versions.json"), atp.load("atp-thresholds.json")
    s = gs.load_state()
    st = dict(s, pods={})
    bad = []
    for n in gs.NODES:
        r = atp.c_versions(st, n, L, T)[0]
        if r["status"] != "PASS":
            bad.append("%s: %s" % (n, r["finding"]))
    reps = sorted(f for f in os.listdir(os.path.join(ROOT, "gpu", "reports")) if re.match(r"atp-\d+-\d+\.json$", f)) \
        if os.path.isdir(os.path.join(ROOT, "gpu", "reports")) else []
    ev = bad[:5] or ["8/8 nodes on the locked versions (gpu/locked-versions.json)"]
    if reps:
        A = json.load(open(os.path.join(ROOT, "gpu", "reports", reps[-1])))
        age = (NOW - time.mktime(time.strptime(A["generated"], "%Y%m%d-%H%M%S"))) / 86400
        ev.append("latest ATP on record: %s, %d node(s), %d defect(s), %.0f day(s) old" % (reps[-1], len(A["nodes"]), len(A["defects"]), age))
    assert not bad, "%d node(s) off the build standard" % len(bad)
    if not reps:
        raise Warn("no ATP report on record: run ./lab.sh gpu atp before the IST")
    if A["defects"] or len(A["nodes"]) < len(gs.NODES):
        raise Warn("latest ATP isn't a clean 8-node run: rerun ./lab.sh gpu atp")
    return "8/8 nodes on the build standard, ATP on record", ev


def t_scheduler(ctx):
    """A customer-style 2-node NCCL job through Slurm, on a copy of the controller state."""
    s = copy.deepcopy(ss.load_state())
    t = time.time()
    out = ss.run_one(s, "sbatch " + os.path.join(ROOT, "slurm", "jobs", "nccl-2node.sbatch"), t)
    m = re.search(r"Submitted batch job (\d+)", out)
    assert m, "sbatch failed: %s" % out.strip()[:150]
    jid = int(m.group(1))
    j = next(x for x in s["jobs"] if x["id"] == jid)
    for k in range(1, 40):
        ss.refresh(s, t + k * 30)
        if j["state"] not in ("PENDING", "RUNNING", "COMPLETING"):
            break
    ev = ["sbatch slurm/jobs/nccl-2node.sbatch -> job %d on %s" % (jid, ",".join(j.get("nodes") or []) or "-"),
          "sacct: %s" % j["state"]]
    assert j["state"] == "COMPLETED", "job %d ended %s (%s)" % (jid, j["state"], j.get("reason") or j.get("cause", ""))
    log = ss.run_one(s, "cat slurm-%d.out" % jid, t + 1200)
    big = [l for l in log.split("\n") if l.strip().startswith("4294967296") or l.strip().startswith("8589934592")]
    bw = float(big[-1].split()[7]) if big else 0.0
    thr = atp.load("atp-thresholds.json")["nccl_cluster_busbw_gbps_min"]
    ev.append("all_reduce 4 GB busbw %.1f GB/s (threshold %d, InfiniBand between 2 nodes)" % (bw, thr))
    assert bw >= thr, "2-node NCCL busbw %.1f < %d GB/s" % (bw, thr)
    return "Slurm job ran across 2 nodes, NCCL %.0f GB/s" % bw, ev


def t_storage(ctx):
    L, T = atp.load("locked-versions.json"), atp.load("atp-thresholds.json")
    st = dict(gs.load_state(), pods={})
    bad, ev = [], []
    for n in gs.NODES:
        r = atp.c_gds(st, n, L, T)
        if r["status"] != "PASS":
            bad.append("%s: %s" % (n, r["finding"]))
    ev.append("GPUDirect Storage to /mnt/vast from 64 GPUs: %s" % ("all >= %.1f GiB/s per GPU" % T["gds_read_gibs_min_per_gpu"] if not bad else "; ".join(bad[:3])))
    c = cs.load_state()
    health = cs.run_one(c, "ceph-01", "ceph health", time.time()).strip()
    ev.append("ceph health: %s" % health[:120])
    assert not bad, "GPUDirect Storage below threshold on %d node(s)" % len(bad)
    assert health.startswith("HEALTH_OK"), "Ceph is %s" % health.split()[0]
    return "GDS to VAST on 8/8 nodes, Ceph HEALTH_OK", ev


def t_monitoring(ctx):
    need_cluster(ctx)
    ev = []
    up = raw(PROM + "/api/v1/query?query=" + urllib.parse.quote('up{job=~"gpusim-exporter|cephsim-exporter|node-exporter"}'))["data"]["result"]
    jobs = {}
    for r in up:
        jobs.setdefault(r["metric"]["job"], []).append(r["value"][1])
    for j, v in sorted(jobs.items()):
        ev.append("target %s: %d/%d up" % (j, v.count("1"), len(v)))
    assert "gpusim-exporter" in jobs and all(x == "1" for x in jobs["gpusim-exporter"]), "GPU exporter not scraped (./lab.sh gpu up)"
    groups = raw(PROM + "/api/v1/rules")["data"]["groups"]
    gpu = [g for g in groups if g["name"].startswith("gpu.")]
    unhealthy = [r["name"] for g in gpu for r in g["rules"] if r.get("health") != "ok"]
    ev.append("GPU alert rules loaded: %d groups, %d rules, %d unhealthy" % (len(gpu), sum(len(g["rules"]) for g in gpu), len(unhealthy)))
    assert gpu and not unhealthy, "GPU alert rules missing or failing to evaluate"
    # end to end through Alertmanager: a critical probe alert, then where would it go?
    pod = kc("-n", "monitoring", "get", "pod", "-l", "app.kubernetes.io/name=alertmanager", "-o", "name")[1].split()[0]
    end = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 120))
    kc("-n", "monitoring", "exec", pod, "-c", "alertmanager", "--", "amtool", "alert", "add", "ISTPipelineProbe", "severity=critical",
       "--annotation=summary=IST probe: safe to ignore", "--end=" + end, "--alertmanager.url=http://localhost:9093")
    got = []
    for _ in range(10):
        got = raw(AM + "/api/v2/alerts?filter=" + urllib.parse.quote('alertname="ISTPipelineProbe"'))
        if got:
            break
        time.sleep(1)
    assert got, "probe alert never reached Alertmanager"
    recv = sorted({r["name"] for a in got for r in a["receivers"]})
    ev.append("probe alert (severity=critical) accepted by Alertmanager, routed to receiver(s): %s" % ", ".join(recv))
    assert recv != ["null"], ("critical alerts are routed to the 'null' receiver: nobody would be paged. "
                              "Wire a real receiver (EXERCISES.md exercise 5)")
    return "metrics scraped, rules healthy, critical alert routed to %s" % ", ".join(recv), ev


def t_logging(ctx):
    need_cluster(ctx)
    marker = "IST-LOG-%d" % int(time.time())
    kc("-n", "default", "run", "ist-log-probe", "--image=busybox:1.36", "--restart=Never", "--labels=app=ist-log-probe",
       "--overrides", json.dumps({"spec": {"terminationGracePeriodSeconds": 0, "containers": [{
           "name": "ist-log-probe", "image": "busybox:1.36", "command": ["sh", "-c", "echo %s; sleep 20" % marker],
           "resources": {"requests": {"cpu": "10m", "memory": "8Mi"}, "limits": {"memory": "16Mi"}}}]}}), timeout=30)
    t0 = time.time()
    found, q = None, urllib.parse.quote('{namespace="default", container="ist-log-probe"} |= "%s"' % marker)
    try:
        while time.time() - t0 < 90:
            r = raw(LOKI + "/loki/api/v1/query_range?limit=5&query=%s&start=%d" % (q, int((t0 - 120) * 1e9)))
            if r["data"]["result"]:
                found = time.time() - t0
                break
            time.sleep(3)
    finally:
        kc("-n", "default", "delete", "pod", "ist-log-probe", "--wait=false", "--ignore-not-found", check=False)
    ev = ["pod default/ist-log-probe printed %s" % marker,
          "Loki query {namespace=\"default\", container=\"ist-log-probe\"} |= marker: %s" % ("found after %.0f s" % found if found else "not found in 90 s")]
    assert found is not None, "log line never reached Loki (Alloy -> Loki pipeline)"
    return "container log in Loki after %.0f s" % found, ev


def t_workload_ha(ctx):
    need_cluster(ctx)
    d = json.loads(kc("-n", "demo", "get", "deploy", "podinfo", "-o", "json")[1])
    want = d["spec"]["replicas"]
    pdb = kc("-n", "demo", "get", "pdb", "-o", "name", check=False)[1].strip()
    pods = json.loads(kc("-n", "demo", "get", "pods", "-l", "app.kubernetes.io/name=podinfo", "-o", "json")[1])["items"]
    victim = sorted(p["metadata"]["name"] for p in pods if p["status"].get("phase") == "Running")[0]

    def ready():
        sl = json.loads(kc("-n", "demo", "get", "endpointslices", "-l", "kubernetes.io/service-name=podinfo", "-o", "json")[1])["items"]
        return sum(1 for s in sl for e in (s.get("endpoints") or []) if e.get("conditions", {}).get("ready"))
    before = ready()
    t0 = time.time()
    kc("-n", "demo", "delete", "pod", victim, "--wait=false")
    low, back = before, None
    while time.time() - t0 < 120:
        n = ready()
        low = min(low, n)
        dd = json.loads(kc("-n", "demo", "get", "deploy", "podinfo", "-o", "json")[1])
        if time.time() - t0 > 3 and dd["status"].get("readyReplicas", 0) >= want and n >= want:
            back = time.time() - t0
            break
        time.sleep(1)
    ev = ["deleted pod %s (podinfo has %d replicas, %d ready endpoints)" % (victim, want, before),
          "lowest ready endpoints during recovery: %d" % low,
          "back to %d/%d ready: %s" % (want, want, "%.0f s" % back if back else "not within 120 s"),
          "PodDisruptionBudget: %s" % (pdb or "none")]
    assert low >= 1, "the Service had no ready endpoints during the failure"
    assert back is not None, "Deployment didn't recover within 120 s"
    if not pdb:
        raise Warn("survived the pod loss, but no PodDisruptionBudget: a node drain could still take every replica at once")
    return "served throughout, recovered in %.0f s" % back, ev


def t_gitops(ctx):
    need_cluster(ctx)
    if not has_ns("argocd") or kc("-n", "argocd", "get", "application", "web", check=False)[0]:
        raise Skip("Argo CD / the web app isn't installed (./lab.sh cicd up)")
    uid0 = json.loads(kc("-n", "apps", "get", "svc", "web-canary", "-o", "json")[1])["metadata"]["uid"]
    t0 = time.time()
    kc("-n", "apps", "delete", "svc", "web-canary")
    back = None
    while time.time() - t0 < 180:
        rc, out = kc("-n", "apps", "get", "svc", "web-canary", "-o", "json", check=False)
        if rc == 0 and json.loads(out)["metadata"]["uid"] != uid0:
            back = time.time() - t0
            break
        time.sleep(2)
    ev = ["deleted Service apps/web-canary (owned by Argo CD app 'web', selfHeal on)",
          "recreated from Git: %s" % ("after %.0f s" % back if back else "not within 180 s")]
    assert back is not None, "Argo CD didn't restore the Service: check sync status (./lab.sh cicd status)"
    return "drift healed from Git in %.0f s" % back, ev


def t_storage_ha(ctx):
    c = copy.deepcopy(cs.load_state())
    c["faults"] = []
    cs.add_fault(c, "host-down", "ceph-03", since=time.time() - 120)
    out = cs.run_one(c, "ceph-01", "ceph -s", time.time())
    pgs = re.findall(r"^\s+(\d+) ([a-z+_]+)\s*$", out, re.M)
    inactive = [(n, st) for n, st in pgs if "active" not in st.split("+") or any(x in st for x in ("down", "incomplete", "stale"))]
    quorum = re.search(r"quorum ([\w,-]+)", out)
    ev = ["simulated: storage host ceph-03 (4 OSDs + a monitor) powered off", "ceph -s: " + "; ".join("%s %s" % p for p in pgs),
          "mon quorum: %s" % (quorum.group(1) if quorum else "LOST")]
    assert quorum and len(quorum.group(1).split(",")) >= 2, "monitor quorum lost"
    assert not inactive, "PGs not active: data unavailable"
    return "lost 1 of 6 storage hosts: data served (degraded), quorum kept", ev


def t_compute_ha(ctx):
    """A GPU fails under a running job: the scheduler must stop using that node and the rerun must succeed elsewhere."""
    real = gs.load_state
    g = copy.deepcopy(gs.load_state())
    g["faults"] = []
    s = copy.deepcopy(ss.load_state())
    s.update(faults=[], drains={}, parts_down=[], reservations=[])
    gs.load_state = lambda *a, **k: g   # slurmsim reads the GPU state through this
    try:
        t = time.time()
        out = ss.run_one(s, "sbatch " + os.path.join(ROOT, "slurm", "jobs", "nccl-2node.sbatch"), t)
        jid = int(re.search(r"Submitted batch job (\d+)", out).group(1))
        j = next(x for x in s["jobs"] if x["id"] == jid)
        ss.refresh(s, t + 2)
        victim = j["nodes"][0]
        gs.add_fault(g, "xid79", victim, 3, since=t + 30)
        ss.refresh(s, t + 60)
        state1 = j["state"]
        nst = ss.node_state(s, victim, None, t + 60)
        out2 = ss.run_one(s, "sbatch " + os.path.join(ROOT, "slurm", "jobs", "nccl-2node.sbatch"), t + 61)
        jid2 = int(re.search(r"Submitted batch job (\d+)", out2).group(1))
        j2 = next(x for x in s["jobs"] if x["id"] == jid2)
        for k in range(1, 40):
            ss.refresh(s, t + 61 + k * 30)
            if j2["state"] not in ("PENDING", "RUNNING", "COMPLETING"):
                break
    finally:
        gs.load_state = real
    ev = ["simulated: Xid 79 on %s GPU 3 while job %d ran on %s" % (victim, jid, ",".join(j["nodes"])),
          "job %d: %s; %s is now '%s' (%s)" % (jid, state1, victim, nst[0], nst[2] or "-"),
          "resubmitted as job %d: %s on %s" % (jid2, j2["state"], ",".join(j2.get("nodes") or []))]
    assert state1 in ("FAILED", "NODE_FAIL"), "the job didn't notice the GPU failure"
    assert nst[0] not in ("idle", "mix", "alloc"), "%s still accepts jobs with a dead GPU" % victim
    assert j2["state"] == "COMPLETED" and victim not in (j2.get("nodes") or []), "rerun didn't complete on healthy nodes"
    return "failed node taken out of service, rerun completed on healthy nodes", ev


BACKUP = r'''
import json, os, sqlite3, time
src = sqlite3.connect("/var/lib/rancher/k3s/server/db/state.db")
os.makedirs("/var/backups/k3s", mode=0o700, exist_ok=True)
p = "/var/backups/k3s/state-%s.db" % time.strftime("%Y%m%d-%H%M%S")
t = time.time(); dst = sqlite3.connect(p); src.backup(dst); dst.close(); dur = time.time() - t
os.chmod(p, 0o600)
c = sqlite3.connect(p)
ic = c.execute("pragma integrity_check").fetchone()[0]
rows = c.execute("select count(*) from kine").fetchone()[0]
ns = sorted(r[0].rsplit("/", 1)[1] for r in c.execute(
    "select name from kine k where name like '/registry/namespaces/%' and deleted = 0 "
    "and id = (select max(id) from kine where name = k.name)"))
old = sorted(f for f in os.listdir("/var/backups/k3s") if f.startswith("state-"))
for f in old[:-3]:
    os.remove(os.path.join("/var/backups/k3s", f))
print(json.dumps(dict(path=p, seconds=round(dur, 2), bytes=os.path.getsize(p), integrity=ic, rows=rows, namespaces=ns,
                      kept=len(old[-3:]))))
'''


def t_backup(ctx):
    need_cluster(ctx)
    r = json.loads(vm("cp1", BACKUP).strip().splitlines()[-1])
    ctx["backup"] = r
    ev = ["online SQLite backup of the k3s datastore (kine) on cp1 -> %s" % r["path"],
          "%.1f MB in %.1f s, integrity_check: %s, %d rows, %d namespaces, %d backups kept" % (
              r["bytes"] / 1e6, r["seconds"], r["integrity"], r["rows"], len(r["namespaces"]), r["kept"])]
    assert r["integrity"] == "ok", "backup is corrupt: %s" % r["integrity"]
    return "%.0f MB datastore backup in %.1f s, integrity ok" % (r["bytes"] / 1e6, r["seconds"]), ev


def t_restore(ctx):
    need_cluster(ctx)
    r = ctx.get("backup")
    if not r:
        raise Skip("needs IST-13's backup in the same run")
    live = sorted(x.split("/", 1)[1] for x in kc("get", "ns", "-o", "name")[1].split())
    missing = sorted(set(live) - set(r["namespaces"]))
    extra = sorted(set(r["namespaces"]) - set(live))
    ev = ["backup lists %d namespaces, the live API %d" % (len(r["namespaces"]), len(live)),
          "missing from backup: %s; only in backup: %s" % (", ".join(missing) or "none", ", ".join(extra) or "none"),
          "full restore (not run here: it stops the API): systemctl stop k3s; cp <backup> state.db; rm state.db-wal state.db-shm; systemctl start k3s"]
    assert not missing, "backup doesn't contain: %s" % ", ".join(missing)
    return "backup restorable: every live namespace is in it", ev


def t_rebuild(ctx):
    sot = nb.load_sot(nb.load_state())
    tmp = tempfile.mkdtemp(prefix="ist-render-")
    old_out, old_tf = nb.OUT, nb.TFVARS
    try:
        nb.OUT, nb.TFVARS = tmp, os.path.join(tmp, "fleet.auto.tfvars.json")
        files, _ = nb.render_all(sot)
        diff = []
        for p in files:
            rel = os.path.relpath(p, tmp)
            ref = old_tf if rel == "fleet.auto.tfvars.json" else os.path.join(old_out, rel)
            if not os.path.exists(ref) or open(ref).read() != open(p).read():
                diff.append(os.path.relpath(ref, ROOT))
    finally:
        nb.OUT, nb.TFVARS = old_out, old_tf
        shutil.rmtree(tmp, ignore_errors=True)
    design = ["netbox/sot.json", "gpu/locked-versions.json", "gpu/atp-thresholds.json", "gpu/bmc-standard.json",
              "gpu/l10-requirements.json", "slurm/etc", "ansible", "terraform/maas"]
    p = subprocess.run(["git", "status", "--porcelain", "--"] + design, cwd=ROOT, stdout=subprocess.PIPE, universal_newlines=True)
    dirty = [l[3:] for l in p.stdout.splitlines()]
    ev = ["re-rendered every config from NetBox into a temp dir: %s" % ("identical to the files in the repo" if not diff else "differs: " + ", ".join(diff)),
          "design files not committed to Git: %s" % (", ".join(dirty[:6]) + (" ..." if len(dirty) > 6 else "") if dirty else "none")]
    assert not diff, "rendered configs differ from NetBox: run ./lab.sh netbox render and commit"
    if dirty:
        raise Warn("the site can be rebuilt from NetBox, but %d design file(s) aren't committed: a rebuild from Git would lose them" % len(dirty))
    return "every config rebuilds from NetBox + Git", ev


TESTS = [
    ("IST-01", "Integration", "Source of truth matches the devices", t_sot, True),
    ("IST-02", "Integration", "Manufacturer L10 evidence accepted", t_l10, True),
    ("IST-03", "Integration", "BMCs at the standard settings", t_bmc, True),
    ("IST-04", "Integration", "Build standard + ATP on record", t_build, True),
    ("IST-05", "Integration", "Customer job: Slurm -> GPUs -> InfiniBand", t_scheduler, True),
    ("IST-06", "Integration", "Storage path: GPUDirect to VAST, Ceph health", t_storage, True),
    ("IST-07", "Integration", "Monitoring: scrape -> rules -> Alertmanager routing", t_monitoring, False),
    ("IST-08", "Integration", "Logging: container -> Alloy -> Loki", t_logging, False),
    ("IST-09", "HA", "Workload survives a pod loss", t_workload_ha, False),
    ("IST-10", "HA", "GitOps restores deleted config", t_gitops, False),
    ("IST-11", "HA", "Storage survives a host loss", t_storage_ha, True),
    ("IST-12", "HA", "Scheduler isolates a failed GPU node", t_compute_ha, True),
    ("IST-13", "Backup", "Cluster datastore backup", t_backup, False),
    ("IST-14", "Recovery", "Backup is restorable", t_restore, False),
    ("IST-15", "Recovery", "Site config rebuilds from source of truth", t_rebuild, True),
]


def evidence_of(e, fn):
    """The evidence a test had gathered before it failed or warned (its local 'ev')."""
    tb = e.__traceback__
    while tb:
        if tb.tb_frame.f_code is fn.__code__:
            return list(tb.tb_frame.f_locals.get("ev") or [])
        tb = tb.tb_next
    return []


def main(argv):
    if argv and argv[0] in ("help", "-h", "--help"):
        print(__doc__)
        return 0
    if argv and argv[0] == "list":
        for i, area, name, _, sim in TESTS:
            print("  %s  %-11s %-52s %s" % (i, area, name, "simulator" if sim else "real cluster"))
        return 0
    quick = "--quick" in argv
    only = argv[argv.index("--only") + 1].split(",") if "--only" in argv else None
    sel = [t for t in TESTS if (not only or t[0] in only) and (not quick or t[4])]
    ctx = {"cluster": False if quick else cluster_up()}
    print("Integrated system test: %d tests%s\n" % (len(sel), "" if ctx["cluster"] or quick else "  (cluster not reachable: its tests are SKIPPED)"))
    results, t_all = [], time.time()
    for tid, area, name, fn, _ in sel:
        sys.stdout.write("  %s %-52s " % (tid, name))
        sys.stdout.flush()
        t0 = time.time()
        try:
            value, ev = fn(ctx)
            status = "PASS"
        except Skip as e:
            status, value, ev = "SKIP", str(e), []
        except Warn as e:
            status, value, ev = "WARN", str(e), evidence_of(e, fn)
        except AssertionError as e:
            status, value, ev = "FAIL", str(e), evidence_of(e, fn)
        except Exception as e:          # noqa: BLE001 - a broken test is a failed test
            status, value, ev = "FAIL", "%s: %s" % (type(e).__name__, e), evidence_of(e, fn)
        dur = time.time() - t0
        results.append(dict(id=tid, area=area, name=name, status=status, value=value, seconds=round(dur, 1), evidence=ev))
        print("%-4s %5.1fs  %s" % (status, dur, value[:90]))
    wall = time.time() - t_all
    cnt = {k: sum(1 for r in results if r["status"] == k) for k in ("PASS", "WARN", "FAIL", "SKIP")}
    print("\nResult: %d pass, %d warn, %d fail, %d skipped in %.0f s." % (cnt["PASS"], cnt["WARN"], cnt["FAIL"], cnt["SKIP"], wall))
    slow = sorted(results, key=lambda r: -r["seconds"])[:3]
    print("Slowest: " + ", ".join("%s %.0fs" % (r["id"], r["seconds"]) for r in slow))
    if "--no-files" not in argv:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(NOW))
        out = os.path.join(HERE, "reports")
        os.makedirs(out, exist_ok=True)
        base = os.path.join(out, "ist-%s" % stamp)
        with open(base + ".json", "w") as f:
            json.dump(dict(generated=stamp, wall_s=round(wall, 1), results=results), f, indent=2)
        icon = {"PASS": "✅", "WARN": "⚠️", "FAIL": "❌", "SKIP": "⏭️"}
        md = ["# Integrated system test (IST): %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(NOW)), "",
              "**%d pass, %d warn, %d fail, %d skipped** in %.0f s. Generated by `ist/ist.py`. GPU, fabric, storage and "
              "scheduler are simulated; monitoring, logging, workload HA, GitOps and the datastore backup run on the real "
              "k3s cluster." % (cnt["PASS"], cnt["WARN"], cnt["FAIL"], cnt["SKIP"], wall), "",
              "| ID | Area | Test | Result | Time | Outcome |", "|---|---|---|---|---|---|"]
        md += ["| %s | %s | %s | %s %s | %.1f s | %s |" % (r["id"], r["area"], r["name"], icon[r["status"]], r["status"], r["seconds"],
                                                       r["value"].replace("|", "/")) for r in results]
        md += ["", "## Evidence", ""]
        for r in results:
            md += ["**%s %s: %s**" % (r["id"], r["name"], r["status"]), ""]
            md += ["- " + e.replace("|", "/") for e in r["evidence"]] or ["- %s" % r["value"]]
            md.append("")
        md += ["## Timing", "", "Slowest tests: " + ", ".join("%s (%.0f s)" % (r["id"], r["seconds"]) for r in slow) +
               ". The waits are real recovery times: they are the numbers to improve, not to hide.", ""]
        with open(base + ".md", "w") as f:
            f.write("\n".join(md) + "\n")
        rel = os.path.relpath(base, os.getcwd())
        print("Report: %s.md  (+ .json)" % (base if rel.startswith("..") else rel))
    return 1 if cnt["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
