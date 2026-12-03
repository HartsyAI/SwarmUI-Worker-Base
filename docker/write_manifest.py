"""Writes the image's build manifest: one JSON file saying exactly what the image was built from.

Run as the last step of every image build. The base image creates the manifest; an image built on
top of it (a provider image, or a custom image from the kit) runs this again, which adds a layer
entry and re-reads everything that can have changed (packages, extensions, commits).

    write_manifest.py --provider base --version 1.0.0 --revision <sha> --set backend=comfyui ...

The manifest answers "what is in this image?" without starting it:
    docker run --rm --entrypoint cat <image> /opt/worker/build-manifest.json
"""

from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
import platform
import subprocess
from typing import Any, Optional

SWARM_DIR = os.environ.get("SWARMUI_DIR", "/opt/swarmui")
MANIFEST = os.environ.get("SWARMUI_BUILD_MANIFEST", "/opt/worker/build-manifest.json")
WORKER_PYTHON = "/opt/worker/venv/bin/python"
COMFYUI_DIR = os.path.join(SWARM_DIR, "dlbackend", "ComfyUI")
# Where a custom image's build (kit/) leaves its recipe and the reports of what it installed.
KIT_INFO = os.environ.get("SWARMUI_KIT_INFO", "/opt/worker/kit-info")
# OS packages worth a line in the manifest. They come from the distribution's repositories at build
# time, so unlike everything else here their versions are recorded rather than pinned.
OS_PACKAGES = ("python3", "aspnetcore-runtime-8.0", "ffmpeg", "git", "tini", "libgl1", "libglib2.0-0t64", "ca-certificates")


def _run(*command: str) -> str:
    # No check on the exit code: dpkg-query reports the packages it has and still exits non-zero for one it lacks.
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=120).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def freeze(python: str) -> list[str]:
    """Every package in a venv at its exact version, sorted without regard to case. Empty if there is no such venv."""
    if not os.path.isfile(python):
        return []
    return sorted(_run(python, "-m", "pip", "freeze", "--all").splitlines(), key=str.lower)


def commit(repo_dir: str) -> str:
    """The commit a folder is checked out at, or empty."""
    return _run("git", "-C", repo_dir, "rev-parse", "HEAD") if os.path.isdir(os.path.join(repo_dir, ".git")) else ""


def extensions() -> list[dict[str, Any]]:
    """What build_extension.sh recorded for each extension it built."""
    found = []
    for path in sorted(glob.glob(os.path.join(SWARM_DIR, "src", "bin", "extensions", "*", "build-info.json"))):
        with open(path, encoding="utf-8") as f:
            found.append(json.load(f))
    return found


def custom_content(info_dir: str = KIT_INFO) -> dict[str, Any]:
    """What a custom image's build recorded: its recipe, each ComfyUI node pack it installed, and each model it baked."""
    found: dict[str, Any] = {}
    recipe = os.path.join(info_dir, "recipe.json")
    if os.path.isfile(recipe):
        with open(recipe, encoding="utf-8") as f:
            found["recipe"] = json.load(f)
    for kind in ("nodes", "models"):
        items = []
        for path in sorted(glob.glob(os.path.join(info_dir, kind, "*.json"))):
            with open(path, encoding="utf-8") as f:
                items.append(json.load(f))
        if items:
            found[kind] = items
    return found


def collect() -> dict[str, Any]:
    """Everything read from the image itself, so it is true of the image and not of what the build was asked for."""
    comfy_env = freeze(os.path.join(COMFYUI_DIR, "venv", "bin", "python"))
    built = extensions()
    engines = sorted({e["engine"] for e in built if e.get("engine")})
    packages = {}
    for line in _run("dpkg-query", "-W", "-f", "${Package}=${Version}\\n", *OS_PACKAGES).splitlines():
        name, _, version = line.partition("=")
        if version:
            packages[name] = version
    custom = custom_content()
    return {
        **({"custom": custom} if custom else {}),
        "python": platform.python_version(),
        "os_packages": packages,
        "swarmui_commit": commit(SWARM_DIR),
        "comfyui_commit": commit(COMFYUI_DIR),
        "torch": next((line.split("==", 1)[1] for line in comfy_env if line.lower().startswith("torch==")), ""),
        "extensions": built,
        "engines": engines,
        "environments": {"worker": freeze(WORKER_PYTHON), "comfyui": comfy_env},
    }


def update(previous: Optional[dict[str, Any]], collected: dict[str, Any], provider: str, version: str, revision: str,
           facts: dict[str, str], built: str) -> dict[str, Any]:
    """The new manifest: the previous one's facts and layers, this build's layer, and the freshly collected state."""
    manifest: dict[str, Any] = {"schema": 1, "facts": {}, "layers": []}
    if previous:
        manifest["facts"] = dict(previous.get("facts", {}))
        manifest["layers"] = list(previous.get("layers", []))
    manifest["facts"].update(facts)
    layer = {"provider": provider, "version": version, "revision": revision, "built": built}
    manifest["layers"].append({k: v for k, v in layer.items() if v})
    manifest["provider"] = provider
    manifest.update(collected)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", required=True,
                        help="Which image this build makes: base, runpod, vast, ... 'same' keeps the image's provider "
                             "(a custom image is still its source's provider)")
    parser.add_argument("--version", default="")
    parser.add_argument("--revision", default="")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                        help="A fact the image cannot be asked for, such as the base image digest (repeatable)")
    args = parser.parse_args()
    facts = {}
    for item in args.set:
        key, sep, value = item.partition("=")
        if not sep or not key:
            parser.error("--set takes KEY=VALUE")
        facts[key] = value
    previous = None
    if os.path.isfile(MANIFEST):
        with open(MANIFEST, encoding="utf-8") as f:
            previous = json.load(f)
    provider = args.provider
    if provider == "same":
        provider = (previous or {}).get("provider", "")
        if not provider:
            parser.error("--provider same needs an image that already has a build manifest")
    built = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = update(previous, collect(), provider, args.version, args.revision, facts, built)
    with open(MANIFEST, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
        f.write("\n")
    print(f"Wrote {MANIFEST}: provider {provider}, {len(manifest['layers'])} layer(s), "
          f"{len(manifest['extensions'])} extension(s)")


if __name__ == "__main__":
    main()
