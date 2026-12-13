# Talos

Atlas runs Talos recipes and registry synchronization. [Provisioning](https://github.com/alflag-org/provisioning) owns the host configuration, including packages, application deployments and monitoring agents.

## Commands

Run the Atlas shims directly on the controller. Use `--help` on any command.
Commands preview by default. Add `--apply` to make changes.

```sh
provider-status
image-prepare fc45
image-prepare fc45 --apply
host-build worker01
host-build worker01 --apply
service-out worker01 web
service-out worker01 web --apply
```

Use `--provider NAME` when several providers are configured and `--config PATH`
to select another configuration file. Names refer to approved allocations in Provisioning.

| Command | Effect |
| --- | --- |
| `provider-status` | Read the selected Proxmox cluster and visible resources. Always read-only. |
| `image-prepare TEMPLATE` | Import a checksum-pinned Fedora Cloud image and convert it into an offline template. |
| `host-create HOST` | Clone, size and configure a new VM. Boot it once. |
| `host-build HOST` | Create the VM if required and delegate host configuration. A managed physical machine starts at configuration. |
| `host-configure HOST` | Delegate to Provisioning without creating or starting a machine. |
| `service-in HOST SERVICE` | Verify readiness and admit one member. |
| `service-out HOST SERVICE` | Withdraw one member and wait for it to drain. The host stays up. |
| `host-start HOST` | Start the VM without admitting traffic. |
| `host-stop HOST` | Shut down the VM after verifying all services are detached and drained. |
| `host-delete HOST` | Verify a stopped VM, detached services and a backup before removal. |
| `host-retire HOST` | Withdraw services, shut down, preserve a backup, delete, unregister and release the reservation. |
| `registry-sync` | Compare Proxmox assets with Global Registry and optionally create or update records. |

A recipe preview reads live state and stops at the first required write or pending wait.
`--apply` reevaluates the recipe from the first step. For `host-delete` and `host-retire`,
also pass `--confirm CLUSTER/NODE/VMID/UUID` using the exact `TARGET` from the preview.
Each step reports its ID and outcome. Only `service-in` admits traffic.

See [Writing recipes](docs/recipes.md) for the Python contract, provider examples, service adapters and retirement requirements.

## Controller configuration

Provisioning installs the pinned package in its own Atlas environment, discovers the commands and renders `/etc/talos/config.yml`. The example below enables auditing.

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
  location: existing-location-slug
```

Keep the cluster identity stable. Use `tls_server_name` only when the connection alias differs from the verified certificate name. All API requests verify TLS. Each Proxmox provider uses its alias for the Atlas secret prefix.

| Operation | Token pair for the example provider |
| --- | --- |
| Preview, status, service checks, configuration and registry reads | `proxmox.api_token_id`, `proxmox.api_token_secret` |
| Image import | `proxmox.template_token_id`, `proxmox.template_token_secret` |
| Create and build | `proxmox.vm_token_id`, `proxmox.vm_token_secret` |
| Start and shutdown | `proxmox.power_token_id`, `proxmox.power_token_secret` |
| Delete and retire | `proxmox.delete_token_id`, `proxmox.delete_token_secret` |

Require cluster-wide audit visibility for each token. Scope additional privileges to the selected operations and resources. Use a single controller and coordinate external writers. The local lock does not serialize changes from the UI, other controllers or a different configuration file. Inspect Proxmox tasks before retrying an uncertain operation. A verified offline clone with the original initialization marker can resume. A configured but stopped guest requires an explicit `host-start HOST --apply`. Retained imports and conflicting guests require inspection.

## Registry synchronization

`registry-sync` compares Proxmox nodes and non-template QEMU/LXC guests with Global
Registry. It matches external identities, so guest renames and moves update the
same asset. LXC guests use Registry's Virtual Machine resource.

```sh
registry-sync
registry-sync --apply
```

The default only reads APIs and displays CREATE, UPDATE, UNCHANGED, and MISSING.
`--apply` creates and updates managed fields, preserving operator descriptions and
other unmanaged data. MISSING records are retained. There is no deletion option.
Each execution fetches current state.

For registry sync, select an existing `registry.location` slug. The command never creates a Location. Use the Cloudflare Access service token `global_registry.access_client_id` and `global_registry.access_client_secret` through Atlas. Missing configuration or credentials stop the operation before writes.

Resource quantities come from current guest configuration, without pending changes.
Disk capacity is the sum of attached QEMU data disks or LXC managed volumes, rounded
up to MiB. CD-ROM, Cloud-Init, EFI/TPM, unused disks, and LXC bind/device mounts are
excluded. Unknown data disk sizes fail the execution. Diskless guests and LXC guests
without a core limit use `null` for those fields.

Exit status is `0` for a completed comparison/application (including differences
or MISSING), `1` for API/synchronization failure, and `2` for configuration, input,
or authentication errors. Application stops on its first error and reports completed
writes. After a timeout or invalid write response, the outcome can be unknown:
inspect a fresh read-only comparison before requesting another application.

## Development

```sh
mise run setup
mise run check
```

CI runs the same Ruff, pytest, and package-build checks. Tests use synthetic data
and local transports; they do not prove live API access or synchronization.
