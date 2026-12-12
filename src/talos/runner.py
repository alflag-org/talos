"""Ordered Python steps. A run record is never a resume token."""

import re
import time
from contextlib import contextmanager

from .errors import ConfigurationError, SynchronizationError


class Deferred(Exception):
    """A read-only preview has reached a change or a pending condition."""


class Run:
    def __init__(self, *, preview, emit):
        self.preview = preview
        self.emit = emit
        self.seen = set()
        self.current = None

    @contextmanager
    def step(self, name):
        if (
            self.current is not None
            or name in self.seen
            or not re.fullmatch(r"[a-z][a-z0-9-]*(?:\.[a-z][a-z0-9-]*)+", name)
        ):
            raise ConfigurationError("invalid, nested or duplicate recipe step")
        self.current = name
        self.seen.add(name)
        self.outcome = "OK"
        start = time.monotonic()
        self.emit(f"BEGIN {name}")
        try:
            yield
        except Deferred:
            self.outcome = "DEFERRED"
            raise
        except BaseException:
            self.outcome = "FAILED"
            raise
        finally:
            self.current = None
            self.emit(f"{self.outcome} {name} ({time.monotonic() - start:.2f}s)")

    def write(self, description, action, /, *args, **kwargs):
        """Stop before dispatch in preview. A failed request may have taken effect."""
        if not self.current:
            raise ConfigurationError("mutation outside a recipe step")
        if self.preview:
            self.emit(f"PLAN {self.current} {description}")
            raise Deferred
        self.emit(f"APPLY {self.current} {description}")
        result = action(*args, **kwargs)
        self.outcome = "APPLIED"
        return result

    def wait(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        while not predicate():
            if self.preview:
                self.emit(f"WAIT {self.current}")
                raise Deferred
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SynchronizationError("readiness deadline expired")
            time.sleep(min(2, remaining))
