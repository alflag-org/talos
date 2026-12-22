"""Site-owned allocation evidence, independent of the live PVE guest."""

import json
from uuid import UUID

from .errors import OperationError
from .services import invoke


class Allocation:
    def __init__(self, atlas, host):
        self.atlas = atlas
        self.host = host

    def call(self, action, identity, *, capture=False):
        adapter = self.host.recipe.allocation
        args = (action, identity, self.host.name, self.host.address)
        if callable(adapter):
            return adapter(*args)
        raw = invoke(self.atlas, adapter, *args, timeout=3600, capture=capture)
        if capture:
            try:
                return json.loads(raw)
            except (TypeError, ValueError):
                raise OperationError("invalid allocation evidence") from None

    def evidence(self, action, expected=None):
        """Never authorize removal using only the ID reported by the guest itself."""
        data = self.call(action, expected or self.host.external_id, capture=True)
        try:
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
                or state not in ("bound", "deleting", "released")
            ):
                raise ValueError
            return target, state
        except (AttributeError, TypeError, ValueError):
            raise OperationError("invalid allocation evidence") from None
