"""Builds a worker-private view of a shared model folder.

SwarmUI keeps a LiteDB metadata cache (`model_metadata.ldb`) inside every model folder it scans. When
several workers share one network volume, they would all open and write the same database files at
once. A private tree of directories whose files are symlinks to the shared models keeps those
databases on the worker's own disk, while the model files themselves are still read from the volume.
"""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass
from typing import Any, Iterator, Sequence

log = logging.getLogger("swarmui_worker.models")

# SwarmUI's own per-folder metadata databases: never linked, each worker builds its own.
_PRIVATE_SUFFIXES = (".ldb",)

# What counts as a model file when reporting how many models a worker can see.
_MODEL_SUFFIXES = (".safetensors", ".sft", ".gguf", ".ckpt", ".pt", ".pth", ".bin", ".onnx", ".engine")

# Folders SwarmUI keeps models in. A folder holding one of these is itself a Models folder.
_MODEL_FOLDERS = ("stable-diffusion", "diffusion_models", "checkpoints", "unet", "lora", "loras", "vae", "text_encoders",
                  "clip", "clip_vision", "controlnet", "embeddings", "upscale_models")

MODELS_NONE = "no_model_root"
"""No model root was configured and the image's own Models folder holds no model files."""
MODELS_EMPTY = "empty"
"""A model root was configured, and it holds no model files."""
MODELS_READY = "ready"
"""Model files are visible to SwarmUI."""
MODELS_FAILED = "failed"
"""The configured model root or volume could not be used (`detail` says why); the image's own models are in use,
and `files` counts those."""


@dataclass(frozen=True)
class ModelState:
    """Where this worker's models come from and how many it can see, for logs and for the lease's first output."""

    status: str
    """One of the MODELS_* values."""
    root: str
    """The configured model root, or empty for the image's own Models folder."""
    files: int
    """Model files SwarmUI can see."""
    hidden_baked_files: int = 0
    """Model files baked into the image that are not visible, because a separate model root is in use.
    SwarmUI reads one model root, so baked and volume models are never merged."""
    detail: str = ""
    """Why the model root failed, when it did."""

    def to_json(self) -> dict[str, Any]:
        """The state as a JSON-ready object. Provider adapters send exactly this, so the field names are a contract."""
        return {"status": self.status, "root": self.root, "files": self.files,
                "hidden_baked_files": self.hidden_baked_files, "detail": self.detail}


def _walk(root: str) -> Iterator[tuple[str, list[str]]]:
    """Yields (directory, file names) under `root`. Symlinked directories are followed once; cycles are skipped."""
    seen_dirs: set[str] = set()
    for current, dirs, files in os.walk(root, followlinks=True):
        real_current = os.path.realpath(current)
        if real_current in seen_dirs:
            dirs[:] = []
            continue
        seen_dirs.add(real_current)
        yield current, files


def count_model_files(root: str) -> int:
    """How many model files are under `root`. A missing folder counts as none."""
    if not os.path.isdir(root):
        return 0
    return sum(1 for _, files in _walk(root) for name in files if name.lower().endswith(_MODEL_SUFFIXES))


def build_shadow_tree(source_root: str, shadow_root: str) -> int:
    """Mirrors `source_root` into `shadow_root` as directories plus file symlinks.

    Replaces any previous shadow tree. Returns the number of files linked.
    Symlinked directories inside the source are followed once, but cycles are skipped.
    """
    source_root = os.path.realpath(source_root)
    if not os.path.isdir(source_root):
        raise FileNotFoundError(f"Model root '{source_root}' does not exist or is not a directory")
    real_shadow = os.path.realpath(shadow_root)
    if os.path.commonpath([real_shadow, source_root]) in (real_shadow, source_root):
        # Rebuilding wipes the shadow root, so it must never be, or contain, the shared models.
        raise ValueError(f"Shadow root '{shadow_root}' overlaps the model root '{source_root}'")
    if os.path.lexists(shadow_root):
        shutil.rmtree(shadow_root)
    os.makedirs(shadow_root)
    linked = 0
    for current, files in _walk(source_root):
        rel = os.path.relpath(current, source_root)
        target_dir = shadow_root if rel == "." else os.path.join(shadow_root, rel)
        os.makedirs(target_dir, exist_ok=True)
        for name in files:
            if name.endswith(_PRIVATE_SUFFIXES):
                continue
            os.symlink(os.path.join(current, name), os.path.join(target_dir, name))
            linked += 1
    log.info("Built private model tree: %d files linked from %s", linked, source_root)
    return linked


def prepare_model_root(model_root: str, shadow_models: bool, shadow_root: str, image_models: str,
                       volume_path: str = "", mounts: Sequence[str] = ()) -> tuple[str, ModelState]:
    """Finds the model root, gets it ready, and reports what the worker can see.

    `model_root` (SWARMUI_MODEL_ROOT) is taken as given. Without it, the volume is searched: `volume_path`
    from the worker config, or else the provider's usual `mounts` (see `find_model_root`).

    Returns the path to write as SwarmUI's ModelRoot (empty for the image's own Models folder) and the state.
    A volume or model root that cannot be used never stops the worker: a worker that fails to start is
    replaced in a loop and never answers a lease, so nobody learns why. It uses the image's own models, and
    says so. In particular a configured volume with no Models folder (a new, empty volume, say) leaves an
    image's baked models in use and visible.
    """
    baked = count_model_files(image_models)
    if not model_root:
        model_root, notes, problem = find_model_root(volume_path, mounts)
        for note in notes:
            log.info("%s", note)
        if problem:
            log.warning("%s; using the image's own Models folder (%d model files)", problem, baked)
            return "", ModelState(MODELS_FAILED, volume_path, baked, detail=problem)
    if not model_root:
        if baked:
            log.info("No model root; using the image's own Models folder (%d model files)", baked)
            return "", ModelState(MODELS_READY, "", baked)
        log.warning("No model root, and the image holds no models; this worker has nothing to generate with")
        return "", ModelState(MODELS_NONE, "", 0)
    try:
        if not os.path.isdir(model_root):
            raise FileNotFoundError(f"Model root '{model_root}' does not exist or is not a directory")
        effective = model_root
        if shadow_models:
            build_shadow_tree(model_root, shadow_root)
            effective = shadow_root
        files = count_model_files(model_root)
    except (OSError, ValueError) as ex:
        log.error("Model root %s cannot be used (%s); falling back to the image's own Models folder", model_root, ex)
        return "", ModelState(MODELS_FAILED, model_root, baked, detail=str(ex))
    hidden = baked if os.path.realpath(model_root) != os.path.realpath(image_models) else 0
    if hidden:
        log.warning("The image has %d baked model files that are hidden: model root %s is in use, and SwarmUI reads only one",
                    hidden, model_root)
    if files:
        log.info("Model root %s: %d model files", model_root, files)
        return effective, ModelState(MODELS_READY, model_root, files, hidden)
    log.warning("Model root %s holds no model files", model_root)
    return effective, ModelState(MODELS_EMPTY, model_root, 0, hidden)


def _is_models_folder(path: str) -> bool:
    """True if `path` is a Models folder itself, by its name or by holding one of SwarmUI's model folders."""
    if os.path.basename(os.path.normpath(path)).lower() == "models":
        return True
    try:
        return any(entry.is_dir() and entry.name.lower() in _MODEL_FOLDERS for entry in os.scandir(path))
    except OSError:
        return False


def _layouts(volume: str, may_be_models_itself: bool) -> list[str]:
    """The Models folders a volume can hold, in order of preference, that exist.

    `SwarmUI/Models` is where version 1 of the RunPod image installed SwarmUI onto the volume, and comes
    before `Models` so that those volumes keep working unchanged. Only a path someone configured may be a
    Models folder itself: a mount point that merely happens to hold a `checkpoints` folder is not one.
    """
    candidates = [volume] if may_be_models_itself and os.path.isdir(volume) and _is_models_folder(volume) else []
    candidates += [os.path.join(volume, "SwarmUI", "Models"), os.path.join(volume, "Models")]
    found: list[str] = []
    for candidate in candidates:
        if os.path.isdir(candidate) and os.path.realpath(candidate) not in {os.path.realpath(c) for c in found}:
            found.append(candidate)
    return found


def find_model_root(volume_path: str, mounts: Sequence[str]) -> tuple[str, list[str], str]:
    """Picks the Models folder on a volume, and says how it decided.

    One rule for every provider, so the same volume behaves the same everywhere:
      - A configured `volume_path` is the only place searched: the path itself if it is a Models folder,
        then `SwarmUI/Models`, then `Models` under it. If there is none, that is a problem to report, and no
        other path is used in its place.
      - With no `volume_path`, the provider's usual mount points (`mounts`) are searched for `SwarmUI/Models`
        and `Models`.
      - Among the folders found, one that holds model files beats one that holds none.
    Returns the chosen folder (empty if there is none), the lines to log, and the problem (empty if none).
    Not used when SWARMUI_MODEL_ROOT is set: that is always taken as given.
    """
    notes: list[str] = []
    if volume_path:
        found = _layouts(volume_path, may_be_models_itself=True)
        if not found:
            if not os.path.isdir(volume_path):
                return "", notes, f"The configured volume path {volume_path} does not exist"
            return "", notes, (f"The configured volume path {volume_path} holds no Models folder "
                               "(looked for model folders in it, and for SwarmUI/Models and Models under it)")
    else:
        found = [candidate for mount in mounts for candidate in _layouts(mount, may_be_models_itself=False)]
        if not found:
            if mounts:
                notes.append(f"No Models folder found on a volume (looked under {', '.join(mounts)})")
            return "", notes, ""
    counts = [(candidate, count_model_files(candidate)) for candidate in found]
    chosen = next((candidate for candidate, files in counts if files), found[0])
    for candidate, files in counts:
        notes.append(f"Models folder {candidate}: {files} model files{' (using this one)' if candidate == chosen else ''}")
    if chosen != found[0]:
        notes.append(f"{found[0]} comes first but holds no model files, so {chosen} is used")
    return chosen, notes, ""
