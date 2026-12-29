"""Lease-local model preparation from a read-only volume or a configured HTTPS source."""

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

import aiohttp

from . import logs
from .swarm import SwarmApi

log = logging.getLogger("swarmui_worker.preparation")
FOLDERS = {"Stable-Diffusion": "Stable-Diffusion", "Diffusion-Models": "diffusion_models", "LoRA": "Lora", "VAE": "VAE"}
CHECKPOINT_FOLDERS = ("Stable-Diffusion", "diffusion_models", "unet", "tensorrt")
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


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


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


async def _download(origin: str, key: str, model: ModelFile, temp: Path) -> None:
    """The job deadline includes time spent waiting for the source to authorize and publish the file."""
    url = f"{origin}/api/placements/cache/content/{model.sha256}"
    headers = {"X-Preparation-Id": key, "Accept-Encoding": "identity"}
    timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=60)
    async with aiohttp.ClientSession(timeout=timeout, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar()) as client:
        while True:
            async with client.get(url, headers=headers, allow_redirects=False) as response:
                if response.status == 200:
                    if response.content_length != model.size:
                        raise PreparationError("size_mismatch")
                    digest = hashlib.sha256()
                    remaining = model.size
                    with temp.open("xb") as out:
                        os.fchmod(out.fileno(), 0o600)
                        while remaining:
                            chunk = await response.content.readexactly(min(4 * 1024 * 1024, remaining))
                            digest.update(chunk)
                            await asyncio.to_thread(out.write, chunk)
                            remaining -= len(chunk)
                    if digest.hexdigest() != model.sha256:
                        raise PreparationError("hash_mismatch")
                    return
                if response.status not in (404, 409):
                    raise PreparationError("source_refused")
            await asyncio.sleep(1)


@dataclass
class Job:
    files: tuple[ModelFile, ...]
    task: Optional[asyncio.Task] = None
    state: str = "pending"
    error: str = ""
    missing: tuple[str, ...] = ()

    def status(self) -> dict:
        result = {"state": self.state}
        if self.state == "pending" and self.missing:
            result["missing"] = list(self.missing)
        if self.error:
            result["error"] = self.error
        return result


class ModelPreparation:
    """All state belongs to one lease. Only the event loop can publish files into the private model tree."""

    def __init__(self, cache: str, shadow: str, original: str, api: SwarmApi, timeout: int, source_url: str = ""):
        self.cache = Path(cache).resolve() if cache else None
        self.source_url = source_url
        self.root = Path(shadow).resolve()
        self.original = Path(original).resolve()
        self.api = api
        self.timeout = timeout
        self.jobs: dict[bytes, Job] = {}
        self._lock = asyncio.Lock()
        self._owned: dict[ModelFile, os.stat_result] = {}
        self._verified: dict[ModelFile, tuple[int, ...]] = {}
        self._published: set[ModelFile] = set()
        self.listing_ready = True
        self._handoff_until = 0.0

    @property
    def busy(self) -> bool:
        # Allow the client to refresh its own list and hand off the generation even on a short idle lease.
        return self._lock.locked() or time.monotonic() < self._handoff_until or any(job.state == "pending" for job in self.jobs.values())

    def submit(self, body: dict) -> dict:
        key, files = parse_request(body)
        # The ID can authorize a transfer. Keep only a fingerprint in the idempotency table.
        fingerprint = hashlib.sha256(key.encode()).digest()
        job = self.jobs.get(fingerprint)
        if job is not None:
            if job.files != files:
                return {"state": "failed", "error": "id_conflict"}
            return job.status()
        if len(self.jobs) >= 256 or sum(j.state == "pending" for j in self.jobs.values()) >= 8:
            return {"state": "failed", "error": "too_many_requests"}
        job = self.jobs[fingerprint] = Job(files)
        job.task = asyncio.create_task(self._run(job, key))
        return job.status()

    def cancel(self, key: str) -> dict:
        job = self.jobs.get(hashlib.sha256(key.encode()).digest())
        if job is None:
            return {"state": "failed", "error": "unknown_id"}
        self._cancel(job)
        return job.status()

    @staticmethod
    def _cancel(job: Job) -> None:
        if job.state == "pending":
            job.state, job.error = "failed", "cancelled"
            job.task.cancel()

    async def _run(self, job: Job, key: str) -> None:
        logs.register_secret(key)
        try:
            await asyncio.wait_for(self._prepare(job, key), self.timeout)
        except asyncio.CancelledError:
            job.error = "cancelled"
        except asyncio.TimeoutError:
            job.error = "timeout"
        except PreparationError as ex:
            job.error = str(ex)
        except Exception as ex:
            log.warning("Model preparation failed (%s)", type(ex).__name__)
            job.error = "preparation_failed"
        finally:
            logs.forget_secret(key)
        job.state = "failed" if job.error else "ready"
        if not job.error:
            self._handoff_until = time.monotonic() + 15

    def _target(self, model: ModelFile) -> Path:
        path = self.root / FOLDERS[model.type] / model.name
        if path.parent.resolve() != path.parent:
            raise PreparationError("model_conflict")
        return path

    def _existing(self, model: ModelFile) -> Optional[Path]:
        # Swarm lists checkpoints from several folders under a single name. Never shadow an alias,
        # and do not guess which file a backend would use if it sees multiple copies.
        folders = CHECKPOINT_FOLDERS if model.subtype == "Stable-Diffusion" else (FOLDERS[model.type],)
        paths = [self.root / folder / model.name for folder in folders]
        found = [path for path in paths if os.path.lexists(path)]
        if len(found) > 1:
            raise PreparationError("model_conflict")
        return found[0] if found else None

    def _check_existing(self, path: Path, model: ModelFile, stop: threading.Event,
                        previous: Optional[tuple[int, ...]]) -> tuple[int, ...]:
        existing = path.resolve(strict=True)
        if path != existing and not existing.is_relative_to(self.original):
            raise PreparationError("model_conflict")
        identity = _identity(existing.stat())
        if identity != previous:
            _verify(existing, model, stop)
            if identity != _identity(path.stat()):
                raise PreparationError("model_conflict")
        return identity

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

    async def _prepare(self, job: Job, key: str) -> None:
        async with self._lock:
            if not self.listing_ready:
                raise PreparationError("refresh_failed")
            # The client's mirror can be stale. It can authorize every missing digest in one pass,
            # even while the first file is waiting for permission at the source.
            paths = {model: self._existing(model) for model in job.files}
            job.missing = tuple(dict.fromkeys(model.sha256 for model, path in paths.items() if path is None))
            stop = threading.Event()
            added = []
            try:
                with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                    staged = {}
                    copies = {}
                    remaining = MAX_BYTES - sum(f.size for f in self._owned)
                    for model, existing in paths.items():
                        if existing:
                            # Cache the result only in this lease and only for unchanged file identities.
                            self._verified[model] = await asyncio.to_thread(
                                self._check_existing, existing, model, stop, self._verified.get(model))
                            continue
                        self._target(model)  # Reject redirected destinations before starting a transfer.
                        remaining -= model.size
                        if remaining < 0:
                            raise PreparationError("insufficient_space")
                        if model.sha256 not in copies:
                            if shutil.disk_usage(tmp).free < model.size + DISK_RESERVE:
                                raise PreparationError("insufficient_space")
                            temp = Path(tmp) / str(len(copies))
                            if self.source_url:
                                await _download(self.source_url, key, model, temp)
                            else:
                                await self._copy(model, temp, stop)
                            copies[model.sha256] = temp
                        staged[model] = copies[model.sha256]
                        if staged[model].stat().st_size != model.size:
                            raise PreparationError("size_mismatch")
                    for model, temp in staged.items():
                        target = self._target(model)
                        if self._existing(model):
                            raise PreparationError("model_conflict")
                        target.parent.mkdir(parents=True, exist_ok=True)
                        # An exclusive hard link publishes the complete copy atomically, without replacing
                        # a file or dangling link that appeared while we waited for the volume.
                        identity = temp.stat()
                        os.link(temp, target)
                        self._owned[model] = identity
                        self._published.add(model)
                        added.append(model)
                # The temporary link is gone, so the inode change time now reflects just our private copy.
                for model in added:
                    self._verified[model] = _identity(self._owned_file(model))
                await self._refresh(job.files, present=True)
            except BaseException:
                if added:
                    # A cancelled refresh may already have scanned these files. Keep the gateway
                    # closed to new Swarm requests until it confirms that the names are gone.
                    self.listing_ready = False
                    for model in added:
                        self._remove(model)
                    await asyncio.wait_for(self._refresh(tuple(added), present=False), 45)
                    self.listing_ready = True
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

    def _owned_file(self, model: ModelFile) -> os.stat_result:
        current, saved = self._target(model).lstat(), self._owned[model]
        if not os.path.samestat(current, saved) or (current.st_size, current.st_mtime_ns) != (saved.st_size, saved.st_mtime_ns):
            raise PreparationError("model_conflict")
        return current

    def _remove(self, model: ModelFile) -> None:
        target = self._target(model)
        if os.path.lexists(target):
            self._owned_file(model)
            target.unlink()
        self._verified.pop(model, None)
        del self._owned[model]

    async def close(self) -> None:
        """Called after access is revoked. A cleanup failure prevents the supervisor leasing this worker again."""
        for job in self.jobs.values():
            self._cancel(job)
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
        self._verified.clear()
        self._handoff_until = 0.0
