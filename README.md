# Talos

Atlas runs Talos recipes and registry synchronization. [Provisioning](https://github.com/alflag-org/provisioning) owns the host configuration, including packages, application deployments and monitoring agents.

## Host operations

Run `host-ctl ACTION HOST` on the controller. The action takes effect immediately.
The host name must select one allocation across all configured providers.
The reviewed recipe supplies the image, components, service bindings and completion
condition. There are no runtime overrides.

| Command | Effect |
| --- | --- |
| `host-ctl create worker01` | Prepare a missing template and VM, apply Provisioning, register monitoring and follow the initial admission policy. |
| `host-ctl start worker01` | Start a stopped VM without admitting traffic. |
| `host-ctl stop worker01` | Shut down gracefully after every member has drained. |
| `host-ctl in worker01` | Check readiness and admit all declared members. |
| `host-ctl out worker01` | Withdraw all members and wait for outstanding work to finish. |
| `host-ctl delete worker01` | Verify ownership, drain, shut down, preserve and verify a backup, delete the VM, unregister monitoring and release the allocation. |

Use `create` again after a failed step. A running host is reconfigured in place.
A stopped VM stays stopped. Repeating `create` preserves an intentional withdrawal.
A preinstalled machine supports `create`, `in` and `out` only.

Deletion requires independent allocation and backup evidence. The recipe remains
in Git. A later `create` must reacquire the reservation and creates a fresh disk.
It does not restore application data.

See [Writing recipes](docs/recipes.md) for the contract and failure handling.
Exit codes are 0 for success, 1 for an operational failure and 2 for invalid
arguments, configuration or credentials.

## Images and providers

| Command | Effect |
| --- | --- |
| `image-ctl status` | List declared image generations, placements, references and observed state. |
| `image-ctl create fedora-45-1-4` | Prepare that generation on every declared provider. |
| `image-ctl delete fedora-45-1-4` | Remove that generation only after all placements pass ownership and dependency checks. |
| `provider-ctl status` | Show all providers. Proxmox reports live resources and quorum. Preinstalled machines show declarations only. |
| `provider-ctl status example-cluster` | Select one provider by alias or cluster name. |
| `registry-ctl sync` | Create and update assets for the configured provider and Location pairs. |

Both status commands print a JSON array. A deployment without image placements
returns `[]`. A host build prepares only its own placement. Deleting a host
always retains the image. See [image recipes](docs/recipes.md#image-recipes)
for upgrade and deletion rules.

## Controller configuration

Provisioning installs Talos in its own Atlas environment, discovers the commands and renders `/etc/talos/config.yml`. This example enables one registry binding.

```yaml
atlas: /home/ops/.local/bin/atlas
providers:
  proxmox:
    type: proxmox
    url: https://pve.example.internal:8006
    cluster: example-cluster
    tls_server_name: pve.example.org
registry:
  url: https://registry.example.org
  locations:
    proxmox: existing-location-slug
```

Keep the cluster identity stable. Use `tls_server_name` only when the connection alias differs from the verified certificate name. All API requests verify TLS. Each Proxmox provider uses its alias for the Atlas secret prefix.

| Operation | Token pair for the example provider |
| --- | --- |
| Status, service operations and registry reads | `proxmox.api_token_id`, `proxmox.api_token_secret` |
| Image import | `proxmox.template_token_id`, `proxmox.template_token_secret` |
| Image deletion | `proxmox.template_delete_token_id`, `proxmox.template_delete_token_secret` |
| VM creation and closing initial admission | `proxmox.vm_token_id`, `proxmox.vm_token_secret` |
| Start and shutdown | `proxmox.power_token_id`, `proxmox.power_token_secret` |
| VM deletion and its graceful shutdown | `proxmox.delete_token_id`, `proxmox.delete_token_secret` |

Require cluster-wide audit visibility for each token. Image status also needs read access to import storage. Reserve full storage visibility and template removal for the image deletion token. Scope additional privileges to the selected operations and resources. Use a single controller and coordinate external writers. The local lock does not serialize changes from the UI, other controllers or a different configuration file. Inspect Proxmox tasks before retrying an uncertain operation. A verified offline clone with the original initialization marker can resume. A configured but stopped guest requires an explicit `host-ctl start HOST`. Retained imports and conflicting guests require inspection.

## Registry synchronization

`registry-ctl sync` reads only the Proxmox aliases listed in `registry.locations`.
Map each to an existing Global Registry Location slug. An empty mapping disables
sync. The command resolves all provider credentials and the Atlas secrets
`global_registry.access_client_id` and `global_registry.access_client_secret`
before contacting either API. It verifies every Location, cluster identity,
quorum and set of changes before the first write.

The command matches nodes and non-template QEMU/LXC guests by external identity,
including their original cluster scope. It creates Devices before Virtual
Machines, updates only managed fields and preserves operator descriptions.
Renames and moves keep the same identity. Missing records are reported and
retained. Each execution reads the current state. A write failure stops
processing. Inspect uncertain results before running sync again.

Resource quantities come from current guest configuration, without pending changes.
Disk capacity is the sum of attached QEMU data disks or LXC managed volumes, rounded
up to MiB. CD-ROM, Cloud-Init, EFI/TPM, unused disks, and LXC bind/device mounts are
excluded. Unknown data disk sizes fail the execution. Diskless guests and LXC guests
without a core limit use `null` for those fields.

## Development

```sh
mise run setup
mise run check
```

CI runs the same Ruff, pytest, and package-build checks. Tests use synthetic data
and local transports. Live API access and synchronization require separate verification.
