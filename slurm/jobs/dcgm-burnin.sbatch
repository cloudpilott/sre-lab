#!/bin/bash
# DCGM level-3 diagnostic on one node. Pin it to a node with -w: sbatch -w h100-05 slurm/jobs/dcgm-burnin.sbatch
#SBATCH --job-name=dcgm-r3
#SBATCH --nodes=1
#SBATCH --gres=gpu:8
#SBATCH --time=00:30:00
#SBATCH --exclusive
srun dcgmi diag -r 3
