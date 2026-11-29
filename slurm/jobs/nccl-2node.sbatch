#!/bin/bash
# Multi-node NCCL all_reduce over InfiniBand: 2 nodes x 8 GPUs = 16 ranks.
# topology/tree places both nodes under one leaf switch when it can.
#SBATCH --job-name=nccl-2n
#SBATCH --nodes=2
#SBATCH --gres=gpu:8
#SBATCH --ntasks-per-node=8
#SBATCH --time=00:30:00
#SBATCH --exclusive
export NCCL_IB_HCA=mlx5_0,mlx5_1,mlx5_2,mlx5_3,mlx5_4,mlx5_5,mlx5_6,mlx5_7
export NCCL_DEBUG=WARN
srun --mpi=pmix all_reduce_perf -b 1M -e 8G -f 4 -g 1
