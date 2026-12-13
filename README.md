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

## Provider utilities

`provider-status` reads cluster resources. `image-prepare TEMPLATE` previews
an image import and accepts `--apply` for advance preparation. Both accept
`--provider NAME` when several providers are configured. Host operations select
the provider and prepare images automatically.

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
| Preview, status, service operations and registry reads | `proxmox.api_token_id`, `proxmox.api_token_secret` |
| Image import | `proxmox.template_token_id`, `proxmox.template_token_secret` |
| VM creation and closing initial admission | `proxmox.vm_token_id`, `proxmox.vm_token_secret` |
| Start and shutdown | `proxmox.power_token_id`, `proxmox.power_token_secret` |
| VM deletion and its graceful shutdown | `proxmox.delete_token_id`, `proxmox.delete_token_secret` |

Require cluster-wide audit visibility for each token. Scope additional privileges to the selected operations and resources. Use a single controller and coordinate external writers. The local lock does not serialize changes from the UI, other controllers or a different configuration file. Inspect Proxmox tasks before retrying an uncertain operation. A verified offline clone with the original initialization marker can resume. A configured but stopped guest requires an explicit `host-ctl start HOST`. Retained imports and conflicting guests require inspection.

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
