"""Site-owned allocation and backup evidence, independent of the live PVE guest."""

import json
from uuid import UUID

from .errors import SynchronizationError
from .services import invoke


class Lifecycle:
    def __init__(self, atlas, host):
        self.atlas = atlas
        self.host = host

    def call(self, action, identity, *, capture=False):
        return invoke(
            self.atlas,
            self.host.operations["lifecycle"],
            action,
            identity,
            self.host.name,
            self.host.address,
            timeout=3600,
            capture=capture,
        )

    def evidence(self, action, expected=None):
        """Never authorize removal using only the ID reported by the guest itself."""
        raw = self.call(action, expected or self.host.external_id, capture=True)
        try:
            data = json.loads(raw)
            if not isinstance(data, dict) or set(data) != {
                "target",
                "address",
                "state",
            }:
                raise ValueError
            target, state = data["target"], data["state"]
            if data["address"] != self.host.address or (
                expected and target != expected
            ):
                raise ValueError
            if state == "absent" and target is None:
                return None, state
            slot, uid = target.rsplit("/", 1)
            if (
                slot != self.host.external_id
                or not UUID(uid).int
                or str(UUID(uid)) != uid
                or state not in ("bound", "backed-up", "released")
            ):
                raise ValueError
            return target, state
        except (AttributeError, TypeError, ValueError):
            raise SynchronizationError(
                "invalid allocation or backup evidence"
            ) from None
