# Writing Talos recipes

## Python contract

Keep reviewed Python functions in [recipes.py](../src/talos/recipes.py). Register each function under its public command name in `RECIPES`. The version 1 callable receives a `Run` and a frozen `Target`. Target selection validates the configured provider and the selected capabilities before requesting credentials. The registry selects the argument shape, token role and support for preinstalled machines. No Python module or shell command is loaded from user input.

For example, a maintenance recipe can compose the existing service and power operations. Give it the `service` argument shape, `power` token and `requires_services=True`. It stops only when every other service is already detached.

```python
def maintenance(r: Run, p: Target) -> None:
    service_out(r, p)
    stop(r, p)


# Inside RECIPES
# "host-maintenance": Recipe(maintenance, "service", "power", requires_services=True),
```

Expose the function through a matching Atlas entry point. For example, `commands/host/maintenance.py` makes `host-maintenance HOST SERVICE` available. Use `--apply` for writes.

```python
from talos.cli import main

if __name__ == "__main__":
    raise SystemExit(main("host-maintenance"))
```

Use `with r.step("group.action")` for one observable result. Use stable, unique lowercase IDs, separated by dots. Split work at a change of ownership, deadline or recovery procedure. Share sequences with ordinary Python functions. Steps run in order and cannot nest.

A normal return means the operation met its postcondition. Raise `SynchronizationError` with a safe reason for a failed condition. Never rely on a false return value. Let exceptions leave the step. The CLI reports failure without raw API or child process output. Atlas owns run records, secrets and process lifetime.

```python
with r.step("traffic.admit"):
    if not state.active:
        r.write("admit member", service.set_active, True)
```

Read authoritative state before each change. Pass the callable and arguments separately to `r.write`. Calling the function to construct an argument would mutate during preview. Verify the resulting state. Use `r.wait(predicate, seconds)` for bounded polling. A preview reads the predicate once. Never catch the preview stop signal. Run only reviewed code because these conventions do not sandbox Python.

Read and compare on every attempt, including after a timeout. Preserve unmanaged fields. Reuse the existing allocation, monitor record or membership. Put each field under one writer. Treat unknown status, missing visibility and conflicting identities as failures. An `APPLIED` line records a successful invocation. Only the underlying system can attest to actual changes.

## Target binding

A Proxmox provider holds `cloud.templates` and `cloud.vms` projected from Provisioning. Native identity includes cluster, node and VMID. An immutable allocation fingerprint guards adoption. Optional operations remain outside the fingerprint. A managed provider accepts preinstalled machines by UUID and address. It cannot create, power or delete hardware. Both use the same component and service operations.

```yaml
providers:
  rack:
    type: managed
    machines:
      app01:
        uuid: 92bd45a2-b69d-4a1f-8fc9-09eeafdd14f6
        address: 192.0.2.44
        operations:
          components: [applications, monitoring]
          services:
            web:
              type: haproxy
              socket: /run/haproxy/admin.sock
              backend: web
              server: app01
              port: 8080
              health_path: /health
            queue:
              type: atlas
              command: queue-routing
```

`host-build` and `host-configure` invoke `provision --component ...` through Atlas with an exact host, address and machine UUID. Provisioning owns the playbook and secret selection. Foundation runs first. Configured DNS roles require an absolute `dns_zone`. The recipe sends a direct SOA query to the member and requires the right owner, response code and recursive or authoritative flag before proceeding. A zero Ansible exit code alone gives no drift count. Keep enrollment and destructive cleanup separate.

## Service membership

The HAProxy adapter controls an existing HTTP member via a local admin socket. It checks the backend, server, address and port. Admission requires HTTP 200 from the direct health path and a stable UP status after activation. Withdrawal uses maintenance mode and waits for zero active sessions. Use a dedicated trusted socket. Runtime changes can be lost on reload. Configure a safe startup policy and preserve operational state across reloads before relying on maintenance mode. Coordinate any independent changes to the same member.

Use an Atlas command for domain-specific readiness, evacuation, monitoring gates or non-HTTP services. Configure `type: atlas` and a trusted command name. Talos invokes that command with four positional arguments, `ACTION SERVICE EXTERNAL_ID ADDRESS`. The command owns its own credentials. For example, a read-only status request might return the following JSON on stdout.

```json
{"service":"queue","target":"rack/92bd45a2-b69d-4a1f-8fc9-09eeafdd14f6","active":false,"drained":true,"healthy":true}
```

- `status` must resolve the exact binding and report its current membership, completion of outstanding work and readiness for admission. Require fresh telemetry here when the service needs it. Fail on an unknown or ambiguous state.
- `admit` and `withdraw` must be idempotent. Refuse stale identities and unsafe transitions. A successful withdrawal must block new traffic before returning. Talos polls for drain for up to 300 seconds and verifies admission for up to 60 seconds.
- Exit nonzero on failure. Talos suppresses the command output and does not attempt a compensating mutation. Inspect a failed postcondition before changing traffic again.

## Retirement policy

Power-off and deletion require an explicit `operations.services` map. Use `{}` only after verifying the host provides no services. Both destructive recipes require a site-owned `operations.retirement` Atlas command. Preview the operation and pass the reported `TARGET` as `--confirm CLUSTER/NODE/VMID/UUID` with `--apply`. Protect the default configuration by omitting this command until the site's backup and allocation policies are implemented.

The command receives `ACTION CONFIRMED_ID ADDRESS`. It must verify the durable allocation and fail closed on stale or missing evidence. Implement these actions for the selected recipe.

| Action | Contract |
| --- | --- |
| `authorize` | Read-only. Before retirement, verify permission, storage and recovery prerequisites. |
| `preserve` | Create or reuse a backup for this specific stopped guest. |
| `verify-backup` | Read-only. Verify identity, completion, freshness and integrity before either deletion path. |
| `verify-retirement` | Read-only. Require durable evidence of this exact retirement, including on a retry after deletion. |
| `unregister` | Idempotently remove only this member from monitoring. |
| `release` | Release only the reservation still owned by the confirmed identity. |

`host-delete` leaves the allocation and monitoring registration intact. `host-retire` repeats the cleanup checks if a previous run ended after deletion. Supply the original confirmation on that retry. Keep allocations reserved until cleanup succeeds, then remove the reviewed declaration before another build. Never recycle a VMID during retirement. Talos keeps no local completion ledger.
