# Source of truth: NetBox → MAAS, switches, tenant networks, Slurm

In a GPU data centre nobody types a MAC address, IP or switch-port config twice. The racks, devices, cables, IPs and
tenants live in one source of truth (usually NetBox), and everything else is generated from it. When reality and the
source of truth disagree, a check finds it before a customer does.

`netbox/sot.json` is that source of truth, stored in NetBox's data model: site, racks, devices (serial, rack unit,
status, tenant), interfaces (MAC, IB GUID, MTU), cables, VLANs, prefixes and IPs. It describes the same 14 Dell servers
as `terraform/maas/fleet.tf`, plus 3 Ethernet leafs, 3 OOB switches and 8 InfiniBand rail switches.
`netbox/sot.py` validates it, renders configs from it, and checks it against what the devices see. It needs no
NetBox server: in production the same scripts would read the NetBox API (`pynetbox`) instead of the JSON file.

```bash
./lab.sh netbox validate                 # data checks; render refuses to run if this fails
./lab.sh netbox render                   # write every generated config (list below)
./lab.sh netbox plan && ./lab.sh netbox apply      # diff / push the network intent (simulated controller)
./lab.sh netbox cabling                  # LLDP / ibnetdiscover / Redfish MACs vs NetBox
./lab.sh netbox show h100-03             # one device with its cables and IPs
./lab.sh netbox assign acme-ai 'h100-[01-08]'      # customer onboarding: then render, plan, apply
```

## What render generates

| File | Consumer | From |
|---|---|---|
| `terraform/maas/fleet.auto.tfvars.json` | Terraform → MAAS (`var.fleet_inventory`): iDRAC IP, PXE MAC, rack zone, pool | devices, interfaces, IPs |
| `netbox/out/switches/leaf-*.nvue` | Ethernet leaf port config (Cumulus NVUE syntax): description, MTU, VLAN, PXE native VLAN | cables, tenants |
| `netbox/out/netris.json` | Netris-style intent: per-tenant V-Net (VXLAN VNI, gateway, switch ports) and IB partition (PKey + member GUIDs, for UFM) | tenants, cables, IB GUIDs |
| `netbox/out/topology.conf` | Slurm `topology/tree` | IB cabling |
| `netbox/out/inventory.ini` | Ansible inventory by role, rack and tenant | devices, IPs |

`fleet.auto.tfvars.json` has no comment line because tfvars JSON has no comment syntax. Treat it as generated anyway.

## The flow it models

```
NetBox (sot.json) --validate--> render --> Terraform --> MAAS: enroll by PXE MAC, Redfish power, deploy
                                      \--> plan/apply --> switches (Netris): ports, tenant V-Nets
                                       \-> UFM: IB partitions (PKeys)      \-> Slurm topology, Ansible inventory
reality (LLDP, ibnetdiscover, Redfish inventory) --cabling--> mismatches back to a ticket
```

Customer onboarding is one data change: `assign acme-ai 'h100-[01-08]'`. Then `render` and `plan` show exactly what
moves: four leaf ports go to the tenant VLAN, and 64 HCAs join the tenant's PKey. `apply` pushes it, and the handover
gate in `./lab.sh gpu handover` checks that it was applied.

## Drills (`./lab.sh netbox drill`)

| Fault | Ticket |
|---|---|
| `miscable` | Two IB cables swapped after an HCA replacement. Every link is up, so only the cabling check sees it |
| `wrong-port` | A node gets no PXE/DHCP after a chassis swap: its cable is on a port the generated config doesn't expect |
| `ip-dup` | The nightly render fails: a new jump host was given an IP that's already in use |
| `mac-mismatch` | After a motherboard swap MAAS sees an unknown machine: the PXE MAC changed |

A GPU-layer `ib-down` (`./lab.sh gpu fault ib-down ...`) also shows up in `cabling` as a port with no neighbour.
