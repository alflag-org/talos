# Talos

Talos is a Python library for verified Proxmox and preinstalled machine
lifecycles. The calling application owns the command entry points, Python
definitions and site hooks. [Daedalus](https://github.com/alflag-org/daedalus)
provides these for Alflag.

```python
from pathlib import Path

from talos import Infrastructure, ProxmoxProvider, host_cli, image_cli


def build():
    provider = ProxmoxProvider(
        alias="proxmox",
        cluster="example-cluster",
        url="https://pve.example.internal:8006",
    )
    return Infrastructure(
        [provider], atlas="/home/ops/.local/bin/atlas", secrets=resolve_secrets
    )


lock = Path("/var/lib/atlas/daedalus.lock")
# Call host_cli(build, lock=lock) or image_cli(build, lock=lock) in the respective entry point.
```

Supply a `resolve_secrets(names)` function returning the requested name-to-value
mapping. The CLI calls the builder after parsing arguments and taking the
mutation lock. Define providers without network access or side effects. Use
one stable lock path across all controller releases.

## Host operations

Run `host-ctl ACTION HOST` on the controller. The action takes effect immediately.
The host name must select one allocation across all configured providers.
The reviewed recipe supplies the image, components, service bindings and completion
condition. There are no runtime overrides.

| Command | Effect |
| --- | --- |
| `host-ctl create worker01` | Prepare a missing template and VM, run the site recipe, register monitoring and follow the initial admission policy. |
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

## Image operations

| Command | Effect |
| --- | --- |
| `image-ctl status` | List declared image generations, placements, references and observed state. |
| `image-ctl create fedora-45-1-4` | Prepare that generation on every declared provider. |
| `image-ctl delete fedora-45-1-4` | Remove that generation only after all placements pass ownership and dependency checks. |

`image-ctl status` prints a JSON array. A deployment without image placements
returns `[]`. A host build prepares only its own placement. Deleting a host
always retains the image. See [image recipes](docs/recipes.md#image-recipes)
for upgrade and deletion rules.

## Provider credentials

Talos verifies the cluster identity, quorum and target node before operating on a host or image. Use `tls_server_name` only when the connection alias differs from the verified certificate name. All API requests verify TLS. Each Proxmox provider uses its alias for the Atlas secret prefix.

| Operation | Token pair for the example provider |
| --- | --- |
| Image status and service operations | `proxmox.api_token_id`, `proxmox.api_token_secret` |
| Image import | `proxmox.template_token_id`, `proxmox.template_token_secret` |
| Image deletion | `proxmox.template_delete_token_id`, `proxmox.template_delete_token_secret` |
| VM creation and closing initial admission | `proxmox.vm_token_id`, `proxmox.vm_token_secret` |
| Start and shutdown | `proxmox.power_token_id`, `proxmox.power_token_secret` |
| VM deletion and its graceful shutdown | `proxmox.delete_token_id`, `proxmox.delete_token_secret` |

Require cluster-wide audit visibility for each token. Image status also needs read access to import storage. Reserve full storage visibility and template removal for the image deletion token. Scope additional privileges to the selected operations and resources. Use a single controller and coordinate external writers. The local lock does not serialize changes from the UI, other controllers or a different lock path. Inspect Proxmox tasks before retrying an uncertain operation. A verified offline clone with the original initialization marker can resume. A configured but stopped guest requires an explicit `host-ctl start HOST`. Retained imports and conflicting guests require inspection.

## Development

```sh
mise run setup
mise run check
```

CI runs the same Ruff, pytest, and package-build checks. Tests use synthetic data
and local transports. Live provider access requires separate verification.
