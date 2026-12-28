"""Writes SwarmUI's Data/Backends.fds for the image's backend.

Building an extension only registers its backend *type*; nothing runs SwarmUI's first-run wizard in a
container, so the image must ship a configured backend or the worker comes up unable to generate.

Every setting that could make a cold worker reach out to the network or change itself is pinned off:
auto-update, managed-node updates, and the ComfyUI web frontend download (a worker never serves it).

An image built on top of this one can add backends of its own with `--extra <file>`: a JSON list of
`{"type", "title", "settings", "prewarm_settings"}` objects. They get ids 1, 2, ... after the image's
own backend, which stays id 0. `prewarm_settings` are laid over `settings` for the build-time boot,
which has no GPU.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from typing import Any, Mapping, Sequence

_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_KEY = re.compile(r"^[A-Za-z0-9_]+$")


def comfyui(prewarm: bool) -> dict[str, Any]:
    """The ComfyUI backend. `prewarm` forces CPU, for the build-time boot with no GPU."""
    return {"type": "comfyui_selfstart", "title": "ComfyUI", "settings": {
        "StartScript": "dlbackend/ComfyUI/main.py",
        "ExtraArgs": "--cpu" if prewarm else "",
        "DisableInternalArgs": False,
        "AutoUpdate": False,
        "UpdateManagedNodes": False,
        "FrontendVersion": "None",
        "EnablePreviews": True,
        "GPU_ID": 0,
        # Swarm mirrors 1 + OverQueue as available generation slots.
        "OverQueue": 0,
        "AutoRestart": True,
    }}


def hartsyinference(prewarm: bool) -> dict[str, Any]:
    """The HartsyInference backend.

    A worker runs it on CUDA, stated outright instead of `auto`. These are CUDA images on rented NVIDIA
    GPUs, so anything else `auto` could settle on is a mistake: someone would pay GPU prices for a slower
    path without being told. With `cuda`, a GPU driver the engine cannot use makes the backend errored at
    startup, which the worker reports. (The extension also refuses to fall back to the CPU on its own.)
    """
    return {"type": "hartsyinference", "title": "HartsyInference", "settings": {
        "ComputeBackend": "cpu" if prewarm else "cuda",
        "GPU_ID": 0,
        "LowVram": "Auto",
        "OverQueue": 0,
        "Previews": True,
        "AutoUpdate": False,
    }}


BACKENDS = {"comfyui": comfyui, "hartsyinference": hartsyinference}


def _value(name: str, value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str) and not re.search(r"[\\\r\n\t]", value) and value == value.strip():
        return value
    raise SystemExit(f"Backend setting '{name}' must be a boolean, a number, or one line of text without backslashes")


def check_extra(extra: Any) -> list[dict[str, Any]]:
    """Validates the extra backend entries of a derived image, and returns them."""
    if not isinstance(extra, list):
        raise SystemExit("Extra backends must be a JSON list")
    for entry in extra:
        if not isinstance(entry, dict) or set(entry) - {"type", "title", "settings", "prewarm_settings"}:
            raise SystemExit("An extra backend takes type, title, settings and prewarm_settings")
        if not isinstance(entry.get("type"), str) or not _NAME.match(entry["type"]):
            raise SystemExit("An extra backend's type must be letters, digits, '_' or '-'")
        title = entry.setdefault("title", entry["type"])
        if not isinstance(title, str) or not title.strip() or re.search(r"[\\\r\n\t:]", title):
            raise SystemExit("An extra backend's title must be one line of text without ':' or backslashes")
        for field in ("settings", "prewarm_settings"):
            settings = entry.setdefault(field, {})
            if not isinstance(settings, dict) or not all(isinstance(k, str) and _KEY.match(k) for k in settings):
                raise SystemExit(f"An extra backend's {field} must be an object whose keys are letters, digits or '_'")
            for key, value in settings.items():
                _value(key, value)
    return extra


def render(backend: str, prewarm: bool, extra: Sequence[Mapping[str, Any]] = ()) -> str:
    """Returns the file contents: the image's own backend as id 0, then the extra ones."""
    if backend not in BACKENDS:
        raise SystemExit(f"Unknown backend '{backend}'")
    entries = [BACKENDS[backend](prewarm)]
    for entry in extra:
        settings = {**entry["settings"], **(entry["prewarm_settings"] if prewarm else {})}
        entries.append({"type": entry["type"], "title": entry["title"], "settings": settings})
    lines: list[str] = []
    for number, entry in enumerate(entries):
        lines += [f"{number}:", f"\ttype: {entry['type']}", f"\ttitle: {entry['title']}", "\tenabled: true", "\tsettings:"]
        lines += [f"\t\t{key}: {_value(key, value)}" for key, value in entry["settings"].items()]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("backend", choices=sorted(BACKENDS))
    parser.add_argument("--swarm-dir", default="/opt/swarmui")
    parser.add_argument("--prewarm", action="store_true")
    parser.add_argument("--extra", help="JSON file listing extra backends to add after the image's own")
    args = parser.parse_args()
    extra: list[dict[str, Any]] = []
    if args.extra:
        with open(args.extra, encoding="utf-8") as f:
            extra = check_extra(json.load(f))
    data_dir = os.path.join(args.swarm_dir, "Data")
    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, "Backends.fds"), "w", encoding="utf-8") as f:
        f.write(render(args.backend, args.prewarm, extra))


if __name__ == "__main__":
    main()
