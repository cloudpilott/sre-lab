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
| `bmc-rollout.yml` | GPU fleet | BMC/BIOS standard rolled out in batches (1 → 3 → rest), drain → password from Vault → apply → reboot → verify → uncordon; stops on the first failure |

**Inventory.** Two sources, both generated, never edited by hand:
- `inventory/lab.yml`: the three lab VMs, written by `./lab.sh ansible setup` from `multipass list` (IPs change).
- `../netbox/out/inventory.ini`: the GPU fleet by role, rack and tenant, rendered from NetBox (`./lab.sh netbox render`).

**The GPU nodes are simulated.** `group_vars/gpu/main.yml` sets a local connection, and each "on the node" command goes through
`gpu/gpusim.py`. On hardware the same tasks run over SSH with the real tools (`nvidia-smi`, `modinfo`, `flint`, ...).

## Run it
```bash
./lab.sh ansible setup     # once: pinned ansible-core/ansible-lint in .ci-venv, an SSH key in .lab-ssh/ (gitignored),
                           # the key added to cp1/w1/w2, inventory, ping
./lab.sh ansible check     # dry run with --diff: what would change. Nothing is changed.
./lab.sh ansible apply     # apply site.yml (or: apply security.yml, apply base.yml --limit w2)
./lab.sh ansible apply     # again: changed=0 proves it's idempotent
./lab.sh ansible gpu       # the GPU fleet against the locked versions
./lab.sh ansible rollout   # BMC standard across the GPU fleet, canary first (see below)
./lab.sh ansible lint      # syntax check + ansible-lint, production profile (CI runs the same)
./lab.sh ansible report    # timing of the last run
```

## Every task is timed
`callback_plugins/step_timer.py` records how long each task took on each host and prints the five slowest at the end
of every run. It also writes `reports/run-<time>.md` and `.json`. On a 100-node site that table shows where the next
hour goes: package installs, a slow mirror, a handler that restarts too much.

## Rolling a risky change: `bmc-rollout.yml`
A BIOS change means a reboot, and a bad one can take out every node at once. So the playbook rolls it like a canary:

```yaml
serial: [1, 3, "100%"]      # 1 node, then 3, then the rest
max_fail_percentage: 0      # any failed host stops the play: later batches are never touched
```

Per node: audit (already compliant → `meta: end_host`, nothing touched), drain (if the node is in Kubernetes;
`throttle: 1`, so a big batch never drains everything at once), rotate the root password from Vault, stage the BIOS and
manager settings over Redfish, reboot, **verify with a fresh audit** (that's what fails the node), uncordon.

```bash
./lab.sh ansible rollout --tags precheck          # audit only: what would change, per node
./lab.sh ansible rollout --skip-tags drain        # cluster down: skip drain/uncordon
./lab.sh ansible rollout --limit h100-05          # one node
./lab.sh ansible rollout --list-tasks             # tags: precheck, drain, remediate, password, verify
```

Drill: `./lab.sh gpu bmc factory`, `./lab.sh gpu bmc add job-fails h100-04`, then `./lab.sh ansible rollout`. The canary
passes, the batch with h100-04 fails at verify, and h100-05..08 are untouched. Find out why from Redfish, fix it
(`./lab.sh gpu bmc` help lists the commands), and run the rollout again: compliant nodes are skipped.

Learned the hard way in this lab: the first version drained 4 nodes in parallel and the k3s API server on cp1 (4 GB)
fell over under the evictions. `throttle: 1` on the drain fixed it. On site, the same goes for a shared PXE/TFTP
server, a firmware repository or the BMC network: limit the parallel steps that hit a shared service.

## Secrets: Ansible Vault
`group_vars/gpu/vault.yml` is encrypted (AES-256) and committed. It holds only `vault_*` variables; `main.yml` maps them
to plain names (`bmc_root_password: "{{ vault_bmc_root_password }}"`), so `grep` finds every use without decrypting.

```bash
./lab.sh ansible vault-init      # once: random vault password in .lab-ssh/vault-pass (gitignored) + vault.yml
./lab.sh ansible vault view      # or: edit, rekey (new vault password: do it when someone leaves the team)
```

- lab.sh passes the password file through `ANSIBLE_VAULT_PASSWORD_FILE` only when it exists. CI doesn't have it and
  doesn't need it: lint and syntax checks don't decrypt.
- The task that uses the password has `no_log: true` (not even `-vvv` prints it), and the password reaches the BMC tool
  on stdin, never on the command line (`ps` would show it).
- On site: the vault password comes from a password manager or a script reading HashiCorp Vault / a cloud KMS
  (`--vault-password-file` can be an executable), never from a file in someone's home directory.

## Safety
- Always `check` first, and read the diff. In a PR, paste the check output.
- sshd is reloaded only after `sshd -t` accepts the config: a typo can't lock you out.
- Anything that reboots or reconfigures many nodes goes through `serial` + `max_fail_percentage` (see `bmc-rollout.yml`).
  On a real site, batch by rack or by failure domain, not by count.
- The SSH key and vault password in `.lab-ssh/` are lab-only and gitignored.
