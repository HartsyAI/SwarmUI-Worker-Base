"""Boots SwarmUI once at image build time, on CPU, then shuts it down.

Two jobs:
- Let SwarmUI itself install whatever its backend wants on first start (ComfyUI's Python packages
  pinned in ComfyUISelfStartBackend.RequiredPythonPackages, and so on). Doing it here, with SwarmUI's
  own logic, means the list never drifts from what SwarmUI expects, and no cold worker pays for it.
- Prove the image works, as two separate checks:
    1. Extensions: every expected extension was loaded from its prebuilt DLL, and nothing failed to
       load. The runtime image has no .NET SDK, so an extension SwarmUI wants to rebuild would fail at
       every cold start, and SwarmUI only logs such a failure and carries on without the extension.
    2. Backends: every configured backend reached "running". A loaded extension says nothing about
       whether its backend works.

Usage: prewarm.py [--expect-extension <folder under src/Extensions>]... [--keep <file under Data>]...
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import sys
import time
from typing import Iterable, Sequence

from swarmui_worker import logs
from swarmui_worker.supervisor import BACKENDS_ERRORED, BACKENDS_NONE, BACKENDS_RUNNING, summarize_backends
from swarmui_worker.swarm import SwarmApi, SwarmProcess, write_settings

log = logging.getLogger("prewarm")
PORT = 7899
TIMEOUT = float(os.environ.get("PREWARM_TIMEOUT", "2400"))
SWARM_DIR = os.environ.get("SWARMUI_DIR", "/opt/swarmui")

# Lines that mean the image is broken, though SwarmUI itself keeps running after logging them.
# The extension ones are from SwarmUI's Core/ExtensionsManager.cs, the backend one from Backends/BackendHandler.cs,
# and the last two from ComfyUI's nodes.py.
FORBIDDEN = (
    ("Building extension project", "SwarmUI tried to rebuild an extension"),
    ("Build of extension project", "SwarmUI tried to rebuild an extension"),
    ("Failed to build extension in folder", "an extension failed to build"),
    ("Failed to load or prep built extension", "an extension failed to load"),
    ("Failed to create extension of type", "an extension failed to load"),
    ("Could not determine path for extension", "an extension's folder was not found"),
    ("Multiple extensions with the same name", "two extensions share a name"),
    ("Unknown backend type", "a configured backend's type is not registered by any extension"),
    ("IMPORT FAILED", "a ComfyUI custom node failed to import"),
    ("module for custom nodes:", "a ComfyUI custom node failed to import"),
)

# SwarmUI relays pip's output under these names when it installs or updates one of ComfyUI's packages
# (ComfyUISelfStartBackend.cs). It does not check pip's result: a failed install is logged and forgotten,
# and tried again at every cold start.
_PIP_CALL = ("ComfyUI (Installing", "ComfyUI (Updating")

# SwarmUI logs this, with the project file's path, for each extension it loads without building.
_LOADED = "Don't need to rebuild extension"


class OutputWatch(logging.Handler):
    """Collects SwarmUI's relayed log lines so the build can fail on what they say."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def find_problems(lines: Sequence[str], expected_extensions: Iterable[str]) -> list[str]:
    """What SwarmUI's startup log says is wrong with the image. Empty means the extension check passed."""
    problems: list[str] = []
    seen: set[str] = set()
    for line in lines:
        meanings = [meaning for needle, meaning in FORBIDDEN if needle in line]
        if "ERROR:" in line and any(call in line for call in _PIP_CALL):
            meanings.append("a package SwarmUI installs for ComfyUI failed to install (does it conflict with the lock file?)")
        for meaning in meanings:
            if (meaning, line) not in seen:
                seen.add((meaning, line))
                problems.append(f"{meaning}: {line.strip()[:400]}")
    for folder in expected_extensions:
        marker = f"src/Extensions/{folder}/"
        if not any(_LOADED in line and marker in line for line in lines):
            problems.append(f"extension '{folder}' was not loaded from a prebuilt DLL")
    return problems


async def run(expected_extensions: Sequence[str]) -> int:
    watch = OutputWatch()
    logging.getLogger("swarmui").addHandler(watch)
    write_settings(SWARM_DIR, "")
    # Debug level: SwarmUI logs extension loads and ComfyUI's own output at debug only.
    proc = SwarmProcess(SWARM_DIR, PORT, extra_args=["--loglevel", "debug"])
    api = SwarmApi(PORT)
    try:
        await proc.start()
        await proc.wait_until_up(api, 900)
        deadline = time.monotonic() + TIMEOUT
        state = summarize_backends({})
        while time.monotonic() < deadline:
            state = summarize_backends(await api.call("ListBackends", {"nonreal": False, "full_data": False}))
            if state.status == BACKENDS_RUNNING:
                break
            if state.status == BACKENDS_NONE:
                log.error("SwarmUI has no backend configured")
                return 1
            if state.status == BACKENDS_ERRORED:
                log.error("A backend errored during prewarm: %s", state.backends)
                return 1
            await asyncio.sleep(10)
        if state.status != BACKENDS_RUNNING:
            log.error("Backends did not all reach running within %.0fs: %s", TIMEOUT, state.backends)
            return 1
        problems = find_problems(watch.lines, expected_extensions)
        if problems:
            for problem in problems[:20]:
                log.error("Prewarm check failed: %s", problem)
            return 1
        log.info("Prewarm complete: %d backend(s) running, %d expected extension(s) loaded",
                 len(state.backends), len(expected_extensions))
        return 0
    finally:
        await proc.stop()
        await api.close()


def clean_runtime_state(keep: Iterable[str] = ()) -> None:
    """Drops everything the prewarm boot wrote that must not ship in the image.

    `keep` names files or folders directly under Data/ that the image put there on purpose, besides Backends.fds.
    """
    kept = {"Backends.fds", *keep}
    data = os.path.join(SWARM_DIR, "Data")
    for name in os.listdir(data):
        if name not in kept:
            path = os.path.join(data, name)
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
    for folder in ("Output", "tmp"):
        shutil.rmtree(os.path.join(SWARM_DIR, folder), ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--expect-extension", action="append", default=[], metavar="FOLDER",
                        help="A folder under src/Extensions that must load from its prebuilt DLL (repeatable)")
    parser.add_argument("--keep", action="append", default=[], metavar="NAME",
                        help="A file or folder under Data/ to leave in the image (repeatable)")
    args = parser.parse_args()
    for name in args.keep:
        if os.path.basename(name) != name or name in ("", ".", ".."):
            parser.error("--keep takes a plain name directly under Data/")
    logs.setup("INFO", as_json=False)
    code = asyncio.run(run(args.expect_extension))
    clean_runtime_state(args.keep)
    return code


if __name__ == "__main__":
    sys.exit(main())
