#!/bin/bash
# Per-node acceptance through Slurm, the way it's often run before handing a Slurm cluster to a customer:
# one exclusive job per node, so a failing node only fails its own job.
#   for n in h100-0{1..8}; do sbatch -w $n slurm/jobs/atp-node.sbatch; done
#SBATCH --job-name=atp
#SBATCH --nodes=1
#SBATCH --gres=gpu:8
#SBATCH --time=01:00:00
#SBATCH --exclusive
srun nvidia-smi -L
srun dcgmi diag -r 3
srun all_reduce_perf -b 1M -e 8G -f 4 -g 8
srun hpl.sh --dat hpl-8gpu.dat
