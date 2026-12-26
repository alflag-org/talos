"""Host operations compose verified steps. Only a new allocation can auto-admit."""

from .allocation import Allocation
from .errors import check
from .services import invoke
from .targets import VerifiedHost


def serving(service):
    state = service.state()
    return state.active and state.healthy


def drained(service):
    state = service.state()
    check(
        not state.active and not state.initial, "service withdrawal was not confirmed"
    )
    return state.drained


class HostLifecycle:
    def __init__(self, run, host, routes, machine, atlas):
        self.run = run
        self.host = host
        self.recipe = host.recipe
        self.atlas = atlas
        self.routes = routes
        self.machine = machine
        self.allocation = (
            Allocation(atlas, host) if self.recipe.allocation is not None else None
        )

    def execute(self, action):
        return ACTIONS[action](self)

    def verified_host(self, identity):
        mac = getattr(self.machine, "mac", None)
        return VerifiedHost(
            self.host.name,
            self.host.address,
            None if mac else identity.rsplit("/", 1)[1],
            self.host.external_id,
            mac=mac,
            volumes=getattr(self.machine, "volumes", ()),
        )

    def verify(self, identity):
        with self.run.step("application.verify"):
            self.recipe.verify(self.verified_host(identity))

    def monitoring(self, action, identity):
        if not self.recipe.monitoring:
            return
        args = (
            self.atlas,
            self.recipe.monitoring,
            action,
            identity,
            self.host.name,
            self.host.address,
        )
        with self.run.step(f"monitoring.{action}"):
            if action == "verify":
                invoke(*args)
            else:
                self.run.write(action, invoke, *args)

    def before_clone(self):
        with self.run.step("placement.reserve"):
            self.require_detached()
            if self.allocation:
                self.run.write(
                    "reserve allocation",
                    self.allocation.call,
                    "reserve",
                    self.host.external_id,
                )

    def create(self):
        identity = self.prepare()
        if self.recipe.bootstrap:
            with self.run.step("host.bootstrap"):
                self.machine.identity(running=True, expected=identity)
                self.run.write(
                    "verify guest bootstrap",
                    self.recipe.bootstrap,
                    self.verified_host(identity),
                    self.machine.api,
                )
        with self.run.step("host.configure"):
            self.machine.identity(running=True, expected=identity)
            self.run.write(
                "configure verified machine",
                self.recipe.configure,
                self.verified_host(identity),
            )
        self.verify(identity)
        with self.run.step("placement.verify"):
            self.machine.identity(running=True, expected=identity)
        self.monitoring("register", identity)
        self.monitoring("verify", identity)
        self.finish_create(identity)
        self.machine.identity(running=True, expected=identity)
        return self.verified_host(identity)

    def verify_current(self):
        """Recheck a completed instance without preparing it or changing traffic."""
        identity = self.machine.identity(running=True)
        self.verify(identity)
        self.monitoring("verify", identity)
        self.machine.identity(running=True, expected=identity)
        return self.verified_host(identity)

    def prepare(self):
        unbound_clone = self.machine.prepare(
            self.run,
            enroll=self.recipe.on_create == "serving",
            before_clone=self.before_clone,
        )
        if unbound_clone and self.recipe.bootstrap and self.allocation:
            # The site reservation hook must reject any already bound guest.
            _, state = self.machine.current(unbound_clone)
            if state == "stopped":
                self.before_clone()
                with self.run.step("infra.first-boot"):
                    self.machine.power(self.run, True, unbound_clone)
        with self.run.step("placement.identity"):
            identity = self.machine.identity(running=True)
            if self.allocation:
                self.run.write(
                    "bind allocation", self.allocation.call, "bind", identity
                )
            return identity

    def finish_create(self, identity):
        if self.recipe.on_create == "standby":
            self.close_admission(identity)
            return
        with self.run.step("traffic.initial"):
            pending = self.machine.initial_admission(identity, self.routes.values())
        if pending:
            self.admit(identity)
        else:
            self.run.emit("UNCHANGED existing service membership")

    def close_admission(self, identity):
        with self.run.step("traffic.close"):
            self.machine.finish_admission(self.run, identity)

    def start(self):
        with self.run.step("infra.start"):
            self.machine.start(self.run, self.require_detached)

    def require_detached(self):
        for service in self.routes.values():
            state = service.state()
            check(
                not state.active and state.drained,
                "a service is active or still draining",
            )

    def stop(self):
        with self.run.step("placement.identity"):
            identity = self.machine.identity()
            self.require_detached()
        self.close_admission(identity)
        self.shutdown(identity)

    def shutdown(self, identity):
        with self.run.step("infra.shutdown"):
            self.require_detached()
            self.machine.power(self.run, False, identity)

    def service_in(self):
        with self.run.step("placement.identity"):
            identity = self.machine.identity(running=True)
        self.verify(identity)
        self.monitoring("verify", identity)
        self.admit(identity)

    def admit(self, identity):
        # Fail before the first write if any member is already known to be unready.
        for name, service in self.routes.items():
            with self.run.step(f"readiness.{name}"):
                state = service.state()
                check(state.active or state.drained, "service is still draining")
                service.ready(state)
        for name, service in self.routes.items():
            with self.run.step(f"traffic.{name}.admit"):
                self.machine.identity(running=True, expected=identity)
                state = service.state()
                if not state.active:
                    check(state.drained, "service is still draining")
                    service.ready(state)
                    self.run.write("admit member", service.set_active, True)
            with self.run.step(f"traffic.{name}.verify"):
                self.run.wait(lambda service=service: serving(service), 60)
        with self.run.step("traffic.serving"):
            self.machine.identity(running=True, expected=identity)
            check(
                all(serving(service) for service in self.routes.values()),
                "service membership changed during admission",
            )
        self.close_admission(identity)

    def service_out(self, identity=None):
        if identity is None:
            with self.run.step("placement.identity"):
                identity = self.machine.identity()
        self.withdraw(identity)
        self.drain()

    def withdraw(self, identity):
        with self.run.step("traffic.preflight"):
            for service in self.routes.values():
                service.state()
        # Cancel automatic admission before any withdrawal, even on partial failure.
        self.close_admission(identity)
        for name, service in self.routes.items():
            with self.run.step(f"traffic.{name}.withdraw"):
                self.machine.identity(expected=identity)
                state = service.state()
                if state.active or state.initial:
                    self.run.write("withdraw member", service.set_active, False)

    def drain(self):
        for name, service in self.routes.items():
            with self.run.step(f"traffic.{name}.drain"):
                self.run.wait(lambda service=service: drained(service), 300)
        with self.run.step("traffic.detached"):
            self.require_detached()

    def delete(self):
        with self.run.step("deletion.authorize"):
            current = self.machine.deletion_id(stopped=False, missing_ok=True)
            identity, state = self.allocation.evidence("authorize")
            if current is None:
                if state in ("absent", "released"):
                    self.run.emit("UNCHANGED already absent")
                    return
                check(state == "deleting", "no pending deletion for missing guest")
            else:
                check(
                    state in ("bound", "deleting") and current == identity,
                    "deletion denied for this guest incarnation",
                )
        # A missing guest with verified deletion intent can only resume cleanup.
        if current is not None:
            self.service_out(identity)
            with self.run.step("deletion.revalidate"):
                check(
                    self.machine.deletion_id(stopped=False) == identity,
                    "guest changed during withdrawal",
                )
            self.shutdown(identity)
            self.destroy(identity)
        self.release(identity)

    def destroy(self, identity):
        with self.run.step("deletion.begin"):
            self.require_detached()
            check(
                self.machine.deletion_id() == identity,
                "guest changed before deletion",
            )
            # Only this transition permits cleanup after an interrupted delete.
            _, state = self.run.write(
                "mark allocation for deletion",
                self.allocation.evidence,
                "begin-delete",
                identity,
            )
            check(state == "deleting", "pending deletion was not confirmed")
        with self.run.step("infra.delete"):
            self.require_detached()
            self.machine.delete(self.run, identity)

    def release(self, identity):
        with self.run.step("deletion.absent"):
            self.require_absent()
        self.monitoring("unregister", identity)
        with self.run.step("allocation.release"):
            self.require_absent()
            _, state = self.run.write(
                "release allocation", self.allocation.evidence, "release", identity
            )
            check(state == "released", "release was not confirmed")

    def require_absent(self):
        check(
            self.machine.observe(missing_ok=True) is None,
            "guest identity reused before cleanup",
        )


ACTIONS = {
    "create": HostLifecycle.create,
    "verify": HostLifecycle.verify_current,
    "start": HostLifecycle.start,
    "stop": HostLifecycle.stop,
    "in": HostLifecycle.service_in,
    "out": HostLifecycle.service_out,
    "delete": HostLifecycle.delete,
}
