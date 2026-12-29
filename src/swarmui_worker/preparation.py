"""Lease-local model preparation from a read-only, content-addressed volume."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .swarm import SwarmApi

log = logging.getLogger("swarmui_worker.preparation")
FOLDERS = {"Stable-Diffusion": "Stable-Diffusion", "Diffusion-Models": "diffusion_models", "LoRA": "Lora", "VAE": "VAE"}
MAX_BYTES = 64 * 1024 ** 3
DISK_RESERVE = 1024 ** 3
JOB_ID = re.compile("[0-9a-f]{32}")


class PreparationError(Exception):
    """Only short, fixed codes from this exception are returned to the caller."""


@dataclass(frozen=True)
class ModelFile:
    type: str
    name: str
    sha256: str
    size: int

    @property
    def subtype(self) -> str:
        return "Stable-Diffusion" if self.type == "Diffusion-Models" else self.type

    @classmethod
    def parse(cls, item: dict) -> "ModelFile":
        if not isinstance(item, dict) or item.keys() != {"type", "name", "size", "sha256"}:
            raise ValueError
        kind, name, size, digest = item["type"], item["name"], item["size"], item["sha256"]
        if not isinstance(kind, str) or kind not in FOLDERS or type(size) is not int or size <= 0:
            raise ValueError
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-fA-F]{64}", digest):
            raise ValueError
        if (not isinstance(name, str) or not name.endswith(".safetensors") or not name.isprintable()
                or len(name.encode()) > 1024 or "\\" in name or ":" in name or name.count("/") >= 20
                or any(not p or p.startswith(".") or p.strip() != p or len(p.encode()) > 255 for p in name.split("/"))):
            raise ValueError
        return cls(kind, name, digest.lower(), size)


def parse_request(body: dict) -> tuple[str, tuple[ModelFile, ...]]:
    if (not isinstance(body, dict) or body.keys() != {"id", "files"}
            or not isinstance(body["id"], str) or not JOB_ID.fullmatch(body["id"])
            or not isinstance(body["files"], list) or not 1 <= len(body["files"]) <= 32):
        raise ValueError
    files = tuple(ModelFile.parse(item) for item in body["files"])
    if sum(f.size for f in files) > MAX_BYTES or len({(f.subtype, f.name) for f in files}) != len(files):
        raise ValueError
    return body["id"], files


def _verify(source: Path, model: ModelFile, stop: threading.Event, copy_to: Optional[Path] = None) -> None:
    """The storage writer publishes a complete file at its digest. It can arrive after the lease opens."""
    while not stop.is_set():
        try:
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            break
        except FileNotFoundError:
            if copy_to is None:
                raise PreparationError("model_conflict")
            stop.wait(1)
    else:
        return
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != model.size:
            raise PreparationError("size_mismatch")
        digest = hashlib.sha256()
        total = 0
        with (open(copy_to, "xb") if copy_to else nullcontext()) as out:
            if out is not None:
                os.fchmod(out.fileno(), 0o600)
            while not stop.is_set():
                chunk = stream.read(4 * 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > model.size:
                    raise PreparationError("size_mismatch")
                digest.update(chunk)
                if out is not None:
                    out.write(chunk)
        if not stop.is_set() and (total != model.size or digest.hexdigest() != model.sha256):
            raise PreparationError("hash_mismatch")


@dataclass
class Job:
    files: tuple[ModelFile, ...]
    task: Optional[asyncio.Task] = None
    state: str = "pending"
    error: str = ""

    def status(self) -> dict:
        return {"state": self.state, **({"error": self.error} if self.error else {})}


class ModelPreparation:
    """All state belongs to one lease. Only the event loop can publish files into the private model tree."""

    def __init__(self, cache: str, shadow: str, original: str, api: SwarmApi, timeout: int):
        self.cache = Path(cache).resolve()
        self.root = Path(shadow).resolve()
        self.original = Path(original).resolve()
        self.api = api
        self.timeout = timeout
        self.jobs: dict[str, Job] = {}
        self._lock = asyncio.Lock()
        self._owned: dict[ModelFile, os.stat_result] = {}
        self._published: set[ModelFile] = set()
        self._handoff_until = 0.0

    @property
    def busy(self) -> bool:
        # Allow the client to refresh its own list and hand off the generation even on a short idle lease.
        return time.monotonic() < self._handoff_until or any(job.state == "pending" for job in self.jobs.values())

    def submit(self, body: dict) -> dict:
        key, files = parse_request(body)
        job = self.jobs.get(key)
        if job is not None:
            if job.files != files:
                return {"state": "failed", "error": "id_conflict"}
            return job.status()
        if len(self.jobs) >= 256 or sum(j.state == "pending" for j in self.jobs.values()) >= 8:
            return {"state": "failed", "error": "too_many_requests"}
        job = self.jobs[key] = Job(files)
        job.task = asyncio.create_task(self._run(job))
        return job.status()

    def cancel(self, key: str) -> dict:
        job = self.jobs.get(key)
        if job is None:
            return {"state": "failed", "error": "unknown_id"}
        if job.state == "pending":
            job.state, job.error = "failed", "cancelled"
            job.task.cancel()
        return job.status()

    async def _run(self, job: Job) -> None:
        try:
            await asyncio.wait_for(self._prepare(job.files), self.timeout)
        except asyncio.CancelledError:
            job.error = "cancelled"
        except asyncio.TimeoutError:
            job.error = "timeout"
        except PreparationError as ex:
            job.error = str(ex)
        except Exception as ex:
            log.warning("Model preparation failed (%s)", type(ex).__name__)
            job.error = "preparation_failed"
        job.state = "failed" if job.error else "ready"
        if not job.error:
            self._handoff_until = time.monotonic() + 15

    def _target(self, model: ModelFile) -> Path:
        path = self.root / FOLDERS[model.type] / model.name
        if path.parent.resolve() != path.parent:
            raise PreparationError("model_conflict")
        return path

    async def _copy(self, model: ModelFile, temp: Path, stop: threading.Event) -> None:
        # A mounted object store can briefly show a stale or truncated object during publication.
        # Reopen it once from the beginning, within the original request deadline.
        source = self.cache / model.sha256
        try:
            await asyncio.to_thread(_verify, source, model, stop, temp)
        except (OSError, PreparationError):
            temp.unlink(missing_ok=True)
            await asyncio.sleep(2)
            await asyncio.to_thread(_verify, source, model, stop, temp)

    async def _prepare(self, files: tuple[ModelFile, ...]) -> None:
        async with self._lock:
            stop = threading.Event()
            added = []
            try:
                with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                    staged = {}
                    remaining = MAX_BYTES - sum(f.size for f in self._owned)
                    for model in files:
                        target = self._target(model)
                        if model.subtype == "Stable-Diffusion" and any(
                            os.path.lexists(self.root / folder / model.name)
                            for folder in ("Stable-Diffusion", "diffusion_models", "unet", "tensorrt")
                            if folder != FOLDERS[model.type]
                        ):
                            raise PreparationError("model_conflict")
                        if os.path.lexists(target):
                            # Existing files (including links made at startup) stay exactly where they are.
                            existing = await asyncio.to_thread(target.resolve, strict=True)
                            if target != existing and not existing.is_relative_to(self.original):
                                raise PreparationError("model_conflict")
                            await asyncio.to_thread(_verify, existing, model, stop)
                            continue
                        remaining -= model.size
                        if remaining < 0 or shutil.disk_usage(tmp).free < model.size + DISK_RESERVE:
                            raise PreparationError("insufficient_space")
                        staged[model] = Path(tmp) / str(len(staged))
                        await self._copy(model, staged[model], stop)
                    for model, temp in staged.items():
                        target = self._target(model)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        # An exclusive hard link publishes the complete copy atomically, without replacing
                        # a file or dangling link that appeared while we waited for the volume.
                        identity = temp.stat()
                        os.link(temp, target)
                        self._owned[model] = identity
                        self._published.add(model)
                        added.append(model)
                await self._refresh(files, present=True)
            except BaseException:
                for model in added:
                    self._remove(model)
                raise
            finally:
                # Cancellation cannot kill blocking volume I/O. The thread can only write an unpublished
                # temporary file, never a name visible to SwarmUI or to the next lease.
                stop.set()

    async def _refresh(self, files: tuple[ModelFile, ...], present: bool) -> None:
        # SwarmUI can acknowledge a refresh without scanning if it ran one within the last ten seconds.
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(10.1)
            result = await self.api.call("TriggerRefresh", {"strong": True})
            if "error" in result:
                raise PreparationError("refresh_failed")
            for subtype in {f.subtype for f in files}:
                result = await self.api.call("ListModels", {"path": "", "depth": 20, "subtype": subtype, "allowRemote": False})
                if not isinstance(result.get("files"), list):
                    raise PreparationError("refresh_failed")
                names = {entry["name"] for entry in result["files"]}
                if any((f.name in names) != present for f in files if f.subtype == subtype):
                    break
            else:
                return
        raise PreparationError("visibility_mismatch")

    def _remove(self, model: ModelFile) -> None:
        target = self._target(model)
        if os.path.lexists(target):
            current, saved = target.lstat(), self._owned[model]
            if not os.path.samestat(current, saved) or (current.st_size, current.st_mtime_ns) != (saved.st_size, saved.st_mtime_ns):
                raise PreparationError("model_conflict")
            target.unlink()
        del self._owned[model]

    async def close(self) -> None:
        """Called after access is revoked. A cleanup failure prevents the supervisor leasing this worker again."""
        for key in self.jobs:
            self.cancel(key)
        await asyncio.gather(*(job.task for job in self.jobs.values()), return_exceptions=True)
        for model in tuple(self._owned):
            self._remove(model)
        # Include files rolled back after cancellation during refresh. SwarmUI could have scanned them.
        if self._published:
            # Backends cache by path. A later lease may supply different contents under the same name.
            released = await self.api.call("FreeBackendMemory", {"system_ram": True})
            if not released.get("result") or not released.get("count"):
                raise PreparationError("unload_failed")
            await asyncio.wait_for(self._refresh(tuple(self._published), present=False), 45)
            self._published.clear()
        self.jobs.clear()
        self._handoff_until = 0.0
