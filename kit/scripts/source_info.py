"""Reads what the source worker image says about itself, so the build can check its recipe against it.

Run inside the source image: source_info.py <output folder>. Needs EXPECT_BACKEND in the environment.
Writes backend, provider and engine (empty when the image has none) as one-line files.
"""

from __future__ import annotations

import json
import os
import sys

MANIFEST = os.environ.get("SWARMUI_BUILD_MANIFEST", "/opt/worker/build-manifest.json")


def main() -> int:
    out = sys.argv[1]
    expect = os.environ["EXPECT_BACKEND"]
    with open(MANIFEST, encoding="utf-8") as f:
        manifest = json.load(f)
    backend = manifest.get("facts", {}).get("backend", "")
    if backend != expect:
        print(f"The recipe is for the '{expect}' backend, but this worker image is a '{backend}' one.", file=sys.stderr)
        return 1
    engines = manifest.get("engines", [])
    if len(engines) > 1:
        print(f"The image holds several HartsyInference engine versions {engines}; the kit cannot tell which to build on.", file=sys.stderr)
        return 1
    os.makedirs(out, exist_ok=True)
    for name, value in (("backend", backend), ("provider", manifest.get("provider", "")), ("engine", engines[0] if engines else "")):
        with open(os.path.join(out, name), "w", encoding="utf-8") as f:
            f.write(value + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
