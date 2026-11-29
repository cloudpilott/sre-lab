#!/usr/bin/env python3
"""vfiosim - GPU passthrough (VFIO) on the simulated H100 nodes: container mode vs VM mode.

A GPU node runs in one of two modes, never both:
  container  the host loads the NVIDIA driver; the device plugin advertises nvidia.com/gpu to Kubernetes and the
             container toolkit injects /dev/nvidia* into pods (what ./lab.sh gpu models everywhere else)
  vm         the host binds every GPU and NVSwitch to vfio-pci and loads no NVIDIA driver; libvirt/QEMU passes
             the whole PCIe devices to a VM, whose own driver (and Fabric Manager, on HGX) drives them

  status                          mode, driver binding, VM and what Kubernetes sees, per node
  mode <node> vm|container        switch a node (lab.sh also relabels it, cordons it and syncs allocatable)
  host <node> '<cmd>'             a command on the hypervisor host (lspci -nnk, iommu-groups, virsh, dmesg, ...)
  vm <node> '<cmd>'               a command inside the guest VM (nvidia-smi, lspci, dmesg, all_reduce_perf -g 8)
  shell <node>                    interactive host shell; 'virsh console tenant-vm-01' enters the guest
  faults | drill [level] | reveal | show | clear | add <type> <node>

State lives in gpu/state.json (keys vfio, vfio_faults) so gpusim, the exporter's allocatable patch and the ATP
see the same mode. Real passthrough needs an x86 host with an IOMMU: Apple Silicon has no VFIO, so this is
simulated like the rest of the GPU fleet. Standard library only; Python 3.9.
"""
import os
import random
import re
import shlex
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gpusim as gs  # noqa: E402

NVSW_BUS = ["c5", "c6", "c7", "c8"]                     # 4 NVSwitch chips on an HGX H100 8-GPU baseboard
GUEST_BUS = {b: "%02x" % (0x06 + i) for i, b in enumerate(gs.GPU_BUS)}   # PCIe root ports inside the q35 guest
NVSW_GUEST = {b: "%02x" % (0x0e + i) for i, b in enumerate(NVSW_BUS)}
NVME_BUS = "17"                                         # an NVMe drive behind the same PCIe switch as GPU 0
VM = "tenant-vm-01"
GPU_ID, NVSW_ID = "10de:2330", "10de:22a3"
FAB_OK = "Completed"

FAULTS = {
    "iommu-off": dict(level=1, title="VT-d disabled in the BIOS (no IOMMU)",
        ticket="{node} had a motherboard swap and was put back in VM mode. 'virsh start {vm}' now fails.",
        answer="The kernel command line has intel_iommu=on, but dmesg has no 'DMAR: IOMMU enabled' line and "
               "/sys/kernel/iommu_groups is empty: the firmware isn't offering an IOMMU at all. The new board came with "
               "default BIOS settings, so virtualization (VT-d) is off; racadm get BIOS.ProcSettings.ProcVirtualization "
               "says Disabled. Without an IOMMU, VFIO can't isolate the device's DMA, so libvirt refuses ('no iommu_group "
               "found'). Fix: racadm set BIOS.ProcSettings.ProcVirtualization Enabled, create a BIOS job, reboot, check "
               "dmesg for DMAR and the groups, start the VM. Prevent it: apply the BIOS profile (SR-IOV, VT-d, Above 4G) "
               "as part of every board swap, and check it in the ATP."),
    "group-shared": dict(level=2, title="GPU shares its IOMMU group with another device",
        ticket="After a BIOS update on {node}, the VM won't start: 'group {grp} is not viable'.",
        answer="iommu-groups shows GPU 0 ({bus}:00.0) in group {grp} together with the NVMe drive at {nvme}:00.0, which "
               "sits behind the same PCIe switch. The BIOS update reset PCIe ACS (Access Control Services), so the switch "
               "no longer isolates its downstream ports and the kernel puts them in one group. VFIO only passes a whole "
               "group, and the NVMe is still bound to the nvme driver (the host boots from it), so the group isn't "
               "viable. Fix: turn ACS back on in the BIOS (or the PCIe switch firmware setting), reboot, check that each "
               "GPU is alone in its group. Don't use the pcie_acs_override kernel patch in production: it hides the "
               "problem and breaks isolation between VMs."),
    "driver-grab": dict(level=2, title="Host NVIDIA driver grabbed a GPU before vfio-pci",
        ticket="{node} was re-imaged for VM mode. 'virsh start {vm}' fails with 'Device or resource busy' on one GPU.",
        answer="lspci -nnk -s {bus}:00.0 shows 'Kernel driver in use: nvidia' for GPU {t}, while the others say vfio-pci. "
               "The new image still has the NVIDIA driver and nvidia-persistenced, and vfio-pci isn't in the initramfs "
               "(lsinitramfs shows no vfio), so whichever module loads first wins the device, and persistenced keeps it "
               "open, so libvirt can't detach it. Fix: VM-mode hosts don't get the NVIDIA driver at all; or add "
               "'softdep nvidia pre: vfio-pci' to /etc/modprobe.d/vfio.conf, update-initramfs -u, disable "
               "nvidia-persistenced, reboot. Check every GPU and NVSwitch says vfio-pci."),
    "partial-fabric": dict(level=3, title="GPUs passed through without the NVSwitches (no fabric in the guest)",
        ticket="Customer on {vm} ({node}): nvidia-smi shows 8 H100s, but every CUDA program fails with error 802.",
        answer="virsh dumpxml {vm} has 8 GPU hostdevs but none of the 4 NVSwitches ({nvsw}). On an HGX board the GPUs "
               "talk over NVLink through the NVSwitches, and Fabric Manager must train that fabric before CUDA can start: "
               "in the guest nvidia-smi -q shows Fabric State 'In Progress' forever, systemctl status "
               "nvidia-fabricmanager fails ('no NVSwitch devices found'), and CUDA returns 802. Fix (full passthrough): "
               "add the 4 NVSwitch functions as hostdevs, install Fabric Manager in the guest at the guest driver's "
               "version, restart the VM. For VMs smaller than 8 GPUs, use NVIDIA's shared NVSwitch mode: Fabric Manager "
               "runs in a service VM and partitions the fabric."),
    "bar-mmio": dict(level=3, title="Guest firmware MMIO window too small for the GPUs' BAR1",
        ticket="New 8-GPU VM {vm} on {node} boots, but inside it 'nvidia-smi' says 'No devices were found'.",
        answer="Host side is fine (all vfio-pci, VM running). The guest's dmesg shows 'NVRM: BAR1 is 0M @ 0x0' and "
               "'RmInitAdapter failed!' for every GPU. Each H100 has a 128 GiB BAR1 (plus BAR0/BAR3), so 8 GPUs need "
               "over 1 TiB of 64-bit MMIO space, and the OVMF firmware's default 64-bit window is far smaller, so it "
               "can't map the BARs. Fix: give the guest a large MMIO window, e.g. in the libvirt XML "
               "<qemu:commandline> -fw_cfg opt/ovmf/X-PciMmio64Mb,string=2097152 (2 TiB), use a q35 machine type, "
               "restart the VM. Bake it into the VM template for GPU flavors."),
    "stale-plugin": dict(level=1, title="Node in VM mode but Kubernetes still advertises its GPUs",
        ticket="Pods scheduled to {node} fail at start with 'nvidia-container-cli: initialization error: nvml error: driver not loaded'.",
        answer="Someone moved {node} to VM mode by hand (vfio-pci bound, {vm} running) but never changed its node label, "
               "so the GPU Operator still runs the normal device plugin there and Kubernetes still sees nvidia.com/gpu: 8. "
               "The scheduler places GPU pods on it and the container toolkit finds no NVIDIA driver. Fix: label the node "
               "nvidia.com/gpu.workload.config=vm-passthrough (the Operator swaps in the VFIO manager and the sandbox "
               "device plugin, so nvidia.com/gpu drops to 0 and nvidia.com/GH100_H100_SXM5_80GB appears), cordon it for "
               "container work, and delete the stuck pods so they reschedule. Mode changes go through the label, never by hand."),
}


# ---------------------------------------------------------------------------------------------
def load():
    s = gs.load_state()
    s.setdefault("vfio", {})
    s.setdefault("vfio_faults", [])
    s.setdefault("vfio_hidden", False)
    return s


def mode(s, node):
    return (s.get("vfio") or {}).get(node, {}).get("mode", "container")


def vf(s, node, ftype):
    return next((f for f in s.get("vfio_faults", []) if f["node"] == node and f["type"] == ftype), None)


def group_of(g):
    return 40 + g * 3


def driver(s, node, dev):
    """Kernel driver bound to a GPU index (int) or NVSwitch bus (str)."""
    if mode(s, node) != "vm":
        return "nvidia" if isinstance(dev, int) else "nvidia-nvswitch"
    f = vf(s, node, "driver-grab")
    if f and dev == f["target"]:
        return "nvidia"
    return "vfio-pci"


def vm_running(s, node):
    if mode(s, node) != "vm":
        return False
    return not any(vf(s, node, t) for t in ("iommu-off", "group-shared", "driver-grab"))


def start_error(s, node):
    if mode(s, node) != "vm":
        return ("error: Failed to start domain '%s'\nerror: requested operation is not valid: PCI device 0000:%s:00.0 is in use "
                "by driver nvidia, domain (none)\n(the node is in container mode: ./lab.sh gpu vfio mode %s vm)\n" % (VM, gs.GPU_BUS[0], node))
    if vf(s, node, "iommu-off"):
        return ("error: Failed to start domain '%s'\nerror: internal error: qemu unexpectedly closed the monitor: "
                "vfio 0000:%s:00.0: no iommu_group found: Invalid argument\n" % (VM, gs.GPU_BUS[0]))
    if vf(s, node, "group-shared"):
        return ("error: Failed to start domain '%s'\nerror: internal error: qemu unexpectedly closed the monitor: "
                "vfio 0000:%s:00.0: group %d is not viable\nPlease ensure all devices within the iommu_group are bound to "
                "their vfio bus driver.\n" % (VM, gs.GPU_BUS[0], group_of(0)))
    f = vf(s, node, "driver-grab")
    if f:
        return ("error: Failed to start domain '%s'\nerror: Failed to detach PCI device 0000:%s:00.0 from its driver: "
                "Device or resource busy\n" % (VM, gs.GPU_BUS[f["target"]]))
    return None


# ---------------------------------------------------------------------------------------------
# Host commands
# ---------------------------------------------------------------------------------------------
def lspci_nnk(s, node, args):
    sel = None
    if "-s" in args:
        sel = args[args.index("-s") + 1].split(":00")[0].lower().replace("0000:", "")
    out = []
    devs = [(gs.GPU_BUS[g], "3D controller [0302]: NVIDIA Corporation GH100 [H100 SXM5 80GB] [%s] (rev a1)" % GPU_ID,
             "NVIDIA Corporation Device [10de:16c1]", driver(s, node, g), "nvidiafb, nouveau, nvidia_drm, nvidia") for g in range(gs.NGPU)]
    devs += [(b, "Bridge [0680]: NVIDIA Corporation GH100 [H100 NVSwitch] [%s] (rev a1)" % NVSW_ID, "NVIDIA Corporation Device [10de:1796]",
              driver(s, node, b), "nvidia") for b in NVSW_BUS]
    devs += [(gs.HCA_BUS[p], "Infiniband controller [0207]: Mellanox Technologies MT2910 Family [ConnectX-7] [15b3:1021]",
              "Mellanox Technologies Device [15b3:0041]", "mlx5_core", "mlx5_core") for p in range(gs.NGPU)]
    devs.append((NVME_BUS, "Non-Volatile memory controller [0108]: Samsung Electronics Co Ltd NVMe SSD Controller PM174X [144d:a826]",
                 "Dell Device [1028:2241]", "nvme", "nvme"))
    for bus, desc, sub, drv, mods in sorted(devs):
        if sel and bus != sel:
            continue
        out += ["%s:00.0 %s" % (bus, desc), "\tSubsystem: %s" % sub, "\tKernel driver in use: %s" % drv, "\tKernel modules: %s" % mods]
    return "\n".join(out) + "\n"


def iommu_groups(s, node):
    if vf(s, node, "iommu-off"):
        return "(no output: /sys/kernel/iommu_groups/ is empty)\n"
    out = []
    shared = vf(s, node, "group-shared")
    for g in range(gs.NGPU):
        out.append("IOMMU group %d: %s:00.0 3D controller [0302]: NVIDIA Corporation GH100 [H100 SXM5 80GB] [%s]" % (group_of(g), gs.GPU_BUS[g], GPU_ID))
        if g == 0 and shared:
            out.append("IOMMU group %d: %s:00.0 Non-Volatile memory controller [0108]: Samsung Electronics Co Ltd NVMe SSD [144d:a826]" % (group_of(0), NVME_BUS))
    if not shared:
        out.append("IOMMU group 39: %s:00.0 Non-Volatile memory controller [0108]: Samsung Electronics Co Ltd NVMe SSD [144d:a826]" % NVME_BUS)
    for i, b in enumerate(NVSW_BUS):
        out.append("IOMMU group %d: %s:00.0 Bridge [0680]: NVIDIA Corporation GH100 [H100 NVSwitch] [%s]" % (70 + i, b, NVSW_ID))
    for p in range(gs.NGPU):
        out.append("IOMMU group %d: %s:00.0 Infiniband controller [0207]: Mellanox Technologies MT2910 Family [ConnectX-7] [15b3:1021]" % (80 + p, gs.HCA_BUS[p]))
    return "\n".join(sorted(out, key=lambda l: int(l.split()[2].rstrip(":")))) + "\n"


def dumpxml(s, node):
    hostdevs = list(gs.GPU_BUS)
    if not vf(s, node, "partial-fabric"):
        hostdevs += NVSW_BUS
    lines = ["<domain type='kvm' xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>", "  <name>%s</name>" % VM,
             "  <memory unit='GiB'>1800</memory>", "  <vcpu placement='static'>208</vcpu>",
             "  <os firmware='efi'><type arch='x86_64' machine='q35'>hvm</type></os>",
             "  <cpu mode='host-passthrough'><numa><cell id='0' cpus='0-103' memory='900' unit='GiB'/>"
             "<cell id='1' cpus='104-207' memory='900' unit='GiB'/></numa></cpu>", "  <devices>"]
    for b in hostdevs:
        lines.append("    <hostdev mode='subsystem' type='pci' managed='yes'><source><address domain='0x0000' bus='0x%s' "
                     "slot='0x00' function='0x0'/></source></hostdev>" % b)
    lines.append("    <!-- InfiniBand: 8 ConnectX-7 SR-IOV VFs as hostdevs for GPUDirect RDMA (omitted) -->")
    lines.append("  </devices>")
    if not vf(s, node, "bar-mmio"):
        lines += ["  <qemu:commandline>", "    <qemu:arg value='-fw_cfg'/>",
                  "    <qemu:arg value='opt/ovmf/X-PciMmio64Mb,string=2097152'/>", "  </qemu:commandline>"]
    lines.append("</domain>")
    return "\n".join(lines) + "\n"


def host_dmesg(s, node):
    out = ["[    0.000000] Command line: BOOT_IMAGE=/vmlinuz-%s root=UUID=8c1e... ro intel_iommu=on iommu=pt" % gs.KERNEL]
    if not vf(s, node, "iommu-off"):
        out += ["[    0.612001] DMAR: IOMMU enabled", "[    1.204410] DMAR: Intel(R) Virtualization Technology for Directed I/O",
                "[    1.204600] DMAR-IR: Enabled IRQ remapping in x2apic mode"]
    if mode(s, node) == "vm":
        out += ["[    4.880102] VFIO - User Level meta-driver version: 0.3"]
        for g in range(gs.NGPU):
            if driver(s, node, g) == "vfio-pci":
                out.append("[    4.9%05d] vfio-pci 0000:%s:00.0: vgaarb: deactivate vga console" % (g * 11, gs.GPU_BUS[g]))
        f = vf(s, node, "driver-grab")
        if f:
            out += ["[    5.310077] nvidia: loading out-of-tree module taints kernel.",
                    "[    5.402113] nvidia 0000:%s:00.0: enabling device (0000 -> 0002)" % gs.GPU_BUS[f["target"]],
                    "[    5.402300] NVRM: loading NVIDIA UNIX x86_64 Kernel Module  %s" % gs.DRIVER]
        if vm_running(s, node):
            out.append("[  912.004410] vfio-pci 0000:%s:00.0: enabling device (0000 -> 0002)" % gs.GPU_BUS[0])
    return "\n".join(out) + "\n"


def host_cmd(s, node, line):
    toks = shlex.split(line)
    if not toks:
        return ""
    c, a = toks[0], toks[1:]
    if c == "sudo" and a:
        c, a = a[0], a[1:]
    j = " ".join([c] + a)
    vm = mode(s, node) == "vm"
    if c == "cat" and a and a[0] == "/proc/cmdline":
        return "BOOT_IMAGE=/vmlinuz-%s root=UUID=8c1e... ro intel_iommu=on iommu=pt\n" % gs.KERNEL
    if c == "cat" and a and "vfio.conf" in a[0]:
        return ("options vfio-pci ids=%s,%s\n" % (GPU_ID, NVSW_ID)) + ("" if vf(s, node, "driver-grab") else "softdep nvidia pre: vfio-pci\n")
    if c == "lsinitramfs" or (c == "lsinitrd"):
        return "" if vf(s, node, "driver-grab") or not vm else ("usr/lib/modules/%s/kernel/drivers/vfio/pci/vfio-pci.ko.zst\n"
                                                                 "usr/lib/modules/%s/kernel/drivers/vfio/vfio.ko.zst\n" % (gs.KERNEL, gs.KERNEL))
    if c == "dmesg":
        return host_dmesg(s, node)
    if c == "lspci":
        return lspci_nnk(s, node, a)
    if c in ("iommu-groups", "iommu_groups") or (c == "ls" and a and "iommu_groups" in a[-1]):
        if c == "ls":
            return "" if vf(s, node, "iommu-off") else " ".join(str(x) for x in sorted({group_of(g) for g in range(8)} | {39, 70, 71, 72, 73} | set(range(80, 88)))) + "\n"
        return iommu_groups(s, node)
    if c == "lsmod":
        out = []
        if vm:
            out += ["vfio_pci               16384  %d" % (12 if vm_running(s, node) else 0), "vfio_pci_core          94208  1 vfio_pci",
                    "vfio_iommu_type1       49152  %d" % (1 if vm_running(s, node) else 0), "vfio                   69632  4 vfio_pci_core,vfio_iommu_type1,vfio_pci",
                    "kvm_intel             487424  %d" % (208 if vm_running(s, node) else 0)]
        if not vm or vf(s, node, "driver-grab"):
            out += ["nvidia              104857600  %d" % (2 if vm else 64), "nvidia_uvm           4956160  0"]
        return "\n".join(out) + "\n"
    if c == "racadm" and "ProcVirtualization" in j:
        return "[Key=BIOS.Setup.1-1#ProcSettings]\nProcVirtualization=%s\n" % ("Disabled" if vf(s, node, "iommu-off") else "Enabled")
    if c == "racadm" and "Acs" in j or (c == "racadm" and "IntegratedDevices" in j):
        return "[Key=BIOS.Setup.1-1#IntegratedDevices]\nPcieAcs=%s\n" % ("Disabled" if vf(s, node, "group-shared") else "Enabled")
    if c == "virsh":
        sub = a[0] if a else ""
        if sub == "list":
            return " Id   Name           State\n-------------------------------\n" + (
                " 1    %s   running\n" % VM if vm_running(s, node) else (" -    %s   shut off\n" % VM if vm else ""))
        if sub == "start":
            err = start_error(s, node)
            return err or ("error: Domain '%s' is already active\n" % VM)
        if sub == "dumpxml":
            return dumpxml(s, node) if vm else "error: failed to get domain '%s'\n" % VM
        if sub == "console":
            return "(interactive: use ./lab.sh gpu vfio vm %s '<cmd>' or the vfio shell)\n" % node
        if sub == "nodedev-list":
            return "\n".join("pci_0000_%s_00_0" % b for b in sorted(gs.GPU_BUS + NVSW_BUS)) + "\n"
    if c == "systemctl" and a and "persistenced" in a[-1]:
        on = (not vm) or vf(s, node, "driver-grab")
        return "* nvidia-persistenced.service - NVIDIA Persistence Daemon\n     Active: %s\n" % (
            "active (running) since boot" if on else "inactive (dead)  (not installed on VM-mode hosts)")
    if c in ("nvidia-smi", "dcgmi", "nvbandwidth", "gdsio") and vm and not vf(s, node, "driver-grab"):
        return ("NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver. Make sure that the latest NVIDIA "
                "driver is installed and running.\n(expected: in VM mode the host has no NVIDIA driver; the GPUs belong to vfio-pci)\n")
    if c == "nvidia-smi" and vf(s, node, "driver-grab"):   # the one GPU the host driver grabbed
        g = vf(s, node, "driver-grab")["target"]
        return gs.run_one(dict(s, vfio={}, pods={}), node, "nvidia-smi -L").split("\n")[g] + "\n"
    return gs.run_one(s, node, line)


# ---------------------------------------------------------------------------------------------
# Guest (inside the VM) commands
# ---------------------------------------------------------------------------------------------
def guest_state(s, node):
    """gpusim state as the guest sees its GPUs: idle (no k8s pods), with the node's GPU faults."""
    g = dict(s, pods={}, vfio={}, vfio_faults=[])      # inside the guest its own NVIDIA driver owns the GPUs
    if vf(s, node, "partial-fabric"):
        # no NVSwitch in the guest: the fabric never trains (same symptoms as Fabric Manager down, driver unchanged)
        g = dict(g, faults=list(g["faults"]) + [dict(type="fm-mismatch", node=node, since=int(time.time()), fabric_only=True)])
    return g


def remap(text):
    def bus(m):
        b = m.group(2).lower()
        return m.group(1) + (GUEST_BUS.get(b) or NVSW_GUEST.get(b) or b).upper() + m.group(3)
    text = re.sub(r"(0000(?:0000)?:)([0-9a-fA-F]{2})(:00\.0)", bus, text)
    return re.sub(r"\[0x([0-9a-f]{2})\]", lambda m: "[0x%s]" % GUEST_BUS.get(m.group(1), m.group(1)), text)


def vm_cmd(s, node, line):
    if mode(s, node) != "vm":
        return "%s isn't in VM mode: no guest. ./lab.sh gpu vfio mode %s vm\n" % (node, node)
    if not vm_running(s, node):
        return "ssh: connect to host %s port 22: No route to host   (the VM isn't running: check 'virsh start %s' on the host)\n" % (VM, VM)
    toks = shlex.split(line)
    c, a = (toks[0], toks[1:]) if toks else ("", [])
    bar = vf(s, node, "bar-mmio")
    partial = vf(s, node, "partial-fabric")
    if c == "hostname":
        return VM + "\n"
    if c == "lspci":
        out = ["%s:00.0 3D controller: NVIDIA Corporation GH100 [H100 SXM5 80GB] (rev a1)" % GUEST_BUS[b] for b in gs.GPU_BUS]
        if not partial:
            out += ["%s:00.0 Bridge: NVIDIA Corporation GH100 [H100 NVSwitch] (rev a1)" % NVSW_GUEST[b] for b in NVSW_BUS]
        return "\n".join(out) + "\n"
    if c == "dmesg":
        out = ["[    0.000000] DMI: QEMU Standard PC (Q35 + ICH9, 2009), BIOS edk2-stable202402"]
        if bar:
            for b in gs.GPU_BUS:
                out += ["[    6.21%04d] NVRM: BAR1 is 0M @ 0x0 (PCI:0000:%s:00.0)" % (int(b, 16), GUEST_BUS[b]),
                        "[    6.21%04d] NVRM: GPU 0000:%s:00.0: RmInitAdapter failed! (0x22:0x56:742)" % (int(b, 16) + 1, GUEST_BUS[b])]
        else:
            out += ["[    6.100200] NVRM: loading NVIDIA UNIX x86_64 Kernel Module  %s" % gs.DRIVER]
        if partial:
            out.append("[   12.400100] nvidia-nvswitch: No NVSwitch devices found")
        return "\n".join(out) + "\n"
    if c == "systemctl" and a and "fabricmanager" in a[-1]:
        if partial:
            return ("x nvidia-fabricmanager.service - NVIDIA fabric manager service\n     Active: failed (Result: exit-code)\n"
                    "%s nv-fabricmanager[1201]: request to query NVSwitch device information from NVSwitch driver failed\n"
                    "%s nv-fabricmanager[1201]: No NVSwitch devices found. Fabric Manager cannot continue.\n" % (VM, VM))
        return "* nvidia-fabricmanager.service - NVIDIA fabric manager service\n     Active: active (running)\n"
    if bar and c in ("nvidia-smi", "all_reduce_perf", "dcgmi", "nvbandwidth", "hpl.sh"):
        return "No devices were found\n"
    out = gs.run_one(guest_state(s, node), node, line)
    return remap(out).replace(node, VM)


# ---------------------------------------------------------------------------------------------
def status(s):
    rows = ["%-8s %-10s %-28s %-22s %s" % ("NODE", "MODE", "GPU DRIVER (8 GPUs + 4 NVSw)", "VM", "KUBERNETES SEES")]
    for n in gs.NODES:
        m = mode(s, n)
        drv = {}
        for d in list(range(gs.NGPU)) + NVSW_BUS:
            drv[driver(s, n, d)] = drv.get(driver(s, n, d), 0) + 1
        dtxt = ", ".join("%d %s" % (v, k) for k, v in sorted(drv.items()))
        vmtxt = ("%s running" % VM if vm_running(s, n) else "%s shut off" % VM) if m == "vm" else "-"
        ga = gs.status_patch(s, n)["status"]["allocatable"]
        k8s = "nvidia.com/gpu=%s, GH100=%s" % (ga["nvidia.com/gpu"], ga.get("nvidia.com/GH100_H100_SXM5_80GB", "0"))
        rows.append("%-8s %-10s %-28s %-22s %s" % (n, m, dtxt, vmtxt, k8s))
    return "\n".join(rows) + "\n"


def fmt(f, text):
    t = f.get("target", 0)
    return text.format(node=f["node"], vm=VM, t=t, bus=gs.GPU_BUS[t], grp=group_of(0), nvme=NVME_BUS,
                       nvsw=", ".join("%s:00.0" % b for b in NVSW_BUS))


def add(s, ftype, node, target=None):
    if ftype not in FAULTS:
        sys.exit("unknown fault %s (types: %s)" % (ftype, " ".join(FAULTS)))
    if node not in gs.NODES:
        sys.exit("unknown node %s" % node)
    s["vfio"][node] = dict(mode="vm")                    # every passthrough fault lives on a VM-mode host
    f = dict(type=ftype, node=node, since=int(time.time()))
    f["target"] = int(target) if target is not None else (random.randrange(gs.NGPU) if ftype == "driver-grab" else 0)
    s["vfio_faults"] = [x for x in s["vfio_faults"] if x["node"] != node] + [f]
    return f


def shell(node):
    try:
        import readline  # noqa: F401
    except ImportError:
        pass
    where = "host"
    print("Simulated hypervisor host %s. 'help' for commands, 'virsh console %s' to enter the guest, Ctrl-D to leave." % (node, VM))
    while True:
        try:
            line = input("root@%s:~# " % (node if where == "host" else VM)).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if line in ("exit", "logout"):
            if where == "vm":
                where = "host"
                continue
            return
        if line.startswith("virsh console"):
            s = load()
            if vm_running(s, node):
                where = "vm"
                print("Connected to domain '%s'\nEscape character is ^] (here: type exit)" % VM)
            else:
                print("error: domain is not running")
            continue
        if line == "help":
            print(HELP)
            continue
        if line:
            s = load()
            try:
                sys.stdout.write(host_cmd(s, node, line) if where == "host" else vm_cmd(s, node, line))
            except Exception as e:  # keep the shell alive
                print("error: %s" % e)


HELP = """Host:  cat /proc/cmdline | dmesg | grep -e DMAR -e vfio | lspci -nnk [-s 18:00.0] | iommu-groups
       lsmod | grep -e vfio -e nvidia | cat /etc/modprobe.d/vfio.conf | lsinitramfs /boot/initrd.img | grep vfio
       virsh list --all | virsh start tenant-vm-01 | virsh dumpxml tenant-vm-01 | systemctl status nvidia-persistenced
       racadm get BIOS.ProcSettings.ProcVirtualization | racadm get BIOS.IntegratedDevices   nvidia-smi (fails in VM mode)
Guest: nvidia-smi [-L | -q | topo -m] | lspci | dmesg | systemctl status nvidia-fabricmanager | all_reduce_perf -b 1M -e 8G -f 4 -g 8"""


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, a = argv[0], argv[1:]
    s = load()
    if cmd == "status":
        sys.stdout.write(status(s))
    elif cmd == "mode":
        if len(a) < 2 or a[0] not in gs.NODES or a[1] not in ("vm", "container"):
            sys.exit("usage: mode <node> vm|container")
        if a[1] == "vm":
            s["vfio"][a[0]] = dict(mode="vm")
        else:
            s["vfio"].pop(a[0], None)
            s["vfio_faults"] = [f for f in s["vfio_faults"] if f["node"] != a[0]]
        gs.save_state(s)
        print("%s -> %s mode" % (a[0], a[1]))
    elif cmd in ("host", "vm"):
        if len(a) < 2 or a[0] not in gs.NODES:
            sys.exit("usage: %s <node> '<command>'" % cmd)
        line = " ".join(a[1:])
        stages = [x.strip() for x in line.split("|")]
        out = (host_cmd if cmd == "host" else vm_cmd)(s, a[0], stages[0])
        for st in stages[1:]:
            out = gs.pipe(out, shlex.split(st))
        sys.stdout.write(out)
    elif cmd == "shell":
        shell(a[0] if a else "h100-08")
    elif cmd == "faults":
        for k, v in FAULTS.items():
            print("  %-15s L%d  %s" % (k, v["level"], v["title"]))
    elif cmd == "add":
        if len(a) < 2:
            sys.exit("usage: add <type> <node> [gpu]")
        f = add(s, a[0], a[1], a[2] if len(a) > 2 else None)
        s["vfio_hidden"] = False
        gs.save_state(s)
        print("injected %s on %s (node now in VM mode)" % (f["type"], f["node"]))
    elif cmd == "drill":
        lvl = int(a[0]) if a else 3
        s["vfio_faults"] = []
        f = add(s, random.choice([k for k, v in FAULTS.items() if v["level"] <= lvl]), random.choice(gs.NODES))
        s["vfio_hidden"] = True
        gs.save_state(s)
        print("TICKET (%s): %s" % (time.strftime("%H:%M"), fmt(f, FAULTS[f["type"]]["ticket"])))
        print("Investigate: ./lab.sh gpu vfio host %s '<cmd>' | vm %s '<cmd>' | shell %s   (help: ./lab.sh gpu vfio shell, then help)"
              % (f["node"], f["node"], f["node"]))
    elif cmd == "reveal":
        for f in s["vfio_faults"]:
            print("%s  [%s]\n  %s\n" % (FAULTS[f["type"]]["title"], f["type"], fmt(f, FAULTS[f["type"]]["answer"])))
        if not s["vfio_faults"]:
            print("no active passthrough faults")
    elif cmd == "show":
        if s["vfio_hidden"] and s["vfio_faults"]:
            print("a hidden passthrough drill is active: ./lab.sh gpu vfio reveal")
        else:
            for f in s["vfio_faults"]:
                print("  %-15s %s" % (f["type"], f["node"]))
        sys.stdout.write(status(s))
    elif cmd == "clear":
        s["vfio_faults"], s["vfio_hidden"] = [], False
        gs.save_state(s)
        print("passthrough faults cleared (VM-mode nodes stay in VM mode: ./lab.sh gpu vfio mode <node> container)")
    elif cmd == "k8s-label":          # what nvidia.com/gpu.workload.config should say for each node (lab.sh applies it)
        for n in gs.NODES:
            stale = vf(s, n, "stale-plugin")
            print("%s %s" % (n, "vm-passthrough" if mode(s, n) == "vm" and not stale else "container"))
    elif cmd == "vm-nodes":
        print(" ".join(n for n in gs.NODES if mode(s, n) == "vm"))
    else:
        sys.exit("unknown command %s\n%s" % (cmd, __doc__))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
