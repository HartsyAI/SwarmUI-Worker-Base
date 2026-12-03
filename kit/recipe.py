"""Reads and checks a custom-image recipe (kit/recipes/<name>.toml).

A recipe is untrusted input: it comes from a fork, a pull request or a stranger's gist. Everything in it is
checked against a strict allowlist here, and nothing but a validated value ever reaches a Dockerfile. Unknown keys
are errors, so there is no way to smuggle a Dockerfile line or a shell fragment in through a field nobody checks.

    python kit/recipe.py kit/recipes/*.toml      # validates, prints the problems, exits 1 if there are any

Python 3.11 or newer (tomllib).
"""

from __future__ import annotations

import hashlib
import importlib.util
import pathlib
import re
import sys
from typing import Any, Mapping

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - the kit needs 3.11
    tomllib = None  # type: ignore[assignment]

SCHEMA_VERSION = 1
BACKENDS = ("comfyui", "hartsyinference")
# Extensions the image already has; adding one again would build it twice.
RESERVED_EXTENSIONS = ("SwarmUI-HartsyInference",)
# Files under Data/ the image's own build writes. A recipe cannot ship these.
RESERVED_DATA = ("Backends.fds", "Settings.fds")

_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_FOLDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_VERSION = re.compile(r"^[0-9A-Za-z.+-]{1,40}$")
_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REPO = re.compile(r"^https://[A-Za-z0-9][A-Za-z0-9.-]*/[A-Za-z0-9._~/-]+$")
_URL = re.compile(r"^https://[A-Za-z0-9][A-Za-z0-9._~/%?=&+:@-]*$")
_PATH = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]*$")

_TOP = {"schema_version", "name", "description", "backend", "tested_with", "extensions", "nodes", "models", "backends", "files"}
_EXTENSION = {"folder", "repo", "commit", "engine", "node_requirements"}
_NODE = {"folder", "repo", "commit"}
_MODEL = {"path", "sha256", "url"}
_FILE = {"path", "content"}


def _load_backends_module() -> Any:
    """docker/backends.py, which owns the rules for extra backend entries."""
    path = pathlib.Path(__file__).resolve().parent.parent / "docker" / "backends.py"
    spec = importlib.util.spec_from_file_location("kit_backends", path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def safe_relative_path(value: Any) -> bool:
    """A plain relative path: no absolute start, no '..', no empty or '.' parts, only the allowed characters."""
    if not isinstance(value, str) or not _PATH.match(value) or value.endswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))


def _unknown(table: Mapping[str, Any], allowed: set[str], where: str, problems: list[str]) -> None:
    for key in table:
        if key not in allowed:
            problems.append(f"{where}: unknown key '{key}' (allowed: {', '.join(sorted(allowed))})")


def _text(table: Mapping[str, Any], key: str, pattern: re.Pattern[str], where: str, problems: list[str], what: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not pattern.match(value):
        problems.append(f"{where}: '{key}' must be {what}")
        return ""
    return value


def _folders(items: Any, kind: str, problems: list[str], reserved: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """Checks the fields extensions and node packs share, and returns the clean entries."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        problems.append(f"'{kind}' must be a list of tables ([[{kind}]])")
        return out
    allowed = _EXTENSION if kind == "extensions" else _NODE
    for number, item in enumerate(items, 1):
        where = f"{kind}[{number}]"
        _unknown(item, allowed, where, problems)
        folder = _text(item, "folder", _FOLDER, where, problems, "a folder name: letters, digits, '.', '_' or '-'")
        if folder.endswith((".delete", ".disable")):
            # SwarmUI deletes folders ending in .delete and skips ones ending in .disable.
            problems.append(f"{where}: a folder name cannot end in .delete or .disable")
        if folder in reserved:
            problems.append(f"{where}: {folder} is already in the image")
        if folder and folder.lower() in seen:
            problems.append(f"{where}: folder '{folder}' is listed twice")
        seen.add(folder.lower())
        repo = _text(item, "repo", _REPO, where, problems, "an https:// repository URL")
        commit = _text(item, "commit", _COMMIT, where, problems, "a full 40-character commit hash")
        entry: dict[str, Any] = {"folder": folder, "repo": repo, "commit": commit}
        if kind == "extensions":
            engine = item.get("engine")
            if engine is not None and (not isinstance(engine, str) or not (engine == "image" or _VERSION.match(engine))):
                problems.append(f"{where}: 'engine' must be \"image\" or a HartsyInference engine version")
            entry["engine"] = engine if isinstance(engine, str) else "none"
            requirements = item.get("node_requirements", [])
            if not isinstance(requirements, list) or not all(
                    safe_relative_path(r) and r.endswith(".txt") for r in requirements):
                problems.append(f"{where}: 'node_requirements' must be a list of relative paths to .txt files inside the extension")
                requirements = []
            entry["node_requirements"] = list(requirements)
        out.append(entry)
    return out


def check(raw: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Validates a parsed recipe. Returns the normalized recipe and the problems found (empty means valid)."""
    problems: list[str] = []
    _unknown(raw, _TOP, "recipe", problems)
    if raw.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"recipe: schema_version must be {SCHEMA_VERSION}")
    name = _text(raw, "name", _NAME, "recipe", problems, "lowercase letters, digits and '-', at most 40 characters")
    description = raw.get("description", "")
    if not isinstance(description, str) or len(description) > 300 or re.search(r"[\r\n]", description):
        problems.append("recipe: 'description' must be one line of at most 300 characters")
        description = ""
    backend = raw.get("backend")
    if backend not in BACKENDS:
        problems.append(f"recipe: 'backend' must be one of {', '.join(BACKENDS)}")
    tested_with = raw.get("tested_with", "")
    if tested_with != "" and (not isinstance(tested_with, str) or not _TAG.match(tested_with)):
        problems.append("recipe: 'tested_with' must be an image tag, like 2.0.0-comfyui")
        tested_with = ""

    extensions = _folders(raw.get("extensions", []), "extensions", problems, RESERVED_EXTENSIONS)
    nodes = _folders(raw.get("nodes", []), "nodes", problems)
    if nodes and backend != "comfyui":
        problems.append("recipe: ComfyUI node packs ([[nodes]]) need backend = \"comfyui\"")
    if any(e["node_requirements"] for e in extensions) and backend != "comfyui":
        problems.append("recipe: 'node_requirements' installs into ComfyUI, which needs backend = \"comfyui\"")

    models: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    items = raw.get("models", [])
    if not isinstance(items, list) or not all(isinstance(m, dict) for m in items):
        problems.append("'models' must be a list of tables ([[models]])")
        items = []
    for number, item in enumerate(items, 1):
        where = f"models[{number}]"
        _unknown(item, _MODEL, where, problems)
        path = item.get("path")
        if not safe_relative_path(path):
            problems.append(f"{where}: 'path' must be a relative path under the Models folder, like Stable-Diffusion/model.safetensors")
            path = ""
        if path and path in seen_paths:
            problems.append(f"{where}: path '{path}' is listed twice")
        seen_paths.add(path)
        sha =_text(item, "sha256", _SHA256, where, problems, "the file's 64-character lowercase sha256")
        url = _text(item, "url", _URL, where, problems, "an https:// download URL")
        models.append({"path": path, "sha256": sha, "url": url})

    extra_backends: list[dict[str, Any]] = []
    items = raw.get("backends", [])
    if not isinstance(items, list):
        problems.append("'backends' must be a list of tables ([[backends]])")
        items = []
    else:
        try:
            extra_backends = _load_backends_module().check_extra([dict(b) if isinstance(b, dict) else b for b in items])
        except SystemExit as exc:
            problems.append(f"backends: {exc}")

    files: list[dict[str, str]] = []
    seen_paths = set()
    items = raw.get("files", [])
    if not isinstance(items, list) or not all(isinstance(f, dict) for f in items):
        problems.append("'files' must be a list of tables ([[files]])")
        items = []
    for number, item in enumerate(items, 1):
        where = f"files[{number}]"
        _unknown(item, _FILE, where, problems)
        path = item.get("path")
        if not safe_relative_path(path):
            problems.append(f"{where}: 'path' must be a relative path under Data/")
            path = ""
        elif path.split("/")[0] in RESERVED_DATA:
            problems.append(f"{where}: {path.split('/')[0]} is written by the image's own build and cannot be supplied")
        if path and path in seen_paths:
            problems.append(f"{where}: path '{path}' is listed twice")
        seen_paths.add(path)
        content =item.get("content")
        if not isinstance(content, str) or len(content) > 65536 or "\0" in content:
            problems.append(f"{where}: 'content' must be text of at most 64 KB")
            content = ""
        files.append({"path": path, "content": content})

    recipe = {"schema_version": SCHEMA_VERSION, "name": name, "description": description, "backend": backend or "",
              "tested_with": tested_with, "extensions": extensions, "nodes": nodes, "models": models,
              "backends": extra_backends, "files": files}
    return recipe, problems


def load(path: pathlib.Path) -> tuple[dict[str, Any], list[str], str]:
    """Reads a recipe file. Returns the normalized recipe, the problems found, and the sha256 of the file's bytes."""
    data = pathlib.Path(path).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if tomllib is None:
        return {}, ["the kit needs Python 3.11 or newer (tomllib)"], digest
    try:
        raw = tomllib.loads(data.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        return {}, [f"{path}: not valid TOML: {exc}"], digest
    recipe, problems = check(raw)
    if recipe["name"] and pathlib.Path(path).stem != recipe["name"]:
        problems.append(f"recipe: name '{recipe['name']}' must match the file name '{pathlib.Path(path).stem}'")
    return recipe, problems, digest


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: recipe.py <recipe.toml>...", file=sys.stderr)
        return 2
    failed = False
    for path in argv:
        _, problems, _ = load(pathlib.Path(path))
        for problem in problems:
            print(f"{path}: {problem}", file=sys.stderr)
        failed = failed or bool(problems)
        if not problems:
            print(f"{path}: ok")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
