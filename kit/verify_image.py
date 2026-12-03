"""Checks that a built custom image is still its source image's kind of worker.

A custom image is built FROM a provider image, so the provider's startup has to come through unchanged: the same
ENTRYPOINT, CMD, EXPOSEd ports, HEALTHCHECK, working directory and USER, every ENV the source set, and the provider and
backend labels. This is checked on the built image, not on the Dockerfile that was meant to produce it.

    python kit/verify_image.py <built image> <source image> [--recipe <name>]

Needs `docker` and both images in the local Docker. Exits 1 and prints each difference.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any, Mapping

SAME = ("Entrypoint", "Cmd", "ExposedPorts", "Healthcheck", "WorkingDir", "User")
LABELS = ("ai.hartsy.swarmui.provider", "ai.hartsy.swarmui.backend", "ai.hartsy.swarmui.user")


def compare(built: Mapping[str, Any], source: Mapping[str, Any], recipe: str = "") -> list[str]:
    """The differences between two images' Config blocks that a custom image is not allowed to have."""
    problems: list[str] = []
    for key in SAME:
        if built.get(key) != source.get(key):
            problems.append(f"{key} changed: source {source.get(key)!r}, built {built.get(key)!r}")
    built_env = dict(item.partition("=")[::2] for item in built.get("Env") or [])
    for item in source.get("Env") or []:
        name, _, value = item.partition("=")
        if built_env.get(name) != value:
            problems.append(f"ENV {name} changed: source {value!r}, built {built_env.get(name)!r}")
    built_labels = built.get("Labels") or {}
    source_labels = source.get("Labels") or {}
    for label in LABELS:
        if built_labels.get(label) != source_labels.get(label):
            problems.append(f"label {label} changed: source {source_labels.get(label)!r}, built {built_labels.get(label)!r}")
    if recipe and built_labels.get("ai.hartsy.swarmui.recipe") != recipe:
        problems.append(f"label ai.hartsy.swarmui.recipe is {built_labels.get('ai.hartsy.swarmui.recipe')!r}, expected {recipe!r}")
    return problems


def config_of(image: str) -> dict[str, Any]:
    """An image's Config block, from `docker inspect`."""
    result = subprocess.run(["docker", "inspect", "--format", "{{json .Config}}", image], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("built")
    parser.add_argument("source")
    parser.add_argument("--recipe", default="")
    args = parser.parse_args()
    problems = compare(config_of(args.built), config_of(args.source), args.recipe)
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    if not problems:
        print("The built image keeps its source's startup, ports, healthcheck, user and labels.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
