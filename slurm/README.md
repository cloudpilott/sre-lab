# Simulated Slurm on the GPU nodes

The same 8 simulated H100 nodes (`h100-01..08`, from `gpu/gpusim.py`), seen through Slurm instead of Kubernetes.
A GPU cloud gives each customer one or the other on the same hardware. Kubernetes suits inference and platform teams.
Slurm suits training and HPC teams that think in jobs, nodes and partitions.

No VM and no extra RAM: `slurm/slurmsim.py` is one Python file that plays slurmctld, slurmd, NHC and the login node.

```bash
./lab.sh slurm shell                     # [root@login-01 ~]# sinfo, squeue, sbatch, scontrol, ssh h100-03 nvidia-smi ...
./lab.sh slurm run 'sinfo -R'            # one command
./lab.sh slurm demo                      # sample workload: a 4-node training job, 2-node NCCL, HPL
./lab.sh slurm drill 2                   # hidden fault + a customer ticket;  reveal | clear
./lab.sh slurm render                    # slurm.conf, gres.conf, topology.conf, cgroup.conf, nhc.conf -> slurm/etc/
```

## What is real and what is modelled

| Real behaviour | Modelled |
|---|---|
| `sinfo` / `squeue` / `sacct` / `scontrol` output formats, node states (`idle`, `alloc`, `drain`, `drng`, `down*`, `comp`) and pending reasons (`Resources`, `Priority`, `PartitionDown`, `ReqNodeNotAvail, ...`) | No real daemons, no MUNGE keys, no slurmdbd |
| GPU faults from `./lab.sh gpu fault ...` reach Slurm the way they do in real life: a lost GPU makes slurmd register with `gres/gpu` 7 < 8 (a sticky drain that needs a manual resume). Fabric Manager down, an IB port down or a pending row remap make NHC drain the node (NHC lifts its own drains once the check passes) | NHC checks are written into the simulator |
| Jobs run the gpusim tools on their allocated nodes: `cat slurm-<id>.out` shows real-style NCCL / HPL / DCGM output, including faults | Job clock runs 30x faster than the wall clock |
| `ReturnToService=2`, `UnkillableStepTimeout`, `HealthCheckProgram`, `select/cons_tres`, `topology/tree`, `ConstrainDevices` in a realistic `slurm.conf` | Backfill is simplified: FIFO, plus "fits before the reservation" |

The scheduler packs a job into one rack when it fits, which keeps a rack power event from hitting it. The IB fabric is
rail-optimized, so inside one scalable unit node placement doesn't change NCCL bandwidth. `topology.conf` says exactly
that, and `./lab.sh netbox render` generates the same file from the cabling.

## Job scripts (`slurm/jobs/`)

| Script | What it runs |
|---|---|
| `nccl-2node.sbatch` | 16-rank NCCL all_reduce over InfiniBand (`--exclusive`, `--gres=gpu:8`) |
| `hpl-node.sbatch` | single-node HPL burn-in |
| `dcgm-burnin.sbatch` | DCGM diag level 3. Pin it with `sbatch -w h100-05 ...` |
| `atp-node.sbatch` | per-node acceptance through Slurm: `nvidia-smi -L`, DCGM r3, 8-GPU NCCL, HPL |
| `cluster-nccl.sbatch` | 64-rank NCCL across all 8 nodes: the last test before handover |

## Faults

`./lab.sh slurm faults` lists them. A drill picks a Slurm fault, or a GPU fault (`xid79`, `fm-mismatch`, `ib-down`,
`thermal`) with the ticket written from the customer's Slurm point of view.

| Fault | What you see first |
|---|---|
| `slurmd-down` | `down*` in sinfo, 8-node job pending with `ReqNodeNotAvail` |
| `munge-skew` | `down*` that a slurmd restart doesn't fix |
| `gres-conf` | `gres/gpu count reported lower than configured (7 < 8)`, but the GPUs are fine |
| `stuck-cg` | a job stuck in `CG` and the node drained with `Kill task failed` |
| `partition-down` | idle nodes, but nothing starts: `(PartitionDown)` |
| `maint-res` | long jobs pending with `ReqNodeNotAvail, Reserved for maintenance` while short jobs run |

On the node, `ssh <node> <cmd>` supports `systemctl status|start|restart slurmd`, `chronyc tracking|makestep`,
`timedatectl`, `ps`, `mount`, `cat /etc/slurm/gres.conf`, `nhc`, plus every gpusim command (`nvidia-smi`, `dmesg`,
`ibstat`, `dcgmi`, ...). Fixes are real commands, for example `scontrol update nodename=... state=resume`,
`scontrol reboot ASAP nextstate=resume ...` and `scontrol delete reservation=...`.

Drills in `EXERCISES.md`, Level 8.
