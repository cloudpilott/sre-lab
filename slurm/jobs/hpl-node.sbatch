#!/bin/bash
# Single-node HPL (FP64) burn-in: 8 GPUs, P x Q = 4 x 2.
#SBATCH --job-name=hpl
#SBATCH --nodes=1
#SBATCH --gres=gpu:8
#SBATCH --time=00:30:00
#SBATCH --exclusive
srun hpl.sh --dat hpl-8gpu.dat
