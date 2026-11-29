#!/usr/bin/env python3
"""slurmsim - a simulated Slurm cluster on the 8 simulated H100 nodes of gpu/gpusim.py.

The same 8 nodes the Kubernetes view uses (h100-01..08), seen through Slurm instead: a GPU cloud hands a
customer either a Kubernetes cluster or a Slurm cluster on the same hardware. Hardware faults injected with
./lab.sh gpu fault show up here the way they do on a real cluster: slurmd reports fewer GPUs, or the node
health check (NHC) drains the node. Slurm-level faults (slurmd, MUNGE, gres.conf, partitions,
reservations, unkillable jobs) live in slurm/state.json.

  run '<command>'              run one login-node command (sinfo, squeue, sbatch, srun, scontrol, sacct, scancel,
                               ssh <node> <cmd>, cat /etc/slurm/<file>, tail /var/log/slurm/slurmctld.log, ...)
  shell                        interactive shell on login-01
  render [dir]                 write slurm.conf, gres.conf, topology.conf, cgroup.conf, nhc.conf (default slurm/etc)
  faults | drill [level] | reveal | show | clear      same workflow as gpusim
  add <type> [node]            inject a Slurm-level fault
  demo                         submit a small sample workload

Job run times are compressed: the job clock runs SPEED (30) times faster than the wall clock, so a 9-minute
HPL run finishes in about 18 seconds. squeue TIME and sacct Elapsed show job-clock time.
Standard library only; Python 3.9.
"""
import json
import os
import random
import re
import shlex
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "gpu"))
import gpusim as gs  # noqa: E402

STATE = os.environ.get("SLURMSIM_STATE", os.path.join(HERE, "state.json"))
SPEED = 30
VERSION = "25.11.2"
CLUSTER, CTLD, LOGIN = "dc1-h100", "slurmctld-01", "login-01"
NODES = list(gs.NODES)
LEAF = {n: ("rack-a" if i < 4 else "rack-b") for i, n in enumerate(NODES)}     # power/cooling domain (racks in NetBox)
PARTS = {"gpu": dict(nodes=NODES, default=True, maxtime=2 * 86400),
         "debug": dict(nodes=NODES[-1:], default=False, maxtime=1800)}
USER = os.environ.get("SLURM_USER", "root")

FAULTS = {
    "slurmd-down": dict(kind="node", level=1, title="slurmd stopped on a node",
        ticket="Customer job {job} (8 nodes, 24h) has been pending for an hour. They say all 8 nodes were handed over yesterday.",
        answer="{node} is DOWN* (asterisk = not responding): slurmd isn't running there. sinfo -R shows 'Not responding', "
               "squeue shows the job pending with (ReqNodeNotAvail, UnavailableNodes:{node}). ssh {node} systemctl status slurmd "
               "shows inactive (dead): someone stopped it during maintenance and never started it again. "
               "Fix: ssh {node} systemctl start slurmd. ReturnToService=2 brings the node back on its own once slurmd registers, "
               "and the pending job starts. Follow-up: add slurmd to the post-maintenance checklist and alert on DOWN* nodes."),
    "munge-skew": dict(kind="node", level=2, title="Clock skew breaks MUNGE authentication",
        ticket="After last night's BIOS update {node} shows DOWN in sinfo. Restarting slurmd didn't help. Job {job} is pending.",
        answer="{node}'s clock is ~9 minutes fast (the BIOS update reset the RTC and chrony hasn't stepped it). MUNGE credentials "
               "carry a timestamp, so slurmctld rejects every message from the node: tail /var/log/slurm/slurmctld.log shows "
               "'Munge decode failed: Rewound credential', ssh {node} chronyc tracking shows the offset and timedatectl says "
               "'System clock synchronized: no'. Restarting slurmd can't fix time. Fix: ssh {node} chronyc makestep, and the node "
               "returns on its own. Follow-up: check NTP after every BIOS/BMC update and alert on clock offset."),
    "gres-conf": dict(kind="node", level=2, title="Stale gres.conf lists 7 GPUs (config, not hardware)",
        ticket="{node} was re-imaged by the config pipeline and is now DRAINED. The hardware team says all 8 GPUs are fine.",
        answer="sinfo -R: 'gres/gpu count reported lower than configured (7 < 8)'. That is also what a dead GPU (Xid 79) looks "
               "like, so check the hardware first: ssh {node} nvidia-smi -L lists 8 GPUs and dmesg has no Xid. The cause is the "
               "local file: ssh {node} cat /etc/slurm/gres.conf has a hand-written 'File=/dev/nvidia[0-6]' left over from a "
               "debug session, and it overrides AutoDetect=nvml. Fix: ssh {node} \"sed -i 's/nvidia\\[0-6\\]/nvidia[0-7]/' "
               "/etc/slurm/gres.conf\" (or put back 'AutoDetect=nvml'), ssh {node} systemctl restart slurmd, then "
               "scontrol update nodename={node} state=resume. A gres drain never clears on its own."),
    "stuck-cg": dict(kind="node", level=3, title="Job stuck COMPLETING: unkillable process (D state on storage)",
        ticket="Cancelled job {job} has been COMPLETING for 40 minutes and {node} won't take new work.",
        answer="The job's python process on {node} is in D state (uninterruptible I/O wait on the /mnt/vast mount): "
               "ssh {node} ps -eo pid,stat,wchan:32,cmd shows 'D  rpc_wait_bit_killable'. SIGKILL can't touch it, so after "
               "UnkillableStepTimeout slurmctld drained the node with 'Kill task failed'. Fix: check the storage side "
               "(was there a VAST/NFS blip?), then scontrol reboot ASAP nextstate=resume reason=\"unkillable D-state\" {node}. "
               "Don't just resume it: the stuck process still holds the GPUs."),
    "partition-down": dict(kind="cluster", level=1, title="Partition left DOWN after maintenance",
        ticket="No new jobs start in partition gpu, although sinfo shows idle nodes. Job {job} is pending. Running jobs are fine.",
        answer="scontrol show partition gpu says State=DOWN (sinfo AVAIL column: down). A DOWN partition keeps running jobs "
               "but starts nothing new, so squeue shows (PartitionDown). It was set before last night's maintenance and never "
               "reverted. Fix: scontrol update partitionname=gpu state=up. Follow-up: put 'partition up' in the maintenance "
               "closing checklist, or use a MAINT reservation instead of downing the partition."),
    "maint-res": dict(kind="cluster", level=2, title="Stale maintenance reservation blocks long jobs",
        ticket="Customer job {job} (8 nodes, 24h) is pending with ReqNodeNotAvail, but every node is idle. Short test jobs run fine.",
        answer="scontrol show reservation: dc1-maint-psu starts in 2 hours, lasts 6 hours, covers h100-[01-08] (Flags=MAINT). "
               "Slurm won't start a job that would still be running when the reservation begins, so a 24h job waits "
               "(ReqNodeNotAvail, Reserved for maintenance) while short jobs that end before it still run. The PSU work was "
               "cancelled but the reservation wasn't. Fix: confirm with the change calendar, then scontrol delete "
               "reservation=dc1-maint-psu; the job starts. If the maintenance is real, tell the customer to use --time shorter "
               "than the gap, or wait."),
}
# GPU-layer faults that a Slurm drill can inject into gpu/state.json (the ticket comes from the Slurm side).
GPU_DRILLS = {
    "xid79": dict(level=1, ticket="Customer job {job} failed after 3 hours and {node} now shows drain in sinfo. They want to know why and when it's back.",
        answer="sinfo -R: 'gres/gpu count reported lower than configured (7 < 8)': slurmd re-registered with 7 GPUs. ssh {node} "
               "nvidia-smi -L shows 7, dmesg shows Xid 79 (GPU fell off the bus). sacct -j {job} shows FAILED on that node. "
               "Hardware: keep it drained, power-cycle, dcgmi diag -r 3, RMA if it repeats. After the fix: "
               "scontrol update nodename={node} state=resume (a gres drain needs a manual resume)."),
    "fm-mismatch": dict(level=2, ticket="{node} drained itself right after it was re-imaged. Nobody touched Slurm.",
        answer="sinfo -R: 'NHC: check_nv_fabricmanager: nvidia-fabricmanager.service is not active'. NHC (HealthCheckProgram) "
               "drained it. ssh {node} systemctl status nvidia-fabricmanager: failed, driver and Fabric Manager versions differ "
               "(new image). Fix the image to the locked versions (./lab.sh gpu compliance). NHC undrains its own drains "
               "on the next pass once the check passes."),
    "ib-down": dict(level=1, ticket="Job {job} failed with NCCL network errors and {node} is drained. What happened?",
        answer="sinfo -R: 'NHC: check_hw_ib: mlx5_N port 1 state Down'. ssh {node} ibstat shows the port Down/Polling: cable, optic "
               "or switch port. NHC drained it so no new multi-node job lands there. Fix the link; NHC undrains it."),
    "thermal": dict(level=3, ticket="Customer says their 2-node NCCL test (job {job}) is much slower than the acceptance report. Slurm shows everything healthy.",
        answer="Slurm and NHC only see up/down: a throttling GPU isn't a health-check failure, so the node stays in service. "
               "cat slurm-{job}.out shows low busbw. ssh {node} nvidia-smi -q -d PERFORMANCE shows HW Thermal Slowdown on one GPU. "
               "Drain it (scontrol update nodename={node} state=drain reason=\"thermal\"), get DC ops to check airflow, rerun "
               "the ATP before returning it. Lesson: health checks catch dead parts, only benchmarks catch slow ones."),
}


# ---------------------------------------------------------------------------------------------
# Helpers: state, hostlists, time
# ---------------------------------------------------------------------------------------------
def load_state():
    try:
        with open(STATE) as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    for k, v in (("faults", []), ("hidden", False), ("jobs", []), ("next_id", 1001), ("drains", {}), ("log", []),
                 ("parts_down", []), ("reservations", []), ("fixed", {}), ("gpu_injected", [])):
        s.setdefault(k, v)
    return s


def save_state(s):
    s["log"] = s["log"][-300:]
    with open(STATE, "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)
        f.write("\n")


def expand(expr):
    out = []
    for part in re.findall(r"[^,\[]+(?:\[[^\]]*\])?", expr or ""):
        m = re.match(r"(.*)\[(.*)\]$", part)
        if not m:
            out.append(part)
            continue
        for rng in m.group(2).split(","):
            a, _, b = rng.partition("-")
            for i in range(int(a), int(b or a) + 1):
                out.append("%s%0*d" % (m.group(1), len(a), i))
    return out


def compress(nodes):
    nodes = sorted(set(nodes))
    if not nodes:
        return ""
    groups = {}
    for n in nodes:
        m = re.match(r"(.*?)(\d+)$", n)
        groups.setdefault(m.group(1) if m else n, []).append(m.group(2) if m else None)
    out = []
    for pre, nums in groups.items():
        if nums == [None] or len(nums) == 1:
            out.append(pre + (nums[0] or ""))
            continue
        w, ints, rngs = len(nums[0]), sorted(int(x) for x in nums), []
        start = prev = ints[0]
        for i in ints[1:] + [None]:
            if i is not None and i == prev + 1:
                prev = i
                continue
            rngs.append("%0*d" % (w, start) if start == prev else "%0*d-%0*d" % (w, start, w, prev))
            if i is not None:
                start = prev = i
        out.append("%s[%s]" % (pre, ",".join(rngs)))
    return ",".join(out)


def ftime(sec):
    sec = int(max(0, sec))
    d, r = divmod(sec, 86400)
    hh, r = divmod(r, 3600)
    mm, ss = divmod(r, 60)
    if d:
        return "%d-%02d:%02d:%02d" % (d, hh, mm, ss)
    return "%d:%02d:%02d" % (hh, mm, ss) if hh else "%d:%02d" % (mm, ss)


def parse_time(t):
    d = 0
    if "-" in t:
        d, t = t.split("-", 1)
        d = int(d)
        p = [int(x) for x in t.split(":")] + [0, 0]
        return d * 86400 + p[0] * 3600 + p[1] * 60 + p[2]
    p = [int(x) for x in t.split(":")]
    if len(p) == 1:
        return p[0] * 60
    if len(p) == 2:
        return p[0] * 60 + p[1]
    return p[0] * 3600 + p[1] * 60 + p[2]


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t))


def log(s, msg, t=None, who="slurmctld"):
    s["log"].append([t or time.time(), who, msg])


def fault_on(s, node, ftype):
    return next((f for f in s["faults"] if f["type"] == ftype and f.get("node") in (node, None)), None)


def running_alloc(s):
    return {n: j for j in s["jobs"] if j["state"] in ("RUNNING", "COMPLETING") for n in j["nodes"]}


def gpu_view(s, now):
    """gpusim state as Slurm sees it: nodes with a running job are busy, the rest idle."""
    g = gs.load_state()
    alloc = running_alloc(s)
    return dict(g, pods={n: "slurm-job-%d" % j["id"] for n, j in alloc.items() if j["state"] == "RUNNING"})


# ---------------------------------------------------------------------------------------------
# Node health: what slurmd and NHC report
# ---------------------------------------------------------------------------------------------
def gres_reported(s, gst, node, now):
    n = sum(1 for g in range(gs.NGPU) if gs.gpu_state(gst, node, g, now)["present"])
    if fault_on(s, node, "gres-conf"):
        n = min(n, 7)
    return n


def nhc_reasons(gst, node, now):
    out = []
    if gs.has(gst, node, "fm-mismatch"):
        out.append("NHC: check_nv_fabricmanager: nvidia-fabricmanager.service is not active")
    for p in range(gs.NGPU):
        if gs.port_state(gst, node, p, now)["state"] != 4 and not gs.has(gst, node, "ib-flap", p):
            out.append("NHC: check_hw_ib: mlx5_%d port 1 state Down (expected Active, 400 Gb/sec)" % p)
    for g in range(gs.NGPU):
        d = gs.gpu_state(gst, node, g, now)
        if d["remap_fail"]:
            out.append("NHC: check_nv_gpu: GPU %d row remapping failure" % g)
        elif d["remap_pending"]:
            out.append("NHC: check_nv_gpu: GPU %d row remap pending (GPU reset required)" % g)
    return out


def not_responding(s, node):
    return bool(fault_on(s, node, "slurmd-down") or fault_on(s, node, "munge-skew"))


def refresh(s, now=None):
    """Advance the simulated controller: health, sticky drains, job failures, completions, scheduling."""
    now = now or time.time()
    gst = gpu_view(s, now)
    # 1. slurmd registration with fewer GPUs than configured -> sticky drain (needs a manual resume)
    for n in NODES:
        if not_responding(s, n):
            continue
        rep = gres_reported(s, gst, n, now)
        if rep < 8 and not s["drains"].get(n, {}).get("gres"):
            s["drains"][n] = dict(reason="gres/gpu count reported lower than configured (%d < 8)" % rep, user="slurm",
                                  time=now, gres=True)
            log(s, "error: _slurm_rpc_node_registration node=%s: Invalid argument: gres/gpu count reported lower than "
                   "configured (%d < 8)" % (n, rep), now)
            log(s, "error: Setting node %s state to DRAIN with reason:gres/gpu count reported lower than configured "
                   "(%d < 8)" % (n, rep), now)
    # 2. running jobs die when their node crashes or stops responding
    for j in s["jobs"]:
        if j["state"] != "RUNNING":
            continue
        for n in j["nodes"]:
            why = None
            for f in gs.faults_on(gst, n):
                t = f["type"]
                crash_at = f["since"] if gs.FAULTS[t]["crash"] else (f["since"] + 1200 if t == "nvlink" else None)
                if crash_at is not None and j["start"] <= crash_at <= now:
                    why = (crash_at, "FAILED", "1:0", t)
            if not_responding(s, n):
                why = (now, "NODE_FAIL", "0:0", "node not responding")
            if why:
                finish(s, j, why[0], why[1], why[2], gst, cause="%s on %s" % (why[3], n))
                break
    # 3. completions and time limits
    for j in s["jobs"]:
        if j["state"] == "RUNNING":
            end_real = j["start"] + min(j["duration"], j["limit"]) / SPEED
            if now >= end_real:
                st = "TIMEOUT" if j["duration"] > j["limit"] else None
                finish(s, j, end_real, st, "0:15" if st else None, gst)
    # 4. schedule pending jobs (FIFO + backfill, topology-aware)
    schedule(s, now)


def node_state(s, n, gst=None, now=None):
    """(sinfo short state, scontrol state, reason) for a node."""
    now = now or time.time()
    gst = gst or gpu_view(s, now)
    alloc = running_alloc(s)
    if not_responding(s, n):
        return "down*", "DOWN+NOT_RESPONDING", "Not responding"
    nhc = nhc_reasons(gst, n, now)
    drain = s["drains"].get(n)
    reason = drain["reason"] if drain else (nhc[0] if nhc else "")
    j = alloc.get(n)
    if j and j["state"] == "COMPLETING":
        return ("drain", "IDLE+COMPLETING+DRAIN", reason) if reason else ("comp", "COMPLETING", "")
    if reason:
        return ("drng", "ALLOCATED+DRAIN", reason) if j else ("drain", "IDLE+DRAIN", reason)
    return ("alloc", "ALLOCATED", "") if j else ("idle", "IDLE", "")


def usable(s, n, gst, now):
    return node_state(s, n, gst, now)[0] == "idle"


def schedule(s, now):
    gst = gpu_view(s, now)
    pending = sorted((j for j in s["jobs"] if j["state"] == "PENDING"), key=lambda j: j["id"])
    blocked_ahead = False
    for j in pending:
        part = PARTS[j["partition"]]
        if j["partition"] in s["parts_down"]:
            j["reason"] = "PartitionDown"
            continue
        cand = [n for n in part["nodes"] if n not in j.get("exclude", [])]
        if j.get("nodelist"):
            cand = [n for n in cand if n in j["nodelist"]]
        healthy = [n for n in cand if node_state(s, n, gst, now)[0] in ("idle", "alloc")]
        if len(healthy) < j["nnodes"]:
            bad = [n for n in cand if n not in healthy]
            j["reason"] = "ReqNodeNotAvail, UnavailableNodes:%s" % compress(bad)
            continue
        res_block = []
        for r in s["reservations"]:
            # the requested time limit is compared with the reservation in wall-clock time, as Slurm does
            if now + j["limit"] > r["start"] and now < r["start"] + r["duration"]:
                res_block += r["nodes"]
        free = [n for n in healthy if usable(s, n, gst, now) and n not in res_block]
        if len([n for n in healthy if n not in res_block]) < j["nnodes"]:
            j["reason"] = "ReqNodeNotAvail, Reserved for maintenance"
            continue
        if len(free) < j["nnodes"]:
            j["reason"] = "Priority" if blocked_ahead else "Resources"
            blocked_ahead = True
            continue
        # pack a job into one rack when it fits (smaller blast radius for a rack power event); the IB fabric itself
        # is rail-optimized, so any placement inside the SU gives the same NCCL bandwidth
        by_leaf = {}
        for n in free:
            by_leaf.setdefault(LEAF[n], []).append(n)
        pick = None
        for leaf in sorted(by_leaf, key=lambda k: len(by_leaf[k])):
            if len(by_leaf[leaf]) >= j["nnodes"]:
                pick = by_leaf[leaf][:j["nnodes"]]
                break
        pick = pick or free[:j["nnodes"]]
        j.update(state="RUNNING", nodes=pick, start=now, reason="None")
        log(s, "sched: Allocate JobId=%d NodeList=%s #CPUs=%d Partition=%s" % (j["id"], compress(pick), 224 * len(pick), j["partition"]), now)


# ---------------------------------------------------------------------------------------------
# Jobs: what they run and what they print
# ---------------------------------------------------------------------------------------------
def body_cmds(j):
    out = []
    for line in j["script"].split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or line.split()[0] in ("export", "module", "cd", "set", "source", "ulimit"):
            continue
        toks = shlex.split(line)
        while toks and toks[0] in ("srun", "mpirun", "time"):
            toks = toks[1:]
            while toks and toks[0].startswith("-"):
                opt = toks.pop(0)
                if "=" not in opt and toks and not toks[0].startswith("-") and opt in ("-N", "-n", "--ntasks-per-node", "-w", "--mpi", "--gpus-per-node", "-np"):
                    toks.pop(0)
        if toks:
            out.append(" ".join(shlex.quote(t) for t in toks))
    return out


def model_duration(j):
    d = 0
    for c in body_cmds(j):
        if "all_reduce_perf" in c:
            d += 300
        elif re.search(r"\bhpl", c):
            d += 540
        elif "dcgmi diag" in c:
            d += 960 if "-r 3" in c else 120
        elif c.startswith("sleep"):
            m = re.match(r"sleep\s+(\d+)", c)
            d += int(m.group(1)) if m else 60
        elif "train" in c:
            d += 10 * 86400
        elif "gdsio" in c:
            d += 420
        else:
            d += 20
    return d or 20


def job_output(j, gst, now):
    lines = []
    multi = j["nnodes"] > 1
    for c in body_cmds(j):
        if "all_reduce_perf" in c and multi:
            saved = gs.NODES
            try:
                gs.NODES = list(j["nodes"])
                st = dict(gst, pods={n: "job" for n in j["nodes"]})
                lines.append(gs.run_one(st, j["nodes"][0], c.replace("-g 8", "-g 1"), now))
            finally:
                gs.NODES = saved
        elif any(k in c for k in ("all_reduce_perf", "hpl", "dcgmi", "gdsio", "nvbandwidth", "nvidia-smi", "ibstat", "lspci")):
            st = dict(gst, pods={})
            for n in j["nodes"]:
                out = gs.run_one(st, n, c, now)
                lines.append(("==> %s <==\n" % n if multi else "") + out)
        elif c.startswith(("hostname", "srun hostname")):
            lines += ["%s\n" % n for n in j["nodes"]]
        elif "train" in c:
            lines.append("[rank0] step 1 loss 10.98 | step 500 loss 4.12 | step 1000 loss 3.47 ... (simulated)\n")
        elif c.startswith("sleep") or c.startswith("echo"):
            lines.append((c[5:] + "\n") if c.startswith("echo") else "")
        else:
            lines.append("%s: simulated, finished\n" % c.split()[0])
    return "".join(lines)


def finish(s, j, t, state, exit_code, gst, cause=None):
    out = job_output(j, gst, t)
    if state is None:
        bad = re.search(r"aborted|FAILED|Test failure|CUDA error|not found|Error:", out)
        state, exit_code = ("FAILED", "1:0") if bad else ("COMPLETED", "0:0")
    if cause:
        out += "slurmstepd: error: *** JOB %d ON %s CANCELLED AT %s DUE TO %s (%s) ***\n" % (
            j["id"], j["nodes"][0], iso(t), "NODE FAILURE" if state == "NODE_FAIL" else "TASK FAILURE", cause)
    if state == "TIMEOUT":
        out += "slurmstepd: error: *** JOB %d ON %s CANCELLED AT %s DUE TO TIME LIMIT ***\n" % (j["id"], j["nodes"][0], iso(t))
    j.update(state=state, end=t, exit=exit_code, output=out)
    log(s, "_job_complete: JobId=%d %s" % (j["id"], "done" if state == "COMPLETED" else "WEXITSTATUS 1 (%s)" % state), t)


def submit(s, opts, script, now, interactive=False):
    part = opts.get("partition") or "gpu"
    if part not in PARTS:
        return None, "sbatch: error: invalid partition specified: %s\nsbatch: error: Batch job submission failed: Invalid partition name specified" % part
    nn = int(opts.get("nodes", 1))
    limit = parse_time(opts["time"]) if opts.get("time") else min(3600, PARTS[part]["maxtime"])
    if limit > PARTS[part]["maxtime"]:
        return None, "sbatch: error: Batch job submission failed: Requested time limit is invalid (missing or exceeds some limit)"
    if nn > len(PARTS[part]["nodes"]):
        return None, "sbatch: error: Batch job submission failed: Node count specification invalid"
    gpn = int(opts.get("gpus", 8))
    if gpn > 8:
        return None, "sbatch: error: Batch job submission failed: Requested node configuration is not available"
    j = dict(id=s["next_id"], name=opts.get("job-name") or "sbatch", user=opts.get("user", USER), account=opts.get("account", "root"),
             partition=part, nnodes=nn, gpus=gpn, limit=limit, script=script, submit=now, state="PENDING", nodes=[],
             reason="None", nodelist=expand(opts.get("nodelist", "")), exclude=expand(opts.get("exclude", "")))
    j["duration"] = int(opts["sim-duration"]) if opts.get("sim-duration") else model_duration(j)
    s["next_id"] += 1
    s["jobs"].append(j)
    log(s, "_slurm_rpc_submit_batch_job: JobId=%d InitPrio=4294901759 usec=212" % j["id"], now)
    return j, None


OPT_ALIASES = {"-N": "nodes", "-p": "partition", "-t": "time", "-J": "job-name", "-w": "nodelist", "-x": "exclude",
               "-A": "account", "-o": "output", "-G": "gpus-total"}


def parse_opts(tokens):
    opts, rest, i = {}, [], 0
    while i < len(tokens):
        t = tokens[i]
        if t in OPT_ALIASES and i + 1 < len(tokens):
            opts[OPT_ALIASES[t]] = tokens[i + 1]
            i += 2
            continue
        m = re.match(r"--([\w-]+)(?:=(.*))?$", t)
        if m and not rest:
            k, v = m.group(1), m.group(2)
            if v is None and k not in ("exclusive", "wrap") and i + 1 < len(tokens):
                v = tokens[i + 1]
                i += 1
            elif k == "wrap" and v is None:
                v = tokens[i + 1]
                i += 1
            opts[k] = v if v is not None else True
        elif re.match(r"-N\d+$", t):
            opts["nodes"] = t[2:]
        else:
            rest.append(t)
        i += 1
    if "gres" in opts:
        m = re.search(r"gpu(?::\w+)?:(\d+)", str(opts["gres"]))
        opts["gpus"] = m.group(1) if m else 8
    if "gpus-per-node" in opts:
        opts["gpus"] = str(opts["gpus-per-node"]).split(":")[-1]
    return opts, rest


def read_script(path):
    for p in (path, os.path.join(HERE, "jobs", os.path.basename(path)), os.path.join(HERE, "..", path)):
        if os.path.isfile(p):
            with open(p) as f:
                return f.read()
    return None


def script_opts(text):
    toks = []
    for line in text.split("\n"):
        if line.startswith("#SBATCH"):
            toks += shlex.split(line[7:])
    return parse_opts(toks)[0]


# ---------------------------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------------------------
def cmd_sinfo(s, args, now):
    gst = gpu_view(s, now)
    states = {n: node_state(s, n, gst, now) for n in NODES}
    if "-R" in args or "--list-reasons" in args:
        rows = {}
        for n, (_, _, r) in states.items():
            if r:
                d = s["drains"].get(n)
                who = "root" if not d else d["user"]
                when = iso(d["time"]) if d else iso(now - 60)
                rows.setdefault((r, who, when), []).append(n)
        out = ["%-56s %-9s %-19s %s" % ("REASON", "USER", "TIMESTAMP", "NODELIST")]
        out += ["%-56s %-9s %-19s %s" % (r[:56], u, t, compress(ns)) for (r, u, t), ns in rows.items()]
        return "\n".join(out) + "\n"
    if "-T" in args or "--reservation" in args:
        out = ["RESV_NAME        STATE           START_TIME             END_TIME     DURATION  NODELIST"]
        for r in s["reservations"]:
            st = "ACTIVE" if r["start"] <= now else "INACTIVE"
            out.append("%-16s %-8s  %s  %s  %10s  %s" % (r["name"], st, iso(r["start"]), iso(r["start"] + r["duration"]),
                                                           ftime(r["duration"]), compress(r["nodes"])))
        return "\n".join(out) + "\n"
    if "-N" in args:
        out = ["%-9s %5s %9s %8s %5s %7s %8s %8s %6s %-11s %s" % ("NODELIST", "NODES", "PARTITION", "STATE", "CPUS", "S:C:T",
                                                                 "MEMORY", "TMP_DISK", "WEIGHT", "AVAIL_FE", "REASON")]
        for n in NODES:
            for p, pd in PARTS.items():
                if n in pd["nodes"]:
                    out.append("%-9s %5d %9s %8s %5d %7s %8d %8d %6d %-11s %s" % (n, 1, p + ("*" if pd["default"] else ""),
                               states[n][0], 224, "2:56:2", 2000000, 0, 1, "h100,ib-ndr", states[n][2] or "none"))
        return "\n".join(out) + "\n"
    out = ["%-9s %5s %10s %6s %6s %s" % ("PARTITION", "AVAIL", "TIMELIMIT", "NODES", "STATE", "NODELIST")]
    want = None
    if "-p" in args:
        want = args[args.index("-p") + 1]
    for p, pd in PARTS.items():
        if want and p != want:
            continue
        groups = {}
        for n in pd["nodes"]:
            groups.setdefault(states[n][0], []).append(n)
        for st, ns in groups.items():
            out.append("%-9s %5s %10s %6d %6s %s" % (p + ("*" if pd["default"] else ""), "down" if p in s["parts_down"] else "up",
                                                     ftime(pd["maxtime"]), len(ns), st, compress(ns)))
    return "\n".join(out) + "\n"


def cmd_squeue(s, args, now):
    jobs = [j for j in s["jobs"] if j["state"] in ("PENDING", "RUNNING", "COMPLETING")]
    if "-u" in args:
        jobs = [j for j in jobs if j["user"] == args[args.index("-u") + 1]]
    if "-p" in args:
        jobs = [j for j in jobs if j["partition"] == args[args.index("-p") + 1]]
    if "--start" in args:
        out = ["%18s %9s %8s %8s %2s %19s %6s %-20s %s" % ("JOBID", "PARTITION", "NAME", "USER", "ST", "START_TIME", "NODES",
                                                             "SCHEDNODES", "NODELIST(REASON)")]
        for j in jobs:
            if j["state"] == "PENDING":
                out.append("%18d %9s %8s %8s %2s %19s %6d %-20s (%s)" % (j["id"], j["partition"], j["name"][:8], j["user"][:8],
                           "PD", "N/A", j["nnodes"], "(null)", j["reason"]))
        return "\n".join(out) + "\n"
    out = ["%18s %9s %8s %8s %2s %10s %6s %s" % ("JOBID", "PARTITION", "NAME", "USER", "ST", "TIME", "NODES", "NODELIST(REASON)")]
    code = {"PENDING": "PD", "RUNNING": "R", "COMPLETING": "CG"}
    for j in sorted(jobs, key=lambda x: x["id"]):
        el = (now - j["start"]) * SPEED if j["state"] == "RUNNING" else (j.get("cg_elapsed", 0) if j["state"] == "COMPLETING" else 0)
        where = compress(j["nodes"]) if j["state"] != "PENDING" else "(%s)" % j["reason"]
        out.append("%18d %9s %8s %8s %2s %10s %6d %s" % (j["id"], j["partition"], j["name"][:8], j["user"][:8], code[j["state"]],
                                                         ftime(el), j["nnodes"], where))
    return "\n".join(out) + "\n"


def cmd_sacct(s, args, now):
    jobs = s["jobs"]
    if "-j" in args:
        ids = [int(x) for x in args[args.index("-j") + 1].split(",")]
        jobs = [j for j in jobs if j["id"] in ids]
    out = ["%12s %10s %10s %10s %10s %8s %10s %s" % ("JobID", "JobName", "Partition", "Account", "State", "ExitCode", "Elapsed", "NodeList"),
           "------------ ---------- ---------- ---------- ---------- -------- ---------- ---------------"]
    for j in jobs:
        if j["state"] == "PENDING":
            el = 0
        elif j["state"] in ("RUNNING",):
            el = (now - j["start"]) * SPEED
        else:
            el = (j.get("end", now) - j.get("start", now)) * SPEED
        out.append("%12d %10s %10s %10s %10s %8s %10s %s" % (j["id"], j["name"][:10], j["partition"], j["account"][:10], j["state"][:10],
                                                             j.get("exit", "0:0"), ftime(el), compress(j["nodes"]) or "None assigned"))
    return "\n".join(out) + "\n"


def cmd_sbatch(s, args, now):
    opts, rest = parse_opts(args)
    if "wrap" in opts:
        script = "#!/bin/bash\n%s\n" % opts["wrap"]
    elif rest:
        script = read_script(rest[0])
        if script is None:
            return "sbatch: error: Unable to open file %s\n" % rest[0]
        so = script_opts(script)
        so.update(opts)
        opts = so
    else:
        return "sbatch: error: no batch script or --wrap given (examples in slurm/jobs/)\n"
    j, err = submit(s, opts, script, now)
    if err:
        return err + "\n"
    schedule(s, now)
    return "Submitted batch job %d\n" % j["id"]


def cmd_srun(s, args, now):
    opts, rest = parse_opts(args)
    if not rest:
        return "srun: fatal: No command given to execute.\n"
    j, err = submit(s, opts, "#!/bin/bash\n%s\n" % " ".join(shlex.quote(x) for x in rest), now, interactive=True)
    if err:
        return err.replace("sbatch", "srun") + "\n"
    j["name"] = rest[0]
    schedule(s, now)
    if j["state"] != "RUNNING":
        return "srun: job %d queued and waiting for resources (%s)\nsrun: (simulated: left in the queue; check squeue, scancel %d)\n" % (
            j["id"], j["reason"], j["id"])
    gst = gpu_view(s, now)
    finish(s, j, now + j["duration"] / SPEED, None, None, gst)
    hdr = "srun: job %d queued and waiting for resources\nsrun: job %d has been allocated resources\n" % (j["id"], j["id"])
    return hdr + j["output"]


def cmd_scancel(s, args, now):
    out = []
    targets = []
    if "-u" in args:
        u = args[args.index("-u") + 1]
        targets = [j for j in s["jobs"] if j["user"] == u and j["state"] in ("PENDING", "RUNNING")]
    else:
        ids = [int(a) for a in args if a.isdigit()]
        targets = [j for j in s["jobs"] if j["id"] in ids]
        for i in ids:
            if not any(j["id"] == i for j in targets):
                out.append("scancel: error: Kill job error on job id %d: Invalid job id specified" % i)
    for j in targets:
        if j["state"] == "COMPLETING":
            out.append("scancel: error: Kill job error on job id %d: Job/step already completing or completed" % j["id"])
        elif j["state"] in ("PENDING", "RUNNING"):
            j.update(state="CANCELLED", end=now, exit="0:15", output=j.get("output", "") +
                     "slurmstepd: error: *** JOB %d CANCELLED AT %s ***\n" % (j["id"], iso(now)))
            log(s, "_slurm_rpc_kill_job: REQUEST_KILL_JOB JobId=%d uid 0" % j["id"], now)
    schedule(s, now)
    return "\n".join(out) + ("\n" if out else "")


def show_node(s, n, now):
    gst = gpu_view(s, now)
    short, long_, reason = node_state(s, n, gst, now)
    alloc = running_alloc(s).get(n)
    d = s["drains"].get(n)
    rep = gres_reported(s, gst, n, now) if not not_responding(s, n) else 8
    lines = ["NodeName=%s Arch=x86_64 CoresPerSocket=56" % n,
             "   CPUAlloc=%d CPUEfctv=224 CPUTot=224 CPULoad=%.2f" % (224 if alloc else 0, 180.3 if alloc else 0.42),
             "   AvailableFeatures=h100,ib-ndr,%s" % LEAF[n],
             "   ActiveFeatures=h100,ib-ndr,%s" % LEAF[n],
             "   Gres=gpu:h100:8(S:0-1)",
             "   NodeAddr=%s NodeHostName=%s Version=%s" % (n, n, VERSION),
             "   OS=Linux %s #88-Ubuntu SMP PREEMPT_DYNAMIC" % gs.node_versions(gst, n)["kernel"],
             "   RealMemory=2000000 AllocMem=%d FreeMem=%d Sockets=2 Boards=1" % (1900000 if alloc else 0, 81234 if alloc else 1951234),
             "   State=%s ThreadsPerCore=2 TmpDisk=0 Weight=1 Owner=N/A MCS_label=N/A" % long_,
             "   Partitions=%s" % ",".join(p for p, pd in PARTS.items() if n in pd["nodes"]),
             "   BootTime=%s SlurmdStartTime=%s" % (iso(gs.boot_time(n)), "None" if not_responding(s, n) else iso(gs.boot_time(n) + 95)),
             "   LastBusyTime=%s ResumeAfterTime=None" % iso(now - 300),
             "   CfgTRES=cpu=224,mem=2000000M,billing=224,gres/gpu=8",
             "   AllocTRES=%s" % ("cpu=224,mem=1900000M,gres/gpu=8" if alloc else ""),
             "   CurrentWatts=0 AveWatts=0"]
    if rep < 8:
        lines.insert(5, "   GresDrain=N/A GresUsed=gpu:h100:0(IDX:N/A)  # slurmd reported gpu:%d" % rep)
    if reason:
        lines.append("   Reason=%s [%s@%s]" % (reason, d["user"] if d else "root", iso(d["time"]) if d else iso(now - 60)))
    return "\n".join(lines) + "\n\n"


def show_job(j, now):
    st = j["state"]
    el = (now - j["start"]) * SPEED if st == "RUNNING" else ((j.get("end", now) - j["start"]) * SPEED if j.get("start") else 0)
    return "\n".join([
        "JobId=%d JobName=%s" % (j["id"], j["name"]),
        "   UserId=%s(1000) GroupId=%s(1000) MCS_label=N/A" % (j["user"], j["user"]),
        "   Priority=4294901759 Nice=0 Account=%s QOS=normal" % j["account"],
        "   JobState=%s Reason=%s Dependency=(null)" % (st, j["reason"] if st == "PENDING" else "None"),
        "   Requeue=1 Restarts=0 BatchFlag=1 Reboot=0 ExitCode=%s" % j.get("exit", "0:0"),
        "   RunTime=%s TimeLimit=%s TimeMin=N/A" % (ftime(el), ftime(j["limit"])),
        "   SubmitTime=%s EligibleTime=%s" % (iso(j["submit"]), iso(j["submit"])),
        "   StartTime=%s EndTime=%s" % (iso(j["start"]) if j.get("start") else "Unknown", iso(j["end"]) if j.get("end") else "Unknown"),
        "   Partition=%s AllocNode:Sid=%s:4242" % (j["partition"], LOGIN),
        "   ReqNodeList=%s ExcNodeList=%s" % (compress(j.get("nodelist", [])) or "(null)", compress(j.get("exclude", [])) or "(null)"),
        "   NodeList=%s" % (compress(j["nodes"]) or "(null)"),
        "   NumNodes=%d NumCPUs=%d NumTasks=%d CPUs/Task=1 ReqB:S:C:T=0:0:*:*" % (j["nnodes"], 224 * j["nnodes"], 8 * j["nnodes"]),
        "   ReqTRES=cpu=%d,mem=%dM,node=%d,billing=%d,gres/gpu=%d" % (224 * j["nnodes"], 1900000 * j["nnodes"], j["nnodes"], 224 * j["nnodes"], j["gpus"] * j["nnodes"]),
        "   TresPerNode=gres/gpu:%d" % j["gpus"],
        "   Command=%s" % ("(wrapped)" if "\n" not in j["script"].strip() or j["script"].count("\n") <= 2 else "slurm/jobs/<script>"),
        "   StdOut=/home/%s/slurm-%d.out" % (j["user"], j["id"]), ""]) + "\n"


def cmd_scontrol(s, args, now):
    if not args:
        return "usage: scontrol show node|job|partition|reservation [name] | update ... | reboot ... | delete reservation=<name>\n"
    sub = args[0]
    if sub == "show" and len(args) >= 2:
        what, name = args[1], (args[2] if len(args) > 2 else None)
        if what.startswith("node"):
            ns = expand(name) if name else NODES
            bad = [n for n in ns if n not in NODES]
            if bad:
                return "Node %s not found\n" % bad[0]
            return "".join(show_node(s, n, now) for n in ns)
        if what.startswith("job"):
            js = [j for j in s["jobs"] if name is None or str(j["id"]) == name]
            if name and not js:
                return "slurm_load_jobs error: Invalid job id specified\n"
            return "".join(show_job(j, now) for j in js) or "No jobs in the system\n"
        if what.startswith("part"):
            out = []
            for p, pd in PARTS.items():
                if name and p != name:
                    continue
                out.append("PartitionName=%s\n   AllowGroups=ALL AllowAccounts=ALL AllowQos=ALL\n   Default=%s QoS=N/A\n"
                           "   MaxNodes=UNLIMITED MaxTime=%s MinNodes=0 LLN=NO\n   Nodes=%s\n   PriorityJobFactor=1 OverSubscribe=EXCLUSIVE\n"
                           "   State=%s TotalCPUs=%d TotalNodes=%d\n   TRES=cpu=%d,mem=%dM,node=%d,gres/gpu=%d\n"
                           % (p, "YES" if pd["default"] else "NO", ftime(pd["maxtime"]), compress(pd["nodes"]),
                              "DOWN" if p in s["parts_down"] else "UP", 224 * len(pd["nodes"]), len(pd["nodes"]),
                              224 * len(pd["nodes"]), 2000000 * len(pd["nodes"]), len(pd["nodes"]), 8 * len(pd["nodes"])))
            return "\n".join(out) or "Partition %s not found\n" % name
        if what.startswith("res"):
            if not s["reservations"]:
                return "No reservations in the system\n"
            return "\n".join("ReservationName=%s StartTime=%s EndTime=%s Duration=%s\n   Nodes=%s NodeCnt=%d CoreCnt=%d "
                             "Features=(null) PartitionName=(null) Flags=MAINT,IGNORE_JOBS,SPEC_NODES\n   TRES=cpu=%d\n"
                             "   Users=root Groups=(null) Accounts=(null) Licenses=(null) State=%s BurstBuffer=(null)\n"
                             "   MaxStartDelay=(null) Comment=%s\n"
                             % (r["name"], iso(r["start"]), iso(r["start"] + r["duration"]), ftime(r["duration"]),
                                compress(r["nodes"]), len(r["nodes"]), 224 * len(r["nodes"]), 224 * len(r["nodes"]),
                                "ACTIVE" if r["start"] <= now else "INACTIVE", r.get("comment", "(null)")) for r in s["reservations"])
        if what == "config":
            return render("slurm.conf")
    if sub == "update":
        kv = dict(a.split("=", 1) for a in args[1:] if "=" in a)
        kv = {k.lower(): v for k, v in kv.items()}
        if "partitionname" in kv:
            p = kv["partitionname"]
            if p not in PARTS:
                return "slurm_update error: Invalid partition name specified\n"
            st = kv.get("state", "").upper()
            if st == "UP" and p in s["parts_down"]:
                s["parts_down"].remove(p)
                s["faults"] = [f for f in s["faults"] if not (f["type"] == "partition-down")]
            elif st in ("DOWN", "INACTIVE") and p not in s["parts_down"]:
                s["parts_down"].append(p)
            log(s, "_update_part: setting state to %s for partition %s" % (st or "?", p), now)
            schedule(s, now)
            return ""
        if "nodename" in kv:
            ns = expand(kv["nodename"])
            st = kv.get("state", "").upper()
            reason = kv.get("reason", "").strip('"')
            msgs = []
            gst = gpu_view(s, now)
            for n in ns:
                if n not in NODES:
                    return "slurm_update error: Invalid node name specified\n"
                if st in ("DRAIN", "DOWN"):
                    if not reason:
                        return "You must specify a reason when DOWNING or DRAINING a node. Request denied\n"
                    s["drains"][n] = dict(reason=reason, user=USER, time=now, gres=False)
                    log(s, "update_node: node %s reason set to: %s" % (n, reason), now)
                    log(s, "update_node: node %s state set to %s" % (n, st), now)
                elif st in ("RESUME", "IDLE", "UNDRAIN"):
                    s["drains"].pop(n, None)
                    log(s, "update_node: node %s state set to IDLE" % n, now)
                    rep = gres_reported(s, gst, n, now)
                    if not_responding(s, n):
                        msgs.append("(%s is still not responding: slurmd can't register, so it stays DOWN*)" % n)
                    elif rep < 8:
                        msgs.append("(%s re-registered with gres/gpu=%d: drained again immediately)" % (n, rep))
                    elif nhc_reasons(gst, n, now):
                        msgs.append("(NHC still fails on %s: %s)" % (n, nhc_reasons(gst, n, now)[0]))
                else:
                    return "Invalid node state specified\n"
            refresh(s, now)
            return "\n".join(msgs) + ("\n" if msgs else "")
        return "scontrol update: specify NodeName= or PartitionName=\n"
    if sub == "reboot":
        rest = [a for a in args[1:] if a.upper() != "ASAP" and "=" not in a]
        if not rest:
            return "scontrol reboot: specify a node list\n"
        for n in expand(rest[-1]):
            if n not in NODES:
                return "Node %s not found\n" % n
            s["faults"] = [f for f in s["faults"] if not (f.get("node") == n and f["type"] in ("stuck-cg",))]
            for j in s["jobs"]:
                if j["state"] == "COMPLETING" and n in j["nodes"]:
                    j.update(state="CANCELLED", end=now, exit="0:9")
            d = s["drains"].get(n)
            if d and not d.get("gres"):
                s["drains"].pop(n)
            log(s, "reboot_job_complete: node %s rebooted and returned to service (nextstate=resume)" % n, now)
        refresh(s, now)
        return "(simulated: node rebooted in ~4 min and came back with nextstate=resume)\n"
    if sub == "delete":
        kv = dict(a.split("=", 1) for a in args[1:] if "=" in a)
        name = kv.get("reservation") or kv.get("ReservationName")
        before = len(s["reservations"])
        s["reservations"] = [r for r in s["reservations"] if r["name"] != name]
        if len(s["reservations"]) == before:
            return "Error deleting the reservation: Requested reservation is invalid\n"
        s["faults"] = [f for f in s["faults"] if f["type"] != "maint-res"]
        log(s, "_slurm_rpc_delete_reservation complete for %s" % name, now)
        schedule(s, now)
        return ""
    return "scontrol: %s not simulated\n" % " ".join(args[:2])


def node_cmd(s, node, line, now):
    """ssh <node> <command>: slurmd, munge, chrony, gres.conf, processes; anything else goes to gpusim."""
    if node not in NODES:
        return "ssh: Could not resolve hostname %s\n" % node
    toks = shlex.split(line)
    c = toks[0] if toks else ""
    a = toks[1:]
    if c == "sudo":
        c, a = (a[0], a[1:]) if a else ("", [])
    joined = " ".join([c] + a)
    down = fault_on(s, node, "slurmd-down")
    skew = fault_on(s, node, "munge-skew")
    if c == "systemctl" and a and a[-1].startswith("slurmd"):
        if a[0] in ("start", "restart"):
            if down:
                s["faults"].remove(down)
                log(s, "Node %s now responding" % node, now)
                log(s, "validate_node_specs: Node %s unexpectedly rebooted boot_time=%d" % (node, int(now)), now)
            if skew:
                log(s, "error: Munge decode failed: Rewound credential", now)
                log(s, "auth_g_verify: REQUEST_NODE_REGISTRATION_STATUS has authentication error: Rewound credential", now)
            refresh(s, now)
            return ""
        if a[0] == "stop":
            s["faults"].append(dict(type="slurmd-down", node=node, since=int(now)))
            return ""
        if a[0] == "status":
            if down:
                return ("o slurmd.service - Slurm node daemon\n     Loaded: loaded (/usr/lib/systemd/system/slurmd.service; enabled)\n"
                        "     Active: inactive (dead) since %s; 1h 4min ago\n   Main PID: 2114 (code=exited, status=0/SUCCESS)\n\n"
                        "%s systemd[1]: Stopping slurmd.service - Slurm node daemon...\n%s systemd[1]: slurmd.service: Deactivated successfully.\n"
                        "%s systemd[1]: Stopped slurmd.service - Slurm node daemon.\n"
                        % (time.strftime("%a %Y-%m-%d %H:%M:%S", time.localtime(down["since"])),
                           *(time.strftime("%b %d %H:%M:%S ", time.localtime(down["since"])) + node for _ in range(3))))
            extra = ""
            if skew:
                extra = ("%s slurmd[3121]: error: Unable to register: Protocol authentication error\n"
                         "%s slurmd[3121]: error: Unable to register: Protocol authentication error\n" % (node, node))
            if fault_on(s, node, "gres-conf"):
                extra += "%s slurmd[3121]: gpu/nvml: _get_system_gpu_list_nvml: 8 GPU system device(s) detected\n" % node
                extra += "%s slurmd[3121]: Gres Name=gpu Type=h100 Count=7 Index=0-6 (from /etc/slurm/gres.conf, overrides AutoDetect)\n" % node
            return ("* slurmd.service - Slurm node daemon\n     Loaded: loaded (/usr/lib/systemd/system/slurmd.service; enabled)\n"
                    "     Active: active (running) since %s\n   Main PID: 3121 (slurmd)\n%s"
                    % (time.strftime("%a %Y-%m-%d %H:%M:%S", time.localtime(now - 3600)), extra))
    if c == "systemctl" and a[:1] == ["status"] and a[-1].startswith("munge"):
        return "* munge.service - MUNGE authentication service\n     Active: active (running) since ...\n"
    if c == "journalctl" and "slurmd" in joined:
        return node_cmd(s, node, "systemctl status slurmd", now)
    if c == "chronyc" and a[:1] == ["tracking"]:
        off = 541.2 if skew else 0.000012
        return ("Reference ID    : A9FE A97B (169.254.169.123)\nStratum         : %d\nSystem time     : %.6f seconds %s of NTP time\n"
                "Last offset     : %+.6f seconds\nLeap status     : %s\n" % (3 if not skew else 0, off, "fast" if skew else "slow",
                off if skew else 0.000004, "Not synchronised" if skew else "Normal"))
    if c == "chronyc" and a[:1] == ["makestep"] or (c == "systemctl" and a[:1] == ["restart"] and "chrony" in joined):
        if skew:
            s["faults"].remove(skew)
            log(s, "Node %s now responding" % node, now)
        refresh(s, now)
        return "200 OK\n" if c == "chronyc" else ""
    if c == "timedatectl":
        return ("               Local time: %s\nSystem clock synchronized: %s\n              NTP service: active\n"
                % (time.strftime("%a %Y-%m-%d %H:%M:%S %Z", time.localtime(now + (541 if skew else 0))), "no" if skew else "yes"))
    if c == "date":
        return time.strftime("%a %b %d %H:%M:%S %Z %Y\n", time.localtime(now + (541 if skew else 0)))
    if c == "cat" and a and a[0].startswith("/etc/slurm/"):
        f = os.path.basename(a[0])
        if f == "gres.conf" and fault_on(s, node, "gres-conf"):
            return ("# Local override written during GPU debugging (2026-10-02, ticket OPS-4471). TODO remove\n"
                    "Name=gpu Type=h100 File=/dev/nvidia[0-6]\n")
        return render(f) if f in CONFIGS else "cat: %s: No such file or directory\n" % a[0]
    if c == "sed" and "gres.conf" in joined:
        g = fault_on(s, node, "gres-conf")
        if g and ("0-7" in joined or "AutoDetect" in joined):
            s["faults"].remove(g)
            return ""
        return "" if not g else "(gres.conf still lists 7 GPUs: check your sed expression)\n"
    if c in ("echo", "printf") and "gres.conf" in joined and ("AutoDetect=nvml" in joined or "0-7" in joined):
        g = fault_on(s, node, "gres-conf")
        if g:
            s["faults"].remove(g)
        return ""
    if c == "rm" and a and a[-1] == "/etc/slurm/gres.conf":
        g = fault_on(s, node, "gres-conf")
        if g:
            s["faults"].remove(g)
        return "(configless: slurmd will fetch gres.conf with AutoDetect=nvml from slurmctld on restart)\n"
    if c == "ps":
        out = ["    PID STAT WCHAN                            CMD", "      1 Ss   ep_poll                          /sbin/init",
               "   3121 Ss   ep_poll                          /usr/sbin/slurmd --systemd"]
        if fault_on(s, node, "stuck-cg"):
            j = next((x for x in s["jobs"] if x["state"] == "COMPLETING" and node in x["nodes"]), None)
            out.append("  %5d D    rpc_wait_bit_killable            python train.py --ckpt /mnt/vast/ckpt (job %s)" % (
                41877, j["id"] if j else "?"))
            out.append("  %5d Ds   rpc_wait_bit_killable            [slurmstepd: [%s.0]]" % (41870, j["id"] if j else "?"))
        return "\n".join(out) + "\n"
    if c == "mount" or c == "df":
        return "vast-vip.dc1.lab:/ckpt on /mnt/vast type nfs (rw,vers=3,proto=rdma,hard,timeo=600)\n" + (
            "(df/ls on /mnt/vast hangs on this node)\n" if fault_on(s, node, "stuck-cg") else "")
    if c == "nhc":
        gst = gpu_view(s, now)
        r = nhc_reasons(gst, node, now)
        return ("ERROR:  nhc:  Health check failed:  %s\n" % r[0].replace("NHC: ", "")) if r else ""
    if c == "reboot":
        return cmd_scontrol(s, ["reboot", node], now)
    gst = gpu_view(s, now)
    out = gs.run_one(gst, node, line, now)
    out = out.replace("kubectl drain %s --ignore-daemonsets --delete-emptydir-data" % node,
                      "scontrol update nodename=%s state=drain reason=burn-in" % node)
    return out.replace("running llm-train", "running a Slurm job").replace("(kubectl drain)", "(scontrol update ... state=drain)")


def cmd_cat_tail(s, cmd, args, now):
    path = args[-1] if args else ""
    if path.endswith("slurmctld.log"):
        lines = ["[%s.%03d] %s" % (iso(t), int(t * 1000) % 1000, m) for t, who, m in s["log"] if who == "slurmctld"]
        if not lines:
            lines = ["[%s.000] slurmctld version %s started on cluster %s" % (iso(now - 86400), VERSION, CLUSTER)]
        n = 10
        if "-n" in args:
            n = int(args[args.index("-n") + 1])
        return "\n".join(lines[-n:] if cmd == "tail" else lines) + "\n"
    m = re.match(r"(?:.*/)?slurm-(\d+)\.out$", path)
    if m:
        j = next((x for x in s["jobs"] if x["id"] == int(m.group(1))), None)
        if not j:
            return "%s: %s: No such file or directory\n" % (cmd, path)
        if j["state"] in ("PENDING",):
            return "%s: %s: No such file or directory (job hasn't started)\n" % (cmd, path)
        if j["state"] == "RUNNING":
            return "(job %d still running: output appears when it finishes, ~%ds)\n" % (
                j["id"], max(1, int(j["start"] + min(j["duration"], j["limit"]) / SPEED - now)))
        return j.get("output", "")
    if path.startswith("/etc/slurm/"):
        f = os.path.basename(path)
        return render(f) if f in CONFIGS else "%s: %s: No such file or directory\n" % (cmd, path)
    if path.startswith("slurm/jobs/") or path.endswith(".sbatch"):
        t = read_script(path)
        return t if t else "%s: %s: No such file or directory\n" % (cmd, path)
    return "%s: %s: No such file or directory\n" % (cmd, path)


HELP = """Simulated Slurm login node (%s, cluster %s, Slurm %s). Commands:
  sinfo [-R] [-N -l] [-T] [-p part]      squeue [-u user] [-p part] [--start]      sacct [-j id]
  sbatch [opts] slurm/jobs/<script>.sbatch | sbatch -N 2 --gres=gpu:8 -t 30 --wrap '<cmd>'
  srun -N 1 --gres=gpu:8 <cmd>           scancel <id> | -u <user>
  scontrol show node|job|partition|reservation|config [name]
  scontrol update nodename=<n> state=drain|resume reason="..."     scontrol update partitionname=<p> state=up|down
  scontrol reboot ASAP nextstate=resume reason="..." <nodes>       scontrol delete reservation=<name>
  cat /etc/slurm/{slurm,gres,topology,cgroup}.conf | /etc/nhc/nhc.conf     tail [-n N] /var/log/slurm/slurmctld.log
  cat slurm-<id>.out                     ls slurm/jobs/
  ssh <node> <cmd>     systemctl status|start|restart slurmd, chronyc tracking|makestep, timedatectl, ps, mount,
                       cat /etc/slurm/gres.conf, nhc, plus every gpusim command (nvidia-smi, dmesg, ibstat, dcgmi, ...)
  pipes: | grep [-i] [-v] [-c] PAT | head | tail | wc -l
"""


def run_one(s, line, now=None):
    now = now or time.time()
    refresh(s, now)
    lex = shlex.shlex(line, posix=True, punctuation_chars="|")
    lex.whitespace_split = True
    toks = list(lex)
    stages, cur = [], []
    for t in toks:
        if t == "|":
            stages.append(cur)
            cur = []
        else:
            cur.append(t)
    stages.append(cur)
    if not stages[0]:
        return ""
    c, a = stages[0][0], stages[0][1:]
    if c == "sudo" and a:
        c, a = a[0], a[1:]
    if c == "sinfo":
        out = cmd_sinfo(s, a, now)
    elif c == "squeue":
        out = cmd_squeue(s, a, now)
    elif c == "sacct":
        out = cmd_sacct(s, a, now)
    elif c == "sbatch":
        out = cmd_sbatch(s, a, now)
    elif c == "srun":
        out = cmd_srun(s, a, now)
    elif c == "scancel":
        out = cmd_scancel(s, a, now)
    elif c == "scontrol":
        out = cmd_scontrol(s, a, now)
    elif c == "ssh":
        if len(a) < 2:
            return "usage: ssh <node> <command>   (interactive ssh isn't simulated; use ./lab.sh gpu ssh <node> for a node shell)\n"
        node_line = " ".join(shlex.quote(x) for x in a[1:]) if len(a) > 2 else a[1]
        out = node_cmd(s, a[0], node_line, now)
    elif c in ("cat", "tail", "less", "more"):
        out = cmd_cat_tail(s, "tail" if c == "tail" else "cat", a, now)
    elif c == "ls" and a and "jobs" in a[0]:
        out = "\n".join(sorted(os.listdir(os.path.join(HERE, "jobs")))) + "\n"
    elif c == "hostname":
        out = LOGIN + "\n"
    elif c == "help":
        out = HELP % (LOGIN, CLUSTER, VERSION)
    else:
        return "%s: command not simulated here (try 'help')\n" % c
    for st in stages[1:]:
        out = gs.pipe(out, st)
    return out


# ---------------------------------------------------------------------------------------------
# Config files (rendered; the same text cat /etc/slurm/... shows)
# ---------------------------------------------------------------------------------------------
CONFIGS = ("slurm.conf", "gres.conf", "topology.conf", "cgroup.conf", "nhc.conf")


def render(name):
    nl = compress(NODES)
    if name == "slurm.conf":
        return """# slurm.conf for %(c)s: 8x Dell XE9680 (8x H100 SXM5, 8x ConnectX-7 NDR each).
# Generated by slurm/slurmsim.py render. On a real cluster this lives on the controller only:
# configless mode (SlurmctldParameters=enable_configless) lets every slurmd fetch it at start-up.
ClusterName=%(c)s
SlurmctldHost=%(ctld)s
SlurmctldParameters=enable_configless
AuthType=auth/munge
CredType=cred/munge
SlurmUser=slurm
StateSaveLocation=/var/spool/slurmctld
SlurmdSpoolDir=/var/spool/slurmd

# Scheduling: whole GPUs and cores are trackable resources (TRES); backfill lets short jobs fill gaps.
SchedulerType=sched/backfill
SelectType=select/cons_tres
SelectTypeParameters=CR_Core_Memory
GresTypes=gpu
PriorityType=priority/multifactor
AccountingStorageType=accounting_storage/slurmdbd
AccountingStorageTRES=gres/gpu
JobAcctGatherType=jobacct_gather/cgroup

# Process tracking + isolation: a job only sees the GPUs and cores it was given (cgroup.conf).
ProctrackType=proctrack/cgroup
TaskPlugin=task/cgroup,task/affinity

# Network topology (topology.conf, generated from the IB cabling in NetBox).
TopologyPlugin=topology/tree

# Node health: NHC runs every 5 min and drains nodes that fail a check; it undrains its own drains.
HealthCheckProgram=/usr/sbin/nhc
HealthCheckInterval=300
HealthCheckNodeState=ANY,CYCLE
# A node that was DOWN for not responding comes back on its own when slurmd registers with a valid config.
ReturnToService=2
SlurmdTimeout=300
# A job step that can't be killed in 120 s drains the node with reason "Kill task failed".
UnkillableStepTimeout=120
RebootProgram=/usr/sbin/reboot
PrologFlags=Alloc,Contain
Prolog=/etc/slurm/prolog.d/*
Epilog=/etc/slurm/epilog.d/*

NodeName=%(nl)s CPUs=224 Boards=1 SocketsPerBoard=2 CoresPerSocket=56 ThreadsPerCore=2 RealMemory=2000000 Gres=gpu:h100:8 Features=h100,ib-ndr State=UNKNOWN
PartitionName=gpu Nodes=%(nl)s Default=YES MaxTime=2-00:00:00 OverSubscribe=EXCLUSIVE State=UP
PartitionName=debug Nodes=%(last)s Default=NO MaxTime=30:00 State=UP
""" % dict(c=CLUSTER, ctld=CTLD, nl=nl, last=NODES[-1])
    if name == "gres.conf":
        return """# gres.conf: let slurmd discover the GPUs through NVML (count, device files, NUMA/core affinity and
# NVLink links) instead of hand-written File= lines. A hand-written line overrides AutoDetect, so a stale
# one is a classic cause of "gres/gpu count reported lower than configured".
AutoDetect=nvml
# The equivalent explicit form (what AutoDetect finds on an XE9680):
# Name=gpu Type=h100 File=/dev/nvidia[0-3] Cores=0-55
# Name=gpu Type=h100 File=/dev/nvidia[4-7] Cores=56-111
"""
    if name == "topology.conf":
        return """# topology.conf: the InfiniBand fabric as Slurm sees it (topology/tree). Generated from the IB cabling in
# NetBox (./lab.sh netbox render writes netbox/out/topology.conf); never write it by hand.
# Rail-optimized fabric: HCA N of every node goes to rail switch N, so inside one scalable unit every node is
# equally close and placement doesn't matter. With several SUs, the SU (rail group) becomes the unit to pack into.
%s
SwitchName=ib-spine Switches=ib-rail-[0-7]
""" % "\n".join("SwitchName=ib-rail-%d Nodes=%s" % (r, nl) for r in range(8))
    if name == "cgroup.conf":
        return """# cgroup.conf: confine every job to the cores, memory and GPUs it was allocated.
ConstrainCores=yes
ConstrainRAMSpace=yes
ConstrainSwapSpace=yes
# Without ConstrainDevices a job that asked for 2 GPUs could still open all 8 /dev/nvidia* devices.
ConstrainDevices=yes
"""
    if name == "nhc.conf":
        return """# /etc/nhc/nhc.conf: Node Health Check, run by slurmd every HealthCheckInterval.
# A failing check drains the node with reason "NHC: <check>: <message>".
* || check_fs_mount_rw -f /
* || check_fs_mount_rw -t nfs -f /mnt/vast
* || check_ps_service -u root -S slurmd
* || check_hw_cpuinfo 2 112 224
* || check_hw_physmem 2000000000kB 2100000000kB 3%%
# InfiniBand: all 8 compute HCAs Active at NDR (400 Gb/s)
%s
# GPUs: driver loaded, Fabric Manager up, no pending or failed row remaps (site-local checks)
* || check_nv_fabricmanager
* || check_nv_gpu -c 8 -r
# NOT checked here (too slow or needs an idle node): DCGM diag, NCCL, HPL, PCIe width, thermals.
# Those belong to the ATP and to periodic burn-in, not to a 5-minute health check.
""" % "\n".join("* || check_hw_ib 400 mlx5_%d:1" % p for p in range(gs.NGPU))
    return ""


def render_all(outdir):
    os.makedirs(outdir, exist_ok=True)
    for f in CONFIGS:
        with open(os.path.join(outdir, f), "w") as fh:
            fh.write(render(f))
    print("wrote %s to %s" % (", ".join(CONFIGS), outdir))


# ---------------------------------------------------------------------------------------------
# Faults, drills, CLI
# ---------------------------------------------------------------------------------------------
def customer_job(s, now, nodes=8, hours=24, name="pretrain", user="acme-ml", script=None, nodelist=None, start_ago=None):
    opts = {"nodes": nodes, "time": "%d:00:00" % hours if hours < 48 else "2-00:00:00", "job-name": name, "user": user,
            "account": "acme"}
    if nodelist:
        opts["nodelist"] = nodelist
    j, _ = submit(s, opts, script or "#!/bin/bash\n#SBATCH --gres=gpu:8\nsrun python train.py --config llama-70b.yaml\n", now)
    if start_ago is not None:
        j.update(state="RUNNING", nodes=expand(nodelist) if nodelist else NODES[:nodes], start=now - start_ago / SPEED)
    return j


def add_fault(s, ftype, node=None, now=None):
    now = now or time.time()
    f = dict(type=ftype, since=int(now))
    if FAULTS[ftype]["kind"] == "node":
        f["node"] = node or random.choice(NODES)
    s["faults"].append(f)
    if ftype == "partition-down":
        if "gpu" not in s["parts_down"]:
            s["parts_down"].append("gpu")
    elif ftype == "maint-res":
        s["reservations"].append(dict(name="dc1-maint-psu", start=now + 7200, duration=6 * 3600, nodes=list(NODES),
                                      comment="PSU firmware, CHG-2291"))
    elif ftype == "stuck-cg":
        n = f["node"]
        j = customer_job(s, now, nodes=1, hours=12, name="ft-run", nodelist=n, start_ago=3 * 3600)
        j.update(state="COMPLETING", cg_elapsed=3 * 3600, reason="None")
        s["drains"][n] = dict(reason="Kill task failed", user="slurm", time=now - 40 * 60, gres=False)
        log(s, "error: slurmd error running JobId=%d on node(s)=%s: Kill task failed" % (j["id"], n), now - 40 * 60)
        log(s, "drain_nodes: node %s state set to DRAIN" % n, now - 40 * 60)
        f["job"] = j["id"]
    elif ftype == "slurmd-down":
        f["since"] = int(now - 3840)          # stopped during last night's maintenance window
        log(s, "error: Nodes %s not responding" % f["node"], now)
        log(s, "error: Nodes %s not responding, setting DOWN" % f["node"], now)
    elif ftype == "munge-skew":
        for k in range(3):
            log(s, "error: Munge decode failed: Rewound credential", now - k)
            log(s, "auth_g_verify: REQUEST_NODE_REGISTRATION_STATUS has authentication error: Rewound credential", now - k)
        log(s, "error: Nodes %s not responding, setting DOWN" % f["node"], now)
    return f


def fmt(text, node="", job=""):
    return text.format(node=node, job=job)


def drill(s, lvl):
    now = time.time()
    clear(s)
    pool = [k for k, v in FAULTS.items() if v["level"] <= lvl] + [k for k, v in GPU_DRILLS.items() if v["level"] <= lvl]
    t = random.choice(pool)
    node = random.choice(NODES)
    job = ""
    if t in FAULTS:
        f = add_fault(s, t, node, now)
        node = f.get("node", "")
        if t in ("slurmd-down", "munge-skew", "maint-res"):
            job = customer_job(s, now)["id"]
            if t == "maint-res":
                customer_job(s, now, nodes=1, hours=1, name="smoke", user="acme-ml",
                             script="#!/bin/bash\n#SBATCH --gres=gpu:8\nsrun nvidia-smi -L\n")
        elif t == "partition-down":
            job = customer_job(s, now, nodes=2, hours=4, name="nccl-test")["id"]
        elif t == "stuck-cg":
            job = f["job"]
        info = FAULTS[t]
    else:
        g = gs.load_state()
        if t in ("xid79", "ib-down"):
            nl = compress(sorted(set([node] + [n for n in NODES if LEAF[n] == LEAF[node]][:4])))
            j = customer_job(s, now, nodes=len(expand(nl)), hours=24, nodelist=nl, start_ago=3 * 3600)
            job = j["id"]
        elif t == "thermal":
            other = next(n for n in NODES if n != node and LEAF[n] == LEAF[node])
            j = customer_job(s, now, nodes=2, hours=1, name="nccl-2n", nodelist=compress([node, other]),
                             script="#!/bin/bash\n#SBATCH --gres=gpu:8\nsrun all_reduce_perf -b 1M -e 8G -f 4 -g 1\n")
            j.update(state="RUNNING", nodes=[node, other], start=now - 400 / SPEED)
            job = j["id"]
        gf = gs.add_fault(g, t, node, since=now - 600 / SPEED if t != "fm-mismatch" else now)
        g["hidden"] = True
        gs.save_state(g)
        s["gpu_injected"].append([t, node])
        info = GPU_DRILLS[t]
        s["faults"].append(dict(type="gpu:" + t, node=node, since=int(now), target=gf.get("target")))
    s["hidden"] = True
    s["drill"] = dict(type=t, node=node, job=job)
    refresh(s, now)
    return "TICKET (%s): %s" % (time.strftime("%H:%M"), fmt(info["ticket"], node, job))


def clear(s):
    if s.get("gpu_injected"):
        g = gs.load_state()
        g["faults"] = [f for f in g["faults"] if [f["type"], f["node"]] not in s["gpu_injected"]]
        g["hidden"] = False
        gs.save_state(g)
    s.update(faults=[], hidden=False, jobs=[], drains={}, parts_down=[], reservations=[], gpu_injected=[], drill=None)
    log(s, "cleared (lab reset)")


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, a = argv[0], argv[1:]
    s = load_state()
    if cmd == "run":
        out = run_one(s, " ".join(a) if len(a) > 1 else (a[0] if a else "help"))
        save_state(s)
        sys.stdout.write(out)
    elif cmd == "shell":
        try:
            import readline  # noqa: F401
        except ImportError:
            pass
        print("Simulated Slurm login node %s (cluster %s). Type 'help'. Ctrl-D to leave." % (LOGIN, CLUSTER))
        while True:
            try:
                line = input("[%s@%s ~]%s " % (USER, LOGIN, "#" if USER == "root" else "$")).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if line in ("exit", "logout"):
                return 0
            if line:
                s = load_state()
                try:
                    sys.stdout.write(run_one(s, line))
                except Exception as e:  # keep the shell alive
                    print("error: %s" % e)
                save_state(s)
    elif cmd == "render":
        render_all(a[0] if a else os.path.join(HERE, "etc"))
    elif cmd == "faults":
        for k, v in FAULTS.items():
            print("  %-15s %-7s L%d  %s" % (k, v["kind"], v["level"], v["title"]))
        print("  drills also inject these GPU faults and give a Slurm-side ticket: %s" % ", ".join(GPU_DRILLS))
    elif cmd == "add":
        if not a or a[0] not in FAULTS:
            sys.exit("usage: add <type> [node]   (types: %s)" % " ".join(FAULTS))
        if len(a) > 1 and a[1] not in NODES:
            sys.exit("unknown node %s" % a[1])
        f = add_fault(s, a[0], a[1] if len(a) > 1 else None)
        refresh(s)
        save_state(s)
        print("injected %s%s" % (f["type"], (" on " + f["node"]) if "node" in f else ""))
    elif cmd == "drill":
        print(drill(s, int(a[0]) if a else 3))
        save_state(s)
    elif cmd == "reveal":
        d = s.get("drill")
        shown = False
        if d:
            info = FAULTS.get(d["type"]) or GPU_DRILLS.get(d["type"])
            print("%s  [%s]\n  %s\n" % (info.get("title", gs.FAULTS.get(d["type"], {}).get("title", d["type"])), d["type"],
                                       fmt(info["answer"], d["node"], d["job"])))
            shown = True
        for f in s["faults"]:
            if f["type"] in FAULTS and (not d or f["type"] != d["type"]):
                print("%s  [%s]\n  %s\n" % (FAULTS[f["type"]]["title"], f["type"], fmt(FAULTS[f["type"]]["answer"], f.get("node", ""), f.get("job", ""))))
                shown = True
        if not shown:
            print("no active Slurm faults")
    elif cmd == "show":
        if s["hidden"]:
            print("a hidden drill is active. ./lab.sh slurm reveal shows the answer.")
        else:
            for f in s["faults"]:
                print("  %-15s %s" % (f["type"], f.get("node", "cluster")))
            if not s["faults"]:
                print("no active Slurm faults")
    elif cmd == "clear":
        had_gpu = bool(s.get("gpu_injected"))
        clear(s)
        save_state(s)
        print("Slurm faults, jobs and drains cleared%s" % (" (and the GPU faults the drill injected)" if had_gpu else ""))
    elif cmd == "demo":
        now = time.time()
        customer_job(s, now, nodes=4, hours=47, name="pretrain")
        for sc in ("nccl-2node.sbatch", "hpl-node.sbatch"):
            cmd_sbatch(s, [sc], now)
        refresh(s, now)
        save_state(s)
        sys.stdout.write(run_one(s, "squeue"))
    else:
        sys.exit("unknown command %s\n%s" % (cmd, __doc__))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
