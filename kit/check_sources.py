"""Checks that what a recipe points at exists: each extension's and node pack's commit can be fetched, and each model's
URL answers. Network access needed. The recipe's own rules are kit/recipe.py's.

    python kit/check_sources.py kit/recipes/*.toml [--no-models]

`--no-models` skips the model URLs (a large model's server may be slow or rate limited on a shared CI runner); the
build itself checks every model's sha256 anyway, so this only finds a dead link before the build does.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import recipe as recipe_module  # noqa: E402


def commit_exists(repo: str, commit: str) -> str:
    """Empty when the commit can be fetched from the repository, otherwise why not."""
    with tempfile.TemporaryDirectory() as folder:
        for command in (["git", "init", "-q", folder], ["git", "-C", folder, "remote", "add", "origin", repo],
                        ["git", "-C", folder, "fetch", "-q", "--depth", "1", "origin", commit]):
            result = subprocess.run(command, capture_output=True, text=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
            if result.returncode != 0:
                return result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "git failed"
    return ""


def url_answers(url: str) -> str:
    """Empty when the URL answers a one-byte range request, otherwise why not. HTTPS only, through every redirect."""
    result = subprocess.run(["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https", "--max-time", "60", "-r", "0-0",
                             "-o", "/dev/null" if sys.platform != "win32" else "NUL", url], capture_output=True, text=True)
    return "" if result.returncode == 0 else (result.stderr.strip() or f"curl exited {result.returncode}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("recipes", nargs="+", type=pathlib.Path)
    parser.add_argument("--no-models", action="store_true")
    args = parser.parse_args()
    failed = False
    for path in args.recipes:
        recipe, problems, _ = recipe_module.load(path)
        for problem in problems:
            print(f"{path}: {problem}", file=sys.stderr)
        if problems:
            failed = True
            continue
        checks = [(f"{kind[:-1]} {item['folder']} at {item['commit'][:12]}", commit_exists, (item["repo"], item["commit"]))
                  for kind in ("extensions", "nodes") for item in recipe[kind]]
        if not args.no_models:
            checks += [(f"model {item['path']}", url_answers, (item["url"],)) for item in recipe["models"]]
        for label, check, check_args in checks:
            why = check(*check_args)
            print(f"{path.name}: {label}: {'ok' if not why else 'FAILED: ' + why}")
            failed = failed or bool(why)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
