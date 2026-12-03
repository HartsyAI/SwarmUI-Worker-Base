"""docker/resolve_engine.py: the pinned engine is the newest version every engine package has published."""

from __future__ import annotations

import importlib.util
import pathlib

_spec = importlib.util.spec_from_file_location(
    "resolve_engine", pathlib.Path(__file__).resolve().parent.parent / "docker" / "resolve_engine.py")
resolve_engine = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(resolve_engine)


def test_a_version_only_the_main_package_has_is_skipped():
    versions = {
        "main": ["2.0.0-alpha.458", "2.0.0-alpha.459", "2.0.0-alpha.460"],
        "audio": ["2.0.0-alpha.458", "2.0.0-alpha.459"],
        "cuda": ["2.0.0-alpha.457", "2.0.0-alpha.458", "2.0.0-alpha.459"],
    }
    assert resolve_engine.newest_common(versions) == "2.0.0-alpha.459"


def test_all_packages_current_takes_the_newest():
    versions = {"main": ["1", "2", "3"], "audio": ["1", "2", "3"]}
    assert resolve_engine.newest_common(versions) == "3"


def test_nothing_in_common_gives_nothing():
    assert resolve_engine.newest_common({"main": ["1"], "audio": ["2"]}) == ""
    assert resolve_engine.newest_common({}) == ""
