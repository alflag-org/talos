"""One immutable image generation, projected onto declared provider placements."""

import json
import re
from dataclasses import asdict
from urllib.parse import quote

from .cloud import identity
from .config import ProxmoxProvider
from .container_images import ContainerImageRecipe, ContainerTemplate
from .errors import AuthenticationError, ConfigurationError, OperationError, check
from .guests import (
    capacity,
    check_conflicts,
    cluster_guests,
    match,
    task,
    verify,
    volume,
)
from .proxmox import positive
from .runner import Run


def import_id(image):
    return f"{image.import_storage}:import/{identity(image)}.qcow2"


def content(api, image, storage, kind):
    rows = api.get(f"/nodes/{image.node}/storage/{storage}/content", content=kind)
    check(
        isinstance(rows, list)
        and all(
            isinstance(r, dict)
            and isinstance(r.get("volid"), str)
            and r["volid"].startswith(storage + ":")
            for r in rows
        ),
        "incomplete storage listing",
    )
    check(len({r["volid"] for r in rows}) == len(rows), "ambiguous storage listing")
    return rows


def import_record(api, image):
    """Bind the verified download to its provider metadata on the template."""
    for row in content(api, image, image.import_storage, "import"):
        if row["volid"] == import_id(image):
            size, ctime = positive(row.get("size")), positive(row.get("ctime"))
            return f"{identity(image)}-import-{size}-{ctime}"
    return None


def create_template(run, api, image):
    root = f"/nodes/{image.node}"
    filename = import_id(image).rsplit("/", 1)[1]
    node = image.node
    with run.step("image.download"):
        run.write(
            f"CREATE template {image.name} {image.url} sha256={image.sha256} storage={image.storage}",
            task,
            api,
            node,
            f"{root}/storage/{image.import_storage}/download-url",
            content="import",
            filename=filename,
            url=image.url,
            checksum=image.sha256,
            **{"checksum-algorithm": "sha256", "verify-certificates": 1},
        )
        artifact = import_record(api, image)
        check(artifact, "downloaded image is missing")
    with run.step("image.import"):
        run.write(
            "import verified disk",
            task,
            api,
            node,
            root + "/qemu",
            vmid=image.vmid,
            name=image.name,
            description=artifact,
            ostype="l26",
            scsihw="virtio-scsi-pci",
            scsi0=f"{image.storage}:0,import-from={image.import_storage}:import/{filename}",
            ide2=f"{image.storage}:cloudinit",
            boot="order=scsi0",
            agent=1,
            serial0="socket",
            vga="serial0",
        )
        created = verify(api, image, image, creating=True)
        check(
            created["description"].strip() == artifact
            and import_record(api, image) == artifact,
            "import changed while creating the template",
        )
    with run.step("image.convert"):
        run.write(
            "convert offline image",
            task,
            api,
            node,
            f"{root}/qemu/{image.vmid}/template",
        )
        check(
            verify(api, image, image)["description"].strip() == artifact,
            "template changed during conversion",
        )


def granted(api, path, privilege):
    # Values are propagation flags. A grant on this exact path may have value zero.
    permissions = api.get("/access/permissions", path=path).get(path, {})
    return permissions.get(privilege) in (0, 1)


def disk_references(api, image, disks):
    """Require the complete owned disk set. Parents may be relative or qualified."""
    rows = content(api, image, image.storage, "images")
    owned, linked = set(), []
    for row in rows:
        volid = row["volid"]
        if positive(row.get("vmid")) == image.vmid:
            check(not row.get("parent"), "template disk has a parent")
            owned.add(volid)
            continue
        parent = row.get("parent") or ""
        if any(
            d + "/" in volid or d.split(":")[-1].split("/")[-1] in parent for d in disks
        ):
            linked.append(volid)
    check(owned == disks, "missing or unexpected template volumes")
    return sorted(linked)


class ImageRecipe:
    def __init__(self, provider, image, api, consumers=()):
        self.provider = provider
        self.image = image
        self.api = api
        self.consumers = consumers

    def inspect(self, *, deleting=False):
        api, image = self.api, self.image
        guests = cluster_guests(api, self.provider.scope, image)
        present = match(guests, image, image.node)
        artifact = import_record(api, image)
        disks = set()
        digest = None
        if present:
            config = verify(api, image, image)
            digest = config["digest"]
            check(
                not artifact or config["description"].strip() == artifact,
                "import file changed",
            )
            check(
                not config.get("protection")
                and not any(
                    re.fullmatch(r"(?:unused|efidisk|tpmstate)\d+", key)
                    for key in config
                ),
                "protected template or extra volumes require inspection",
            )
            disks = {volume(config, "scsi0"), volume(config, "ide2")}
            check(len(disks) == 2, "ambiguous template disks")
        # PVE filters storage listings by VM.Config.Disk, even for audit users.
        complete = granted(api, f"/storage/{image.storage}", "Datastore.Allocate")
        if deleting and (
            not complete
            or (
                artifact
                and not granted(
                    api, f"/storage/{image.import_storage}", "Datastore.Allocate"
                )
            )
        ):
            raise AuthenticationError(
                "image deletion requires full visibility of the selected storage"
            )
        linked = disk_references(api, image, disks) if complete else None
        users = check_conflicts(api, guests, image, disks | {import_id(image)})
        return {
            "state": "ready" if present else "orphan" if artifact else "missing",
            "import_present": bool(artifact),
            "linked_volumes": linked,
            "references": users,
            "digest": digest,
        }

    def preflight(self, action):
        state = self.inspect(deleting=action == "delete")
        check(
            state["state"] != "orphan",
            "unverified import remains, inspect the previous operation",
        )
        if action == "delete":
            check(
                not state["linked_volumes"] and not state["references"],
                "image is still referenced",
            )
            if state["state"] == "ready":
                image = self.image
                if not granted(self.api, f"/vms/{image.vmid}", "VM.Allocate"):
                    raise AuthenticationError(
                        "image deletion requires template removal permission"
                    )
                snapshots = self.api.get(
                    f"/nodes/{image.node}/qemu/{image.vmid}/snapshot"
                )
                check(
                    isinstance(snapshots, list)
                    and [r.get("name") for r in snapshots] == ["current"]
                    and snapshots[0].get("running") == 0
                    and snapshots[0].get("digest") == state["digest"],
                    "template snapshots require inspection",
                )
        elif state["state"] == "missing":
            check(not state["references"], "import is referenced by another guest")
            image = self.image
            stores = self.api.get(f"/nodes/{image.node}/storage")
            capacity(stores, image.storage, "images", 5 * 1024**3)
            capacity(stores, image.import_storage, "import", 1024**3)
        return state

    def create(self, run):
        with run.step("image.placement"):
            if self.preflight("create")["state"] == "ready":
                run.emit(f"UNCHANGED {self.image.name}")
                return
        create_template(run, self.api, self.image)
        run.emit(f"CREATED {self.image.name}")

    def delete(self, run, expected):
        image, api = self.image, self.api
        root = f"/nodes/{image.node}"
        with run.step("image.references"):
            check(self.preflight("delete") == expected, "image changed before deletion")
            if expected["state"] == "missing":
                run.emit(f"UNCHANGED {image.name}")
                return
        if expected["import_present"]:
            with run.step("image.remove-import"):
                path = f"{root}/storage/{image.import_storage}/content/{quote(import_id(image), safe='')}"
                run.write(
                    "remove verified import", task, api, image.node, path, "DELETE"
                )
                check(
                    self.preflight("delete") == {**expected, "import_present": False},
                    "image changed or import removal was not confirmed",
                )
        with run.step("image.delete"):
            run.write(
                "delete unused template",
                task,
                api,
                image.node,
                f"{root}/qemu/{image.vmid}",
                "DELETE",
                purge=0,
                **{"destroy-unreferenced-disks": 0},
            )
            check(
                self.inspect(deleting=True)["state"] == "missing",
                "template removal was not confirmed",
            )
        run.emit(f"DELETED {image.name}")


def ensure_image(provider, api, image, *, emit=print):
    """Prepare only this exact pinned placement, with the same checks as image-ctl."""
    if isinstance(image, ContainerTemplate) and image in provider.container_images:
        recipe = ContainerImageRecipe(provider, image, api)
    elif image in provider.templates:
        recipe = ImageRecipe(provider, image, api)
    else:
        raise ConfigurationError("image is not declared on this provider")
    recipe.create(Run(emit=emit))
    check(recipe.inspect()["state"] == "ready", "image preparation not confirmed")


def placements(settings, name):
    found = False
    for provider in settings.providers.values():
        if not isinstance(provider, ProxmoxProvider):
            continue
        for image in provider.container_images:
            if name is None or image.name == name:
                found = True
                yield (
                    provider,
                    image,
                    sorted(
                        ct.name for ct in provider.containers if ct.image == image.name
                    ),
                )
        for image in provider.templates:
            if name is None or image.name == name:
                found = True
                consumers = sorted(
                    host.machine.name
                    for host in provider.hosts
                    if host.machine.template == image
                )
                yield provider, image, consumers
    if name is not None and not found:
        raise ConfigurationError("unknown image")


def execute(settings, action, name, api, emit):
    targets = list(placements(settings, name))
    if action == "delete" and any(consumers for _, _, consumers in targets):
        raise OperationError("image is referenced by a host recipe")
    recipes = [
        (ContainerImageRecipe if isinstance(i, ContainerTemplate) else ImageRecipe)(
            p, i, api(p.alias), c
        )
        for p, i, c in targets
    ]
    if action == "status":
        results = []
        failed = False
        for recipe in recipes:
            try:
                state = recipe.inspect()
                del state["digest"]
            except OperationError as error:
                state = {"state": "conflict", "reason": str(error)}
                failed = True
            results.append(
                {
                    **(
                        recipe.image.definition
                        if isinstance(recipe.image, ContainerTemplate)
                        else asdict(recipe.image)
                    ),
                    "provider": recipe.provider.alias,
                    "cluster": recipe.provider.scope,
                    "hosts": recipe.consumers,
                    **state,
                }
            )
        emit(json.dumps(results, sort_keys=True))
        check(not failed, "image inspection failed")
        return

    # No writes until every declared placement has passed validation.
    if action == "create":
        if len(recipes) > 1:
            for recipe in recipes:
                recipe.preflight("create")
        for recipe in recipes:
            emit(f"create {name} provider={recipe.provider.alias}")
            recipe.create(Run(emit=emit))
        return

    states = [recipe.preflight("delete") for recipe in recipes]
    for recipe, state in zip(recipes, states, strict=True):
        emit(f"delete {name} provider={recipe.provider.alias}")
        recipe.delete(Run(emit=emit), state)
