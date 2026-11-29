# GPU passthrough (VFIO): container mode vs VM mode

A GPU node is in exactly one mode:

| | Container mode | VM mode (passthrough) |
|---|---|---|
| Who owns the GPU | host `nvidia` driver | host `vfio-pci`; the **guest's** `nvidia` driver |
| How the workload gets it | device plugin → `nvidia.com/gpu` → Container Toolkit (CDI) injects `/dev/nvidia*` | libvirt/QEMU `<hostdev>` passes the whole PCIe function to the VM |
| Kubernetes sees | `nvidia.com/gpu: 8` | `nvidia.com/gpu: 0`, `nvidia.com/GH100_H100_SXM5_80GB: 8` (sandbox plugin, for KubeVirt) |
| Node label (GPU Operator) | `nvidia.com/gpu.workload.config=container` | `nvidia.com/gpu.workload.config=vm-passthrough` |
| NVLink fabric | Fabric Manager on the host | Fabric Manager **in the guest** (full passthrough) or in a service VM (shared NVSwitch mode) |
| `nvidia-smi` on the host | 8 GPUs | fails: no driver (expected) |

Lab: `./lab.sh gpu vfio help`. Simulated: Apple Silicon has no VFIO.

## Build a VM-mode host (the checklist)

1. **BIOS** (Dell: `racadm`): `BIOS.ProcSettings.ProcVirtualization=Enabled` (VT-d), SR-IOV on, Above 4G decoding on,
   PCIe ACS on. Apply it as a BIOS profile so a board swap can't reset it.
2. **Kernel command line**: `intel_iommu=on iommu=pt` (MAAS tag `gpu-h100` sets `kernel_opts`). Check `dmesg | grep DMAR`
   for `DMAR: IOMMU enabled`.
3. **IOMMU groups**: every GPU and NVSwitch alone in its group (`iommu-groups`). A group shared with a device the host
   still uses (boot NVMe) can't be passed through.
4. **Bind to vfio-pci early**: `/etc/modprobe.d/vfio.conf` with `options vfio-pci ids=10de:2330,10de:22a3` and
   `softdep nvidia pre: vfio-pci`, then `update-initramfs -u`. Better: don't install the NVIDIA driver on VM-mode hosts at all.
   Check: `lspci -nnk` says `Kernel driver in use: vfio-pci` for all 8 GPUs + 4 NVSwitches.
5. **VM definition**: q35 + OVMF, `host-passthrough` CPU, NUMA matching the host, 8 GPU + 4 NVSwitch `<hostdev managed='yes'>`,
   InfiniBand as SR-IOV VFs for GPUDirect RDMA, and a 64-bit MMIO window big enough for 8x 128 GiB BAR1
   (`-fw_cfg opt/ovmf/X-PciMmio64Mb,string=2097152`).
6. **Guest**: NVIDIA driver + Fabric Manager at the same version; check `nvidia-smi -q` Fabric State `Completed`, then
   `all_reduce_perf -g 8` (~480 GB/s busbw) before handing the VM over.
7. **Kubernetes**: switch modes only through the node label, on an empty node (drain first).

## Symptom → cause

| Symptom | Look at | Likely cause |
|---|---|---|
| `virsh start`: `no iommu_group found` | `dmesg \| grep DMAR`, `ls /sys/kernel/iommu_groups`, `racadm get BIOS.ProcSettings.ProcVirtualization` | VT-d off in the BIOS (often after a board swap) |
| `virsh start`: `group N is not viable` | `iommu-groups` | another device shares the group (ACS off) |
| `virsh start`: `Device or resource busy` on one GPU | `lspci -nnk`, `lsinitramfs ... \| grep vfio`, `systemctl status nvidia-persistenced` | host `nvidia` driver bound it first |
| Guest: GPUs listed, CUDA error 802, Fabric `In Progress` | `virsh dumpxml` (count hostdevs), guest `systemctl status nvidia-fabricmanager` | NVSwitches not passed through |
| Guest: `No devices were found`, dmesg `BAR1 is 0M`, `RmInitAdapter failed` | guest `dmesg`, `virsh dumpxml` | guest MMIO window too small |
| Pods on the node fail: `nvml error: driver not loaded` | node label, `kubectl describe node` allocatable | node moved to VM mode by hand, label never changed |

Never use `pcie_acs_override` in production: it fakes the isolation that keeps one tenant's VM from DMA-ing into another's.
