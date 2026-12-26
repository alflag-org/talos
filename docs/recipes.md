# Host recipes

A site declares each host once as a `Host(machine, recipe)`. Give a
`ProxmoxProvider` its templates and VM hosts. A `ManagedProvider` accepts
only preinstalled machines with independently verified SMBIOS UUIDs.
For a managed LXC, supply the `Container` in `containers` and its recipe
in `container_recipes`, keyed by guest name.

Set `VM.cpu_model` when guest software requires a particular Proxmox CPU
model such as `x86-64-v3`. The model becomes part of the allocation identity
and must match on reuse. Omit it to inherit the template setting.

Set `VM.root_storage` to place a full clone's boot disk and Cloud-Init
drive on a different storage from the template. The source image stays on
`Template.storage`. The effective destination (`VM.storage`) defaults to
the template storage. Explicitly setting that same storage preserves the
ownership marker. A different value selects a new allocation, never a
migration of an existing guest.

Set `VM.boot_disk` to a `BootDisk` to manage discard, SSD emulation and
the I/O thread on `scsi0`. For example, `BootDisk(discard=True, ssd=True)`
forwards discard requests and presents non-rotating media. Setting
`iothread=True` selects VirtIO SCSI single for the VM. Review any other
SCSI devices before changing the controller.

Talos applies these settings to an offline clone before first boot. It
leaves the template and external volumes unchanged. For an existing VM,
coordinate the disk change with the recipe during maintenance. A mismatch
blocks reuse without rewriting the disk or changing the allocation identity.
Omitting `boot_disk` retains the original VirtIO SCSI controller check and
leaves disk options unmanaged.

For a tagged guest interface, set `VM.vlan_id` to the access VLAN on a
VLAN-aware bridge. Omit it for an untagged interface or a VNet that already
selects the network. The tag is part of the guest identity.

```python
from talos import Host, Machine, ManagedProvider, Recipe, Route, VerifiedHost


class Web(Recipe):
    def configure(self, host: VerifiedHost) -> None:
        configure_web(host.name, host.address, host.machine_id)

    def verify(self, host: VerifiedHost) -> None:
        check_web_endpoint(host.address)


rack = ManagedProvider(
    alias="rack",
    hosts=(
        Host(
            Machine("worker01", "192.0.2.10", "92bd45a2-b69d-4a1f-8fc9-09eeafdd14f6"),
            Web(routes={"queue": Route("queue-routing")}, monitoring="host-monitor"),
        ),
    ),
)
```

Implement the site functions in the calling application. Hooks are trusted Python
and must raise on failure. Keep credentials and raw diagnostics out of exceptions.
Bind configuration to the exact name, address and provider allocation
(`VerifiedHost.external_id`). VMs carry their SMBIOS UUID in `machine_id`.
An LXC carries its MAC in `mac` and has no machine UUID. Talos calls `configure`
once per running host build and `verify` after configuration and on explicit
admission. Hooks run under the same lock as the lifecycle. A direct convergence
command should take `exclusive(lock)` and use `running_uuid(infrastructure, name)`
for a VM. Avoid recursively launching a command that takes the same lock.

Declare all members in `routes`. Use `{}` for a host without service bindings.
`Route` selects an Atlas command. A local HTTP member uses
`HAProxyBinding(socket=..., backend=..., server=..., port=..., health_path=...)`.
The default `on_create="standby"` requires explicit admission. Choosing
`"serving"` requires at least one member. Atlas commands for `monitoring` and VM
`allocation` are checked against the catalog before provider access.
Adapters own their credentials and must never call the lifecycle recursively.

## Site-owned reservations

Hold `exclusive(lock)` across reservation and mutation. In
`with provider_api(provider, secrets) as api`, call
`ensure_image(provider, api, image)` for the chosen placement and
`occupied(provider, api, node)` to collect guest IDs, names, MACs, addresses
and residual volumes. The snapshot includes pending guest settings. Reading
all guest volumes requires complete storage visibility on the cluster.
The inventory service must atomically reserve the name and resources, enforce
request idempotency and serialize competing owners. Talos does not persist
reservations.

Use `host_action(infrastructure, action, name)` under the same lock to dispatch
the confirmed reservation. Both `create` and `verify` return a `VerifiedHost`
after final identity checks. Reserve `create` for incomplete builds and
`verify` for a read-only check of a completed build. Keep the verification
hook read-only for that action. Persist completion only after success.
`status` returns the observed settings and power state. A read failure does
not establish absence.

## Host lifecycle

All providers use [the same host operations](../src/talos/lifecycle.py).
A recipe supplies configuration, verification and membership policy. The
provider handles machine preparation, identity and initial membership evidence.
Give each cluster a unique alias and scope. A VMID can recur on another
cluster. Host names and addresses must be unique across the site.

Creation applies the configuration once, verifies it, checks monitoring when
configured and evaluates initial admission. Explicit admission repeats the
checks. Both paths admit the same set of routes. Withdrawal disables every
route before waiting for drainage. Deletion verifies ownership before
withdrawal and shutdown. A missing guest with confirmed deletion intent
resumes at cleanup. Keep site hooks safe to repeat after a failure.

## Construction and retry

Only a matching offline clone carrying the initialization marker can resume
disk and Cloud-Init setup. Keep routing members disabled and drained before
first boot. Set `VM.mac` to the reserved, locally administered unicast address.
For a new reservation with both bootstrap and allocation callbacks, a fully
configured unbound clone can retry its interrupted first start. The reservation
hook must reject any already bound guest. Pin the bound UUID in
`VM.expected_machine_id` before any subsequent power or provisioning action.

A site's `Recipe.bootstrap(host, api)` runs after binding and before convergence.
For a VM that prints its SSH host keys through cloud-init, call
`cloud_init_host_key(api, host)` at first boot. It reads the complete host
key block on the authenticated Proxmox serial0 console and checks the VM
name, UUID and boot volume before and after the read. The announcement is
not replayed if the console connects late.

`host_public_key(api, node, kind, vmid)` also supports VM images with a
running guest agent and permission to read the host public key file.
For `lxc`, the pinned first-boot image must emit a
line starting with `TALOS-HOST-KEY ` followed by the Ed25519 public key on
the guest console until enrollment. This path requires console access and
refuses shell mode. Pin the returned public key against the verified instance,
confirm it during SSH authentication and reject changed pins. A timeout leaves
the guest available for inspection. Never place host private keys in an image.

For initial admission, the VM description carries the allocation fingerprint
and a pending marker bound to the clone UUID. A failed build can resume this
step. Successful admission closes the marker. Explicit withdrawal closes it
before changing any member, including when withdrawal later fails. Shutdown
also cancels pending admission. Updates check the Proxmox configuration digest
and require VM configuration privileges. A subsequent build preserves the existing membership.
`start` never admits traffic. Use `host-ctl in HOST` to return from maintenance.

## Additional storage

Declare `VM.data_disks` as an ordered tuple of `DataDisk` values from
`scsi1` onwards. Each has a storage, size in GiB and unique serial.
Set `discard`, `ssd` and `iothread` independently. Any I/O thread requires
the single VirtIO SCSI controller. Declare LXC `mounts` with `MountPoint`
values from `mp0` onwards. Use dedicated, non-overlapping guest data paths.
Only Proxmox-managed storage can supply these volumes.

For a VM with an explicit MAC, separate root storage or additional disks, and for
managed containers, `VerifiedHost.volumes` carries slot and volume ID pairs.
Store the IDs before initializing any filesystem. Supply `expected_root_volume`
for the boot disk or root filesystem and `volume_id` for every additional
device on subsequent operations. Talos never formats guest filesystems.
The site must independently confirm new, empty devices before initialization.

Volumes default to `retain=True`, which blocks deletion of the guest.
Only dedicated volumes declared disposable at creation can be deleted
with the guest, after the site has pinned every additional volume ID.

## Externally attached storage

Create the VM with its boot disk first. After attaching a dedicated disk to
`scsi1` outside Talos, declare its exact Proxmox volume ID in the VM field
`external_scsi1`. Refresh the controller before reapplying configuration.
Talos checks the attachment without changing the original clone identity.
A missing or different volume blocks convergence. An allocation with this
field cannot be cloned or deleted by Talos. To verify the additional device
settings on this VM, declare one retained `DataDisk` with the exact same
`volume_id` as `external_scsi1`. This preserves the original VM marker.

## Monitoring

Talos invokes `COMMAND ACTION TARGET HOST ADDRESS` with the full machine
identity. Implement idempotent `register` and `unregister` for that machine only.
The read-only `verify` action must fail unless the registration and telemetry
are current. Creation runs registration and verification after site checks.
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

## Allocation policy

Set `Recipe.allocation` to a Python callable `(action, target, host, address)`
or an Atlas command name. Both receive four strings. Python hooks run under
the calling process's lock and raise on failure. Commands receive the same
arguments and must exit nonzero on failure. The slot is
`CLUSTER/NODE/VMID`. The machine identity adds `/UUID`. Bind it to an
independent allocation record. Never echo the supplied target as proof.
Keep a reservation until cleanup succeeds. All writes must be idempotent.

| Action | Target | Required behavior |
| --- | --- | --- |
| `reserve` | Slot | Reserve the exact host and address. Reject conflicting ownership or incomplete cleanup. |
| `bind` | Machine | Associate the verified UUID with this reservation. Reject unexpected replacement. |
| `authorize` | Slot | Read independent allocation evidence before any withdrawal. |
| `begin-delete` | Machine | Mark the matching stopped machine as `deleting` and return the confirmed record. |
| `release` | Machine | Release only the confirmed allocation after removal and monitoring cleanup. Return evidence in state `released`. |

For `authorize`, `begin-delete` and `release`, return a dictionary with exactly
these fields. Atlas commands print the corresponding JSON object to stdout.

```json
{"target":"demo/node1/110/a7eca24d-bae0-43d7-ace1-612907371697","address":"192.0.2.10","state":"bound"}
```

A live VM requires a matching `bound` or `deleting` record. For a missing VM,
only `deleting` permits cleanup. A missing VM with a `bound` record requires
investigation. Return
`released` with the old identity for completed cleanup, or `absent` with a null
target when no allocation exists. Both are no-ops only if the VM is absent.
Reject stale or conflicting evidence and refuse reuse until release completes.

Before upgrading from 0.3, resolve unfinished deletions and update command
adapters to support `begin-delete`. Backup and restore procedures belong to
the operator. Complete any required backups before requesting deletion.

## Image recipes

An image name identifies one immutable Fedora Cloud x86_64 generation. Each
provider declares its own placement in `ProxmoxProvider.templates`. Reference
that same `Template` from each `VM`. Pass `address` in CIDR form, `dns` as a
tuple of IPv4 addresses and the operator key normalized with `public_key`.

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
declared until `image-ctl delete IMAGE` succeeds. The provider token needs
`Datastore.Allocate` on the image store for complete listings and on the import
store to remove a retained download. Restrict deletion permissions to the managed stores
and template VMIDs. Protection, snapshots, unknown disks, changes, locks,
linked volumes and guest references block deletion. Talos checks the template
again after removing the verified import and confirms absence after deletion.
A missing placement needs no writes. A failed placement can leave earlier
changes in place. Inspect the reported state and rerun the same command.

### Shared Fedora container images

Use `image_name(release, platform, generation)` for new VM and LXC names.
Choose the UTC timestamp once as YYYYMMDDHHMMSS and keep it fixed across
retries. Existing VM ownership markers include their original names.

Declare each `ContainerTemplate` in the provider's `container_images`. The
site supplies a pinned distribution build and recipe digest. Its
`prepare(image, archive)` callback must verify both inputs and write a new
gzip archive at the requested path. Sites can supply an optional
`image_cli` resolver for `image-ctl resolve FAMILY` to print candidate inputs.

Publish with `image-ctl create IMAGE` or let a managed recipe prepare a
missing placement during creation. Talos submits
the archive SHA-256 for Proxmox to verify on upload. Keep the controller's
`state_dir` across releases. Later checks compare the receipt with the
placement and the storage listing's size and ctime. The API cannot attest
the current contents. A missing receipt or changed volume requires inspection.
Deleting a template leaves independent container root filesystems intact.

Set `Container.image` to the published name. With a reviewed local unicast
MAC, `host-ctl create` calls the provider's `container_allocation(action, ct)`
hook to reserve the slot before creation and bind it after boot. On retry,
`resume` must verify the reservation before Talos can start a stopped container.
Raise OperationError on any ownership mismatch. Without a MAC the allocation
is only eligible for `stage`. A managed recipe continues to bootstrap,
configuration, verification and monitoring after binding. Unmanaged legacy
container definitions require a published image and stop at binding.
Container recipes use explicit service admission.

### Registered container operations

For `status`, `start` and `stop`, supply the selected `RegisteredContainer`
in the provider's containers. Derive its address, MAC, node and storage
from reviewed inventory independently of template availability. Talos
checks the live unprivileged Fedora guest, network, Talos marker, root
volume and pending changes. The site's `power` callback must revalidate
registration immediately before a change. Stop uses graceful shutdown
with forced termination disabled. Service withdrawal remains a separate
operator responsibility.

For `delete`, supply the original `Container` and independently verify
the binding in the site's allocation callback. `authorize` must return
`bound` or `deleting`. The container must be stopped with the original
configuration, known disposable volumes, and no snapshots or protection.
The site must durably record `begin-delete` before removal and retain that
intent until `release` finishes. Retry a lost response with the same inputs.
A missing guest can only be released with a recorded deletion and confirmed
absence of its volumes. The shared template is retained.
