# Talos

Talos is a Python library for verified Proxmox and preinstalled machine
lifecycles. The calling application owns the command entry points, Python
definitions and site hooks. [Daedalus](https://github.com/alflag-org/daedalus)
provides these for Alflag.

```python
from pathlib import Path

from talos import Infrastructure, ProxmoxProvider, host_cli, image_cli


def build(action=None, host=None):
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
mutation lock. The host builder receives the action and host name so it can
include a planned machine for its own creation only. The image builder receives
no arguments. Keep provider definitions side-effect free. Use
one stable lock path across controller updates.

## Host operations

Run `host-ctl ACTION HOST` on the controller. The action takes effect immediately.
The host name must select one allocation across all configured providers.
The reviewed recipe supplies the image, components, service bindings and completion
condition. There are no runtime overrides.

| Command | Effect |
| --- | --- |
| `host-ctl create resolver01` | Reserve a planned LXC, boot it from a published image with autostart enabled and bind its verified MAC and address. Verify SSH trust separately. |
| `host-ctl status resolver01` | Inspect the registered LXC identity, power state and root volume as JSON. |
| `host-ctl start resolver01` / `host-ctl stop resolver01` | Start or gracefully shut down a registered LXC. |
| `host-ctl delete resolver01` | Retire a stopped LXC with verified creation and allocation records. |
| `host-ctl stage resolver-next` | Boot a fresh unprivileged Fedora LXC with nesting enabled from a prepared container image. Leaves autostart off. Verify the SSH host key before configuration. |
| `host-ctl create worker01` | Prepare a missing template and VM, run the site recipe, register monitoring and follow the initial admission policy. |
| `host-ctl start worker01` | Start a stopped VM without admitting traffic. |
| `host-ctl stop worker01` | Shut down gracefully after every member has drained. |
| `host-ctl in worker01` | Check readiness and admit all declared members. |
| `host-ctl out worker01` | Withdraw all members and wait for outstanding work to finish. |
| `host-ctl delete worker01` | Verify ownership, drain, shut down, record deletion intent, delete the VM, unregister monitoring and release the allocation. |

Use `create` again after a failed step. A running host is reconfigured in place.
A stopped VM stays stopped. Repeating `create` preserves an intentional withdrawal.
A preinstalled machine supports `create`, `in` and `out` only.

Deletion requires independent allocation evidence. Arrange any required backups
before invoking `delete`. Talos does not take or validate backups. The site retains the recipe assignment. A later `create` must reacquire the reservation and creates a fresh disk.
It does not restore application data.

See [Writing recipes](docs/recipes.md) for the contract and failure handling.
Exit codes are 0 for success, 1 for an operational failure and 2 for invalid
arguments, configuration or credentials.

## Image operations

| Command | Effect |
| --- | --- |
| `image-ctl status` | List declared image generations, placements, references and observed state. |
| `image-ctl create fedora-45-lxc-amd64-20261225211203` | Prepare that generation on every declared provider. |
| `image-ctl delete fedora-45-lxc-amd64-20261225211203` | Remove that generation only after all placements pass ownership and dependency checks. |

`image-ctl status` prints a JSON array. A deployment without image placements
returns `[]`. A VM build prepares only its own placement. Deleting a host
always retains the image. See [image recipes](docs/recipes.md#image-recipes)
for upgrade and deletion rules.

## Provider credentials

Talos verifies the cluster identity, quorum and target node before operating on a host or image. Use `tls_server_name` only when the connection alias differs from the verified certificate name. All API requests verify TLS. Each Proxmox provider uses its alias for the Atlas secret prefix.

All host and image operations share one token per provider. For the example
provider, register `proxmox.api_token_id` and `proxmox.api_token_secret` in Atlas.
Grant cluster-wide audit visibility and scope additional privileges to the
operations and resources in use. Image status requires read access to import
storage. Image deletion requires full storage visibility and template removal.

Use a single controller and coordinate external writers. The local lock does not serialize changes from the UI, other controllers or a different lock path. Inspect Proxmox tasks before retrying an uncertain operation. A verified offline clone with the original initialization marker can resume. A configured but stopped guest requires an explicit `host-ctl start HOST`. Retained imports and conflicting guests require inspection.

## Update a controller checkout

[Daedalus controller setup](https://github.com/alflag-org/daedalus/blob/master/playbooks/operations/deploy-controller.yml)
installs Talos in editable mode. Python loads the library directly from
`/opt/talos/src`. Between operations, update the checkout as its owner.

```sh
cd /opt/talos
git pull
```

The next command loads the updated code. If a change also requires a new
Daedalus revision, update both checkouts before running commands. Refresh
the controller environment after dependency or package layout changes.
Use `git rev-parse HEAD` to identify the checkout. The installed package
version describes the last installation.

## Development

Build from a Git checkout or a generated source distribution. The setup task
installs the development checkout in editable mode.

```sh
mise run setup
mise run check
```

CI runs the same Ruff, pytest, and package-build checks. Tests use synthetic data
and local transports. Live provider access requires separate verification.
