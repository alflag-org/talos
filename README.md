# Talos

Atlas runs Talos recipes and registry synchronization. [Provisioning](https://github.com/alflag-org/provisioning) owns the host configuration, including packages, application deployments and monitoring agents.

## Recipes

```sh
atlas run recipe list
atlas run recipe plan providers/status
atlas run recipe plan images/prepare fc45
atlas run recipe run images/prepare fc45
atlas run recipe plan hosts/build worker01
atlas run recipe run hosts/build worker01
atlas run recipe plan service-out worker01 --service web
atlas run recipe run service-out worker01 --service web
```

Select `--provider NAME` after the recipe ID when several provider instances are configured. For a different configuration, put `--config PATH` before `list`, `plan` or `run`. Names select approved allocations. Keep the reviewed template and IP reservations in Provisioning.

| Recipe | Effect |
| --- | --- |
| `providers/status` | Read the selected Proxmox cluster and visible resources. |
| `images/prepare` | Import a checksum-pinned Fedora Cloud image and convert it into an offline template. |
| `hosts/create` | Clone, size and configure a new VM. Boot it once. |
| `hosts/build` | Create the VM if required and delegate host configuration. A managed physical machine starts at configuration. |
| `hosts/configure` | Delegate the selected host to Provisioning without creating or starting a machine. |
| `service-in`, `service-out` | Change one `--service` binding and verify the result. The host stays up. |
| `hosts/start`, `hosts/stop` | Change VM power only. Shutdown requires every declared service to be detached and drained. |
| `hosts/delete` | Verify a stopped VM, detached services, a backup and explicit identity confirmation before removal. |
| `hosts/retire` | Withdraw services, shut down, preserve a backup, delete, unregister and release the reservation. |

`plan` reads live state and stops at the first required write or pending wait. `run` reevaluates the same recipe from the first step. Each step reports its ID and outcome. A delegated command can be applied without changing any managed fields. No recipe automatically admits a new host, restores traffic after a failure or treats an unknown outcome as success.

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

Require cluster-wide audit visibility for each token. Scope additional privileges to the selected operations and resources. Use a single controller and coordinate external writers. The local lock does not serialize changes from the UI, other controllers or a different configuration file. Inspect Proxmox tasks before retrying an uncertain operation. A verified offline clone with the original initialization marker can resume. A configured but stopped guest requires an explicit `hosts/start`. Retained imports and conflicting guests require inspection.

## Registry synchronization

`registry-sync` compares Proxmox nodes and non-template QEMU/LXC guests with Global
Registry. It matches external identities, so guest renames and moves update the
same asset. LXC guests use Registry's Virtual Machine resource.

```sh
atlas run registry-sync
registry-sync --config /etc/talos/config.yml
registry-sync --apply
```

The default only reads APIs and displays CREATE, UPDATE, UNCHANGED, and MISSING.
`--apply` creates and updates managed fields, preserving operator descriptions and
other unmanaged data. MISSING records are retained. There is no deletion option.
Each execution fetches current state; a displayed plan is not a saved apply artifact.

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
