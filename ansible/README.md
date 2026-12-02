# Ansible: configuration push

The last step of provisioning. MAAS installs the OS and hands over with cloud-init, then Ansible brings every node to
the standard, and keeps it there. This is the same code you'd run on site, kept in Git, reviewed in PRs and linted in CI.

| Playbook | Hosts | What it does |
|---|---|---|
| `base.yml` | lab VMs | kernel settings, unlimited memlock (RDMA/GPUDirect), persistent journal with a size cap, NTP servers, UTC, unattended upgrades kept away from the locked packages (kernel, NVIDIA, OFED) |
| `security.yml` | lab VMs | SSH hardening (drop-in, validated with `sshd -t` before reload), auditd with rules for SSH, sudoers and k8s config, cluster-admin kubeconfig readable by root only |
| `monitoring.yml` | lab VMs | node exporter answering on the host, persistent journal, time synchronised |
| `gpu-standard.yml` | GPU fleet | every node on `gpu/locked-versions.json` (driver, Fabric Manager, OFED, HCA firmware, BIOS, ...), Fabric Manager active, `nvidia_fs` and `nvidia_peermem` loaded |
| `site.yml` | all | the four above, in order |

**Inventory.** Two sources, both generated, never edited by hand:
- `inventory/lab.yml`: the three lab VMs, written by `./lab.sh ansible setup` from `multipass list` (IPs change).
- `../netbox/out/inventory.ini`: the GPU fleet by role, rack and tenant, rendered from NetBox (`./lab.sh netbox render`).

**The GPU nodes are simulated.** `group_vars/gpu.yml` sets a local connection, and each "on the node" command goes through
`gpu/gpusim.py`. On hardware the same tasks run over SSH with the real tools (`nvidia-smi`, `modinfo`, `flint`, ...).

## Run it
```bash
./lab.sh ansible setup     # once: pinned ansible-core/ansible-lint in .ci-venv, an SSH key in .lab-ssh/ (gitignored),
                           # the key added to cp1/w1/w2, inventory, ping
./lab.sh ansible check     # dry run with --diff: what would change. Nothing is changed.
./lab.sh ansible apply     # apply site.yml (or: apply security.yml, apply base.yml --limit w2)
./lab.sh ansible apply     # again: changed=0 proves it's idempotent
./lab.sh ansible gpu       # the GPU fleet against the locked versions
./lab.sh ansible lint      # syntax check + ansible-lint, production profile (CI runs the same)
./lab.sh ansible report    # timing of the last run
```

## Every task is timed
`callback_plugins/step_timer.py` records how long each task took on each host and prints the five slowest at the end
of every run. It also writes `reports/run-<time>.md` and `.json`. On a 100-node site that table shows where the next
hour goes: package installs, a slow mirror, a handler that restarts too much.

## Safety
- Always `check` first, and read the diff. In a PR, paste the check output.
- sshd is reloaded only after `sshd -t` accepts the config: a typo can't lock you out.
- `serial:` and `max_fail_percentage:` are the next things to add for real fleets: one rack at a time, stop on the first failures.
- The SSH key in `.lab-ssh/` is lab-only and gitignored. On site, keys and BMC passwords come from the vault.
