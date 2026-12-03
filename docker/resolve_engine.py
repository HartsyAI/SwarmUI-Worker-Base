"""Picks the HartsyInference engine version a build is pinned to: the newest one every engine package has published.

The engine ships as several NuGet packages that are published one after another. Taking the newest version of the main
package alone can name a version the others do not have yet, and the build then fails with NU1102. This takes the newest
version present in all of them.

    python docker/resolve_engine.py          # prints the version, exits 1 if there is none
"""

from __future__ import annotations

import json
import sys
import urllib.request
from typing import Mapping, Sequence

PACKAGES = ("hartsyinference", "hartsyinference.audio", "hartsyinference.cuda", "hartsyinference.modelassets",
            "hartsyinference.threed")
INDEX = "https://api.nuget.org/v3-flatcontainer/{}/index.json"


def newest_common(versions: Mapping[str, Sequence[str]]) -> str:
    """The newest version published by every package, or an empty string. Each list is oldest first, as NuGet serves it."""
    lists = list(versions.values())
    if not lists:
        return ""
    common = set(lists[0]).intersection(*lists[1:])
    for version in reversed(list(lists[0])):
        if version in common:
            return version
    return ""


def fetch(package: str) -> list[str]:
    """Every published version of one package, oldest first."""
    with urllib.request.urlopen(INDEX.format(package), timeout=60) as response:  # noqa: S310 - fixed https URL
        return list(json.load(response)["versions"])


def main() -> int:
    version = newest_common({package: fetch(package) for package in PACKAGES})
    if not version:
        print("error: no engine version is published by every HartsyInference package", file=sys.stderr)
        return 1
    print(version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
