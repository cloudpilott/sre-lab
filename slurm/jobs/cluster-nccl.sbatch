#!/bin/bash
# Full-cluster NCCL: 8 nodes x 8 GPUs = 64 ranks. The last acceptance step before handover.
#SBATCH --job-name=nccl-64
#SBATCH --nodes=8
#SBATCH --gres=gpu:8
#SBATCH --ntasks-per-node=8
#SBATCH --time=01:00:00
#SBATCH --exclusive
srun --mpi=pmix all_reduce_perf -b 1M -e 8G -f 4 -g 1
