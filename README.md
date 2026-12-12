# Talos

Operator-triggered infrastructure commands executed through Atlas. Host configuration
and deployment belong to Provisioning.

## Proxmox guests

[Provisioning](https://github.com/alflag-org/provisioning) renders the `cloud.templates`
and `cloud.vms` allocations from inventory. Names select a declaration. No command
assigns addresses or IDs, executes Ansible, or changes hypervisor packages.

```sh
atlas run pve-status
atlas run pve-template fc45
atlas run pve-template fc45 --apply
atlas run pve-vm worker01
atlas run pve-vm worker01 --apply
```

Status emits JSON. Each preview uses the audit token and reads live state.
Template creation downloads a checksum-pinned Fedora Cloud image to import
storage and converts an offline QEMU guest into a template. VM creation makes
a full clone on the same node, grows its disk, configures the network and SSH
key for `ops` through Cloud-Init, then starts the new guest. Verify first boot
and the host key separately. A running VM can still be initializing.

| Operation | Atlas secret names |
| --- | --- |
| Status and previews | `proxmox.api_token_id`, `proxmox.api_token_secret` |
| Template apply | `proxmox.template_token_id`, `proxmox.template_token_secret` |
| VM apply | `proxmox.vm_token_id`, `proxmox.vm_token_secret` |

Use separate tokens with cluster-wide node and guest audit, storage visibility
and access to the selected network. Scope additional privileges to the relevant
node, VMIDs and storage. The template token needs URL download, import and VM
creation. The VM token needs clone, allocation, configuration, resize, network
use and power management. Check the installed [API viewer](https://pve.proxmox.com/pve-docs/api-viewer/)
for each endpoint. Registry settings and credentials are independent.

Assign one controller. Apply locks the local configuration and checks quorum,
identity and visible current and pending guest settings. Check reservations and
in-guest static addresses outside Proxmox separately. Concurrent external
writers are not serialized. An existing matching declaration is left alone,
including when stopped. A conflicting object, task error or uncertain outcome
requires inspection of the Proxmox task log, import and guest before retrying.
Imports are retained. There is no automatic adoption, rollback or deletion.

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

## Set up

Provisioning owns the checkout, dedicated Atlas Python venv, program registration,
shims, and non-secret configuration. Install this package in the venv. Atlas
discovers entry points under `commands/` and owns the execution records.

Configuration defaults to `/etc/talos/config.yml`:

```yaml
proxmox:
  url: https://pve.example.internal:8006
  cluster: example-cluster
  tls_server_name: pve.example.org
registry:
  url: https://registry.example.org
  location: existing-location-slug
```

Choose `registry.location` from the authenticated `/api/v1/locations` response;
the command never creates a Location. Keep `cluster` stable: it is the identity
scope, not a hostname. When an internal alias differs from the certificate name,
`tls_server_name` selects the TLS SNI and certificate verification name while the
URL remains the connection destination. Omit it when the names match. CA and
hostname verification always remain enabled.

Use Atlas's external secret provider with these logical names:

```text
proxmox.api_token_id
proxmox.api_token_secret
global_registry.access_client_id
global_registry.access_client_secret
```

The Proxmox token needs cluster-wide `Sys.Audit` and `VM.Audit` permissions, including
all guests. Registry credentials are a Cloudflare Access Service Token permitted
by a Service Auth policy. Host-side secret mappings and bootstrap credentials stay
outside this repository. Resolve the names with `atlas secret check` without
displaying values. Missing configuration or secrets stop execution before writes.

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
