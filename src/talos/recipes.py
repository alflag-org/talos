"""Host operations compose verified steps. Only a new allocation can auto-admit."""

from .allocation import Allocation
from .guests import Guest, check
from .images import ImageRecipe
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


class HostRecipe:
    def __init__(self, run, config, host, services, api, atlas):
        self.run = run
        self.config = config
        self.host = host
        self.recipe = host.recipe
        self.atlas = atlas
        self.services = services
        self.guest = Guest(api, config.scope, host.vm) if host.vm else None
        self.allocation = (
            Allocation(atlas, host) if self.recipe.allocation is not None else None
        )

    def execute(self, action):
        ACTIONS[action](self)

    def identity(self, *, running=False, expected=None):
        if not self.guest:
            return self.host.external_id
        config, state = self.guest.observe()
        identity = self.guest.incarnation(config)
        check(not expected or identity == expected, "guest identity changed")
        check(not running or state == "running", "guest is stopped, use host-ctl start")
        return identity

    def verified_host(self, identity):
        return VerifiedHost(
            self.host.name, self.host.address, identity.rsplit("/", 1)[1]
        )

    def configure(self, identity):
        target = self.verified_host(identity)
        with self.run.step("host.configure"):
            self.run.write("configure verified machine", self.recipe.configure, target)
        with self.run.step("application.verify"):
            self.recipe.verify(target)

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

    def ordered(self, action, *, resume_at=None):
        steps = getattr(self.recipe.lifecycle, action)
        start = steps.index(resume_at) if resume_at else 0
        for index, step in enumerate(steps[start:], start):
            if callable(step):
                with self.run.step(f"site.{action.replace('_', '-')}.step-{index}"):
                    self.run.write("run site step", step, self.host)
            else:
                yield step

    def create(self):
        for step in self.ordered("create"):
            match step:
                case "prepare":
                    identity = self.prepare()
                case "apply":
                    self.identity(running=True, expected=identity)
                    self.configure(identity)
                case "monitor":
                    with self.run.step("placement.verify"):
                        self.identity(running=True, expected=identity)
                    self.monitoring("register", identity)
                    self.monitoring("verify", identity)
                case "initial_admission":
                    self.finish_create(identity)

    def prepare(self):
        if self.guest:
            self.guest.ensure(
                self.run,
                template=ImageRecipe(
                    self.config, self.host.vm.template, self.guest.api
                ),
                enroll=self.recipe.on_create == "serving",
                before_clone=self.before_clone,
            )
        with self.run.step("placement.identity"):
            identity = self.identity(running=True)
            if self.allocation:
                self.run.write(
                    "bind allocation", self.allocation.call, "bind", identity
                )
            return identity

    def finish_create(self, identity):
        if self.recipe.on_create == "serving":
            with self.run.step("traffic.initial"):
                pending = self.initial_admission(identity)
            if pending:
                self.service_in(identity)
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
                self.guest.finish_admission(self.run, identity)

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

    def service_in(self, identity=None):
        if identity is None:
            with self.run.step("placement.identity"):
                identity = self.identity(running=True)
            with self.run.step("application.verify"):
                self.recipe.verify(self.verified_host(identity))
            self.monitoring("verify", identity)
        for _ in self.ordered("service_in"):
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

    def service_out(self, identity=None):
        if identity is None:
            with self.run.step("placement.identity"):
                identity = self.identity()
        for step in self.ordered("service_out"):
            if step == "withdraw":
                self.withdraw(identity)
            else:
                self.drain()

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

    def drain(self):
        for name, service in self.services.items():
            with self.run.step(f"traffic.{name}.drain"):
                self.run.wait(lambda service=service: drained(service), 300)
        with self.run.step("traffic.detached"):
            self.require_detached()

    def delete(self):
        with self.run.step("deletion.authorize"):
            observed = self.guest.observe(missing_ok=True)
            identity, state = self.allocation.evidence("authorize")
            if observed is None:
                if state in ("absent", "released"):
                    self.run.emit("UNCHANGED already absent")
                    return
                check(state == "deleting", "no pending deletion for missing guest")
            else:
                check(
                    state in ("bound", "deleting")
                    and self.guest.deletion_id(observed, stopped=False) == identity,
                    "deletion denied for this guest incarnation",
                )
        # A missing guest with verified deletion intent can only resume cleanup.
        resume = "release" if observed is None else None
        for step in self.ordered("delete", resume_at=resume):
            match step:
                case "service_out":
                    self.service_out(identity)
                case "shutdown":
                    with self.run.step("deletion.revalidate"):
                        check(
                            self.guest.deletion_id(self.guest.observe(), stopped=False)
                            == identity,
                            "guest changed during withdrawal",
                        )
                    self.shutdown(identity)
                case "delete_vm":
                    self.delete_vm(identity)
                case "release":
                    self.release(identity)

    def delete_vm(self, identity):
        with self.run.step("deletion.begin"):
            self.require_detached()
            check(
                self.guest.deletion_id(self.guest.observe()) == identity,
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
            self.guest.delete(self.run, identity)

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
            self.guest.observe(missing_ok=True) is None,
            "guest identity reused before cleanup",
        )


ACTIONS = {
    "create": HostRecipe.create,
    "start": HostRecipe.start,
    "stop": HostRecipe.stop,
    "in": HostRecipe.service_in,
    "out": HostRecipe.service_out,
    "delete": HostRecipe.delete,
}
