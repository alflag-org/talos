# Host recipes

[Provisioning](https://github.com/alflag-org/provisioning) renders the approved
allocations and their operations into `/etc/talos/config.yml`. Each host belongs
to exactly one provider. A Proxmox VM uses its template, cluster, node, VMID and
SMBIOS UUID. A preinstalled machine uses a provider alias and a verified UUID.
A host name selects a declaration. It never authorizes adoption of a guest.

## Definition

The following example is the `operations` field of a VM. In Provisioning,
declare `talos_recipe` and let the controller derive `components` and `dns_zone`.
Command names below refer to site-installed Atlas commands.

```yaml
operations:
  components: [applications, monitoring]
  on_create: serving
  monitoring: host-monitor
  lifecycle: host-allocation
  services:
    web:
      type: haproxy
      socket: /run/haproxy/admin.sock
      backend: web
      server: worker01
      port: 8080
      health_path: /health
    queue:
      type: atlas
      command: queue-routing
```

| Field | Contract |
| --- | --- |
| `services` | Required mapping. Use `{}` only for a host with no members. Every operation uses the entire set. |
| `on_create` | Defaults to `standby`. Select `serving` to admit the declared members on the first successful build. Requires at least one member. |
| `components` | Ordered, unique subset of `applications`, `gameap-daemon`, `monitoring` and one of `dns-recursive` or `dns-authoritative`. Foundation always runs first. |
| `dns_zone` | Absolute zone name for the direct SOA probe required by a DNS component. |
| `monitoring` | Atlas command for registration and health checks. Required for the monitoring component. |
| `lifecycle` | VM allocation and backup command. Required for deletion. |

A managed machine has `uuid`, `address` and `operations`. Omit `lifecycle` for
hardware. The controller validates the selected recipe and checks the required
command names against the Atlas catalog before contacting a provider.
Adapters own their credentials. A nonzero exit aborts the current operation.
Never point an adapter back at Talos or Provisioning.

## Construction and retry

The [Python recipes](../src/talos/recipes.py) use one named `run.step` per
observable result. Keep step names stable and unique. Wrap each mutation in
`run.write` with a callable and its arguments. Read current state, preserve
unmanaged fields, verify the result and fail on conflicting or unknown state.
Run records are diagnostic. No local progress database is needed.

Only a matching offline clone carrying the initialization marker can resume
disk and Cloud-Init setup. Keep routing members disabled and drained before
first boot. Verify SSH host keys independently. A failed SSH verification
leaves the VM available for inspection. Repeat `host-ctl create HOST` after
establishing trust. Provisioning verifies the exact host, address, machine UUID,
Fedora release and component assignment before applying the selected playbook.
A DNS member must answer directly for its assigned zone.

For initial admission, the VM description carries the allocation fingerprint
and a pending marker bound to the clone UUID. A failed build can resume this
step. Successful admission closes the marker. Explicit withdrawal closes it
before changing any member, including when withdrawal later fails. Shutdown
also cancels pending admission. Updates check the Proxmox configuration digest
and require the VM token. A subsequent build preserves the existing membership.
`start` never admits traffic. Use `host-ctl in HOST` to return from maintenance.

## Externally attached storage

Create the VM with its boot disk first. After attaching a dedicated disk to
`scsi1` outside Talos, declare its exact Proxmox volume ID in the VM field
`external_scsi1`. Refresh the controller before reapplying configuration.
Talos checks the attachment without changing the original clone identity.
A missing or different volume blocks convergence. An allocation with this
field cannot be cloned or deleted by Talos. Other extra disks remain disallowed.

## Monitoring

Talos invokes `COMMAND ACTION TARGET HOST ADDRESS` with the full machine
identity. Implement idempotent `register` and `unregister` for that machine only.
The read-only `verify` action must fail unless the registration and telemetry
are current. Creation runs registration and verification after Provisioning.
Explicit admission also requires verification. Unregistration follows confirmed
VM removal. The agent installation alone cannot establish registration.

## Service membership

Admission checks every member before making the first change. Withdrawal
disables new work across the set before waiting for members to drain. Inspect
the failed step on any partial change. Retry the same operation to converge.
No automatic rollback admits traffic.

The HAProxy adapter requires an existing HTTP member on a trusted local Runtime
API socket. It matches backend, server, address and port. Admission requires a
direct HTTP 200 and stable UP status. Withdrawal uses maintenance mode and waits
for zero sessions. Preserve administrative state across HAProxy reloads.

An Atlas adapter receives `ACTION SERVICE EXTERNAL_ID ADDRESS`. The external ID
is `CLUSTER/NODE/VMID` or `PROVIDER/UUID`. The read-only `status` action returns
one JSON object on stdout.

```json
{"service":"queue","target":"rack/92bd45a2-b69d-4a1f-8fc9-09eeafdd14f6","active":false,"drained":true,"healthy":true,"initial":true}
```

Implement idempotent `admit` and `withdraw`. Return from withdrawal only after
new work is blocked. Talos allows 60 seconds for admission and 300 seconds for
drainage. Unknown identity, failed telemetry or ambiguous membership must fail.

Preinstalled machines lack a clone marker. To use `serving`, every adapter must
report the optional boolean `initial` for inactive members. Only a fresh, drained
member can report true. Clear it on admission or explicit withdrawal. An unknown
initial state blocks automatic admission. Use `standby` with HAProxy on hardware.

## Allocation and backup policy

The site command receives `ACTION TARGET HOST ADDRESS`. The slot is
`CLUSTER/NODE/VMID`. The machine identity adds `/UUID`. Bind it to an
independent allocation record. Never echo the supplied target as proof.
Keep a reservation until cleanup succeeds. All writes must be idempotent.

| Action | Target | Required behavior |
| --- | --- | --- |
| `reserve` | Slot | Reserve the exact host and address. Reject conflicting ownership or incomplete cleanup. |
| `bind` | Machine | Associate the verified UUID with this reservation. Reject unexpected replacement. |
| `authorize` | Slot | Check deletion authority and backup prerequisites. Return independent allocation evidence before any withdrawal. |
| `preserve` | Machine | Take or reuse a recoverable backup of the stopped VM. |
| `verify-backup` | Machine | Verify the backup identity, freshness, integrity and recoverability. Return evidence in state `backed-up`. |
| `release` | Machine | Release only the confirmed allocation after removal and monitoring cleanup. Return evidence in state `released`. |

The evidence actions return exactly these fields on stdout.

```json
{"target":"demo/node1/110/a7eca24d-bae0-43d7-ace1-612907371697","address":"192.0.2.10","state":"bound"}
```

A live VM requires a matching `bound` or `backed-up` record. For a missing VM,
only `backed-up` permits cleanup, after fresh backup verification. Return
`released` with the old identity for completed cleanup, or `absent` with a null
target when no allocation exists. Both are no-ops only if the VM is absent.
Reject stale or conflicting evidence and refuse reuse until release completes.

## Image recipes

An image name identifies one immutable Fedora Cloud x86_64 generation. Each
provider declares its own placement in `cloud.templates`. A VM references the
key in `cloud.vms.HOST.template`. The controller renders this example from
[Provisioning](https://github.com/alflag-org/provisioning/blob/master/docs/fedora.md).

```yaml
cloud:
  templates:
    fedora-45-1-4:
      release: 45
      build: "1.4"
      sha256: 50bdc5e70f6a24f540932d15411c1c6ae9fcfa40fb990d876d83c5cc823b2ad0
      node: node1
      storage: fast
      import_storage: local
      vmid: 9000
  vms: {}
```

All placements of a name must agree on release, build and SHA-256. Give the
next build a new name and a free VMID on each target cluster. Keep the old
generation while any recipe uses it. Never change a running host's template
reference to perform an upgrade.

`image-ctl create IMAGE` checks every placement, downloads over verified HTTPS
with the pinned checksum, imports the disk and converts the stopped guest into
a template. A matching template is reused. The template description binds the
placement fingerprint to the observed size and ctime of the verified download.
An interrupted download or import without a matching template requires manual
inspection. Talos never adopts a file by name.

`image-ctl status` reports `missing`, `ready`, `orphan` or `conflict` for each
placement. `hosts` lists declared consumers, even when stopped or absent.
`references` reports current and pending guest references. A null
`linked_volumes` means the token cannot inspect the complete volume list.

Remove host references only after retiring the hosts. Leave image placements
declared until `image-ctl delete IMAGE` succeeds. The deletion token needs
`Datastore.Allocate` on the image store for complete listings and on the import
store to remove a retained download. Restrict this token to the managed stores
and template VMIDs. Protection, snapshots, unknown disks, changes, locks,
linked volumes and guest references block deletion. Talos checks the template
again after removing the verified import and confirms absence after deletion.
A missing placement needs no writes. A failed placement can leave earlier
changes in place. Inspect the reported state and rerun the same command.
