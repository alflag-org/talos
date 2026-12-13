"""Host operations compose verified steps. Only a new allocation can auto-admit."""

from .guests import Guest, check
from .images import ImageRecipe
from .lifecycle import Lifecycle
from .services import invoke, probe_dns


def serving(service):
    state = service.state()
    return state.active and state.healthy


def drained(service):
    state = service.state()
    check(
        not state.active and not state.initial, "service withdrawal was not confirmed"
    )
    return state.drained


class HostRecipe:
    def __init__(self, run, config, host, services, api):
        self.run = run
        self.config = config
        self.host = host
        self.ops = host.operations
        self.services = services
        self.api = api
        self.guest = None
        self.lifecycle = (
            Lifecycle(config.atlas, host) if "lifecycle" in self.ops else None
        )

    def execute(self, action):
        role, operation = ACTIONS[action]
        if self.host.vm:
            self.guest = Guest(self.api(role), self.config.scope, self.host.vm)
        operation(self)

    def identity(self, *, running=False, expected=None):
        if not self.guest:
            return self.host.external_id
        config, state = self.guest.observe()
        identity = self.guest.incarnation(config)
        check(not expected or identity == expected, "guest identity changed")
        check(not running or state == "running", "guest is stopped, use host-ctl start")
        return identity

    def configure(self, identity):
        uid = identity.rsplit("/", 1)[1]
        for component in ("foundation", *self.ops.get("components", [])):
            with self.run.step(f"provision.{component}"):
                self.run.write(
                    f"delegate {component} to Provisioning",
                    invoke,
                    self.config.atlas,
                    "provision",
                    "--component",
                    component,
                    "--limit",
                    self.host.name,
                    "--address",
                    self.host.address,
                    "--machine-id",
                    uid,
                    timeout=3600,
                )
            if component.startswith("dns-"):
                with self.run.step("application.answer"):
                    probe_dns(
                        self.host.address,
                        self.ops["dns_zone"],
                        recursive=component == "dns-recursive",
                    )

    def monitoring(self, action, identity):
        if "monitoring" not in self.ops:
            return
        args = (
            self.config.atlas,
            self.ops["monitoring"],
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
            if self.lifecycle:
                self.run.write(
                    "reserve allocation",
                    self.lifecycle.call,
                    "reserve",
                    self.host.external_id,
                )

    def create(self):
        auto = self.ops.get("on_create") == "serving"
        if self.guest:
            self.guest.ensure(
                self.run,
                template=lambda: ImageRecipe(
                    self.config, self.host.vm.template, self.api("template")
                ),
                enroll=auto,
                before_clone=self.before_clone,
            )
        with self.run.step("placement.identity"):
            identity = self.identity(running=True)
            if self.lifecycle:
                self.run.write("bind allocation", self.lifecycle.call, "bind", identity)
        self.configure(identity)
        with self.run.step("placement.verify"):
            self.identity(running=True, expected=identity)
        self.monitoring("register", identity)
        self.monitoring("verify", identity)
        if auto:
            with self.run.step("traffic.initial"):
                pending = self.initial_admission(identity)
            if pending:
                self.admit(identity)
            else:
                self.run.emit("UNCHANGED existing service membership")
        elif self.guest:
            self.close_admission(identity)

    def initial_admission(self, identity):
        if self.guest:
            config, _ = self.guest.current(identity)
            return self.guest.pending_admission(config)
        # Preinstalled hosts have no clone marker. Only the routing authority
        # can distinguish a new member from one deliberately taken out.
        states = [service.state() for service in self.services.values()]
        if any(not s.active and s.initial is False for s in states):
            return False
        check(
            all(s.active or s.initial for s in states),
            "initial membership is unknown, use host-ctl in",
        )
        return True

    def close_admission(self, identity):
        if self.guest:
            with self.run.step("traffic.close"):
                self.guest.finish_admission(self.run, identity, lambda: self.api("vm"))

    def start(self):
        with self.run.step("infra.start"):
            config, state = self.guest.observe()
            if state == "stopped":
                self.require_detached()
                self.guest.power(self.run, True, self.guest.incarnation(config))

    def require_detached(self):
        for service in self.services.values():
            state = service.state()
            check(
                not state.active and state.drained,
                "a service is active or still draining",
            )

    def stop(self):
        with self.run.step("placement.identity"):
            identity = self.identity()
            self.require_detached()
        self.close_admission(identity)
        self.shutdown(identity)

    def shutdown(self, identity):
        with self.run.step("infra.shutdown"):
            self.require_detached()
            self.guest.power(self.run, False, identity)

    def service_in(self):
        with self.run.step("placement.identity"):
            identity = self.identity(running=True)
            if self.guest and self.guest.pending_admission(
                self.guest.current(identity)[0]
            ):
                self.api("vm")
        self.monitoring("verify", identity)
        self.admit(identity)

    def admit(self, identity):
        # Fail before the first write if any member is already known to be unready.
        for name, service in self.services.items():
            with self.run.step(f"readiness.{name}"):
                state = service.state()
                check(state.active or state.drained, "service is still draining")
                service.ready(state)
        for name, service in self.services.items():
            with self.run.step(f"traffic.{name}.admit"):
                self.identity(running=True, expected=identity)
                state = service.state()
                if not state.active:
                    check(state.drained, "service is still draining")
                    service.ready(state)
                    self.run.write("admit member", service.set_active, True)
            with self.run.step(f"traffic.{name}.verify"):
                self.run.wait(lambda service=service: serving(service), 60)
        with self.run.step("traffic.serving"):
            self.identity(running=True, expected=identity)
            check(
                all(serving(service) for service in self.services.values()),
                "service membership changed during admission",
            )
        self.close_admission(identity)

    def service_out(self):
        with self.run.step("placement.identity"):
            identity = self.identity()
        self.withdraw(identity)
        with self.run.step("traffic.detached"):
            self.require_detached()

    def withdraw(self, identity):
        with self.run.step("traffic.preflight"):
            for service in self.services.values():
                service.state()
        # Cancel automatic admission before any withdrawal, even on partial failure.
        self.close_admission(identity)
        for name, service in self.services.items():
            with self.run.step(f"traffic.{name}.withdraw"):
                self.identity(expected=identity)
                state = service.state()
                if state.active or state.initial:
                    self.run.write("withdraw member", service.set_active, False)
        for name, service in self.services.items():
            with self.run.step(f"traffic.{name}.drain"):
                self.run.wait(lambda service=service: drained(service), 300)

    def delete(self):
        with self.run.step("deletion.authorize"):
            observed = self.guest.observe(missing_ok=True)
            identity, state = self.lifecycle.evidence("authorize")
            if observed is None:
                if state in ("absent", "released"):
                    self.run.emit("UNCHANGED already absent")
                    return
                check(state == "backed-up", "no recovery evidence for missing guest")
            else:
                check(
                    state in ("bound", "backed-up")
                    and self.guest.deletion_id(observed, stopped=False) == identity,
                    "deletion denied for this guest incarnation",
                )
        if observed is not None:
            self.withdraw(identity)
            with self.run.step("deletion.revalidate"):
                check(
                    self.guest.deletion_id(self.guest.observe(), stopped=False)
                    == identity,
                    "guest changed during withdrawal",
                )
            self.shutdown(identity)
            with self.run.step("backup.preserve"):
                self.require_detached()
                check(
                    self.guest.deletion_id(self.guest.observe()) == identity,
                    "guest changed before backup",
                )
                self.run.write(
                    "preserve backup", self.lifecycle.call, "preserve", identity
                )
        with self.run.step("backup.verify"):
            _, state = self.lifecycle.evidence("verify-backup", identity)
            check(state == "backed-up", "verified backup required")
        if observed is not None:
            with self.run.step("infra.delete"):
                self.require_detached()
                self.guest.delete(self.run, identity)
        with self.run.step("deletion.absent"):
            self.require_absent()
        self.monitoring("unregister", identity)
        with self.run.step("allocation.release"):
            self.require_absent()
            _, state = self.run.write(
                "release allocation", self.lifecycle.evidence, "release", identity
            )
            check(state == "released", "release was not confirmed")

    def require_absent(self):
        check(
            self.guest.observe(missing_ok=True) is None,
            "guest identity reused before cleanup",
        )


ACTIONS = {
    "create": ("vm", HostRecipe.create),
    "start": ("power", HostRecipe.start),
    "stop": ("power", HostRecipe.stop),
    "in": ("api", HostRecipe.service_in),
    "out": ("api", HostRecipe.service_out),
    "delete": ("delete", HostRecipe.delete),
}
