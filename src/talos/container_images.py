"""Publish one verified container archive per generation and storage placement."""

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from .cloud import image_name, label, number, require
from .errors import OperationError, check
from .guests import capacity, cluster_guests, task


@dataclass(frozen=True, kw_only=True)
class ContainerTemplate:
    node: str
    storage: str
    release: int
    generation: str
    build: str
    sha256: str
    recipe_sha256: str
    prepare: Callable
    state_dir: Path

    def __post_init__(self):
        number(self.release, 40, 999, "release")
        label(self.node, "node", r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}")
        label(self.storage, "storage")
        label(self.build, "build", r"[0-9]{8}_[0-9]{2}:[0-9]{2}")
        for digest in (self.sha256, self.recipe_sha256):
            label(digest, "sha256", r"[0-9a-f]{64}")
        require(
            callable(self.prepare) and self.state_dir.is_absolute(),
            "container image recipe",
        )
        label(self.name, "image")

    @property
    def name(self):
        return image_name(self.release, "lxc", self.generation)

    @property
    def definition(self):
        return dict(
            name=self.name,
            node=self.node,
            storage=self.storage,
            release=self.release,
            build=self.build,
            generation=self.generation,
            sha256=self.sha256,
            recipe_sha256=self.recipe_sha256,
        )


class ContainerImageRecipe:
    def __init__(self, provider, image, api, consumers=()):
        self.provider = provider
        self.image = image
        self.api = api
        self.consumers = consumers
        self.storage = f"/nodes/{image.node}/storage/{image.storage}"
        self.filename = f"{image.name}.tar.gz"
        self.volume = f"{image.storage}:vztmpl/{self.filename}"
        self.placement = dict(
            image.definition, cluster=provider.scope, provider=provider.alias
        )
        self.record = image.state_dir / (
            hashlib.sha256(
                json.dumps([provider.scope, image.node, self.volume]).encode()
            ).hexdigest()
            + ".json"
        )

    def observed(self):
        rows = self.api.get(self.storage + "/content", content="vztmpl")
        check(
            isinstance(rows, list)
            and all(
                isinstance(r, dict)
                and isinstance(r.get("volid"), str)
                and r["volid"].startswith(f"{self.image.storage}:vztmpl/")
                for r in rows
            ),
            "incomplete container image listing",
        )
        matches = [r for r in rows if r["volid"] == self.volume]
        check(len(matches) <= 1, "ambiguous container template")
        if not matches:
            return None
        metadata = {k: matches[0].get(k) for k in ("size", "ctime")}
        check(
            all(type(v) is int and v > 0 for v in metadata.values()),
            "invalid template metadata",
        )
        return metadata

    def inspect(self):
        # Proxmox verifies the digest on upload but does not return it in listings.
        # Never adopt an existing volume from its file name alone.
        cluster_guests(self.api, self.provider.scope, self.image)
        path = f"/storage/{self.image.storage}"
        grants = self.api.get("/access/permissions", path=path).get(path, {})
        check(
            any(
                grants.get(p) in (0, 1)
                for p in ("Datastore.Audit", "Datastore.Allocate")
            ),
            "container store inspection denied",
        )
        observed = self.observed()
        check(not self.record.is_symlink(), "invalid image receipt")
        if not self.record.exists():
            check(not observed, "unverified existing container template")
            return dict(state="missing", digest=None)
        try:
            receipt = json.loads(self.record.read_text())
            check(
                receipt["placement"] == self.placement
                and re.fullmatch("[0-9a-f]{64}", receipt["archive_sha256"]),
                "container generation changed",
            )
        except (OSError, ValueError, KeyError, TypeError):
            raise OperationError("invalid image receipt") from None
        if not observed:
            return dict(state="orphan", digest=None)
        check(receipt.get("metadata") == observed, "container template changed")
        return dict(
            state="ready", archive_sha256=receipt["archive_sha256"], digest=observed
        )

    def preflight(self, action):
        state = self.inspect()
        check(
            state["state"] != "orphan",
            "missing container template, review the upload receipt",
        )
        if action == "create" and state["state"] == "missing":
            capacity(
                self.api.get(f"/nodes/{self.image.node}/storage"),
                self.image.storage,
                "vztmpl",
                1024**3,
            )
        return state

    def create(self, run):
        if self.preflight("create")["state"] == "ready":
            run.emit(f"UNCHANGED {self.image.name}")
            return
        self.record.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory() as temp:
            archive = Path(temp) / self.filename
            with run.step("image.build"):
                self.image.prepare(self.image, archive)
                check(
                    archive.is_file()
                    and not archive.is_symlink()
                    and archive.stat().st_size > 0,
                    "empty container archive",
                )
            with run.step("image.upload"), archive.open("rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
                f.seek(0)
                check(
                    self.preflight("create")["state"] == "missing",
                    "container placement changed",
                )
                run.write(
                    "upload verified container template",
                    task,
                    self.api,
                    self.image.node,
                    self.storage + "/upload",
                    content="vztmpl",
                    files={"filename": (self.filename, f, "application/octet-stream")},
                    checksum=digest,
                    **{"checksum-algorithm": "sha256"},
                )
                observed = self.observed()
                check(
                    observed and observed["size"] == archive.stat().st_size,
                    "template upload unconfirmed",
                )
                with self.record.open("x") as target:
                    json.dump(
                        dict(
                            placement=self.placement,
                            metadata=observed,
                            archive_sha256=digest,
                        ),
                        target,
                    )
                check(
                    self.inspect()["state"] == "ready",
                    "container image verification failed",
                )
        run.emit(f"CREATED {self.image.name}")

    def delete(self, run, expected):
        check(
            not self.consumers and self.preflight("delete") == expected,
            "container image is referenced or changed",
        )
        if expected["state"] == "missing":
            run.emit(f"UNCHANGED {self.image.name}")
            return
        with run.step("image.delete"):
            run.write(
                "remove verified container template",
                task,
                self.api,
                self.image.node,
                self.storage + "/content/" + quote(self.volume, safe=""),
                "DELETE",
            )
            check(not self.observed(), "template removal was not confirmed")
            self.record.unlink()
        run.emit(f"DELETED {self.image.name}")
