"""The custom-image kit (kit/): recipe validation, the generated Dockerfile, the image checks, and the build scripts."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
KIT = ROOT / "kit"
sys.path.insert(0, str(KIT))

import make_dockerfile  # noqa: E402
import recipe as recipe_module  # noqa: E402
import verify_image  # noqa: E402

if sys.version_info < (3, 11):  # pragma: no cover
    pytest.skip("the kit needs Python 3.11 or newer (tomllib)", allow_module_level=True)

COMMIT = "a" * 40
CR = bytes([13])
SHA = "b" * 64
SOURCE = "kalebbroo/swarmui-worker-runpod:2.0.0-comfyui@sha256:" + "c" * 64

VALID = {
    "schema_version": 1,
    "name": "my-image",
    "description": "A test recipe",
    "backend": "comfyui",
    "tested_with": "2.0.0-comfyui",
    "extensions": [{"folder": "SwarmUI-Ext", "repo": "https://github.com/a/SwarmUI-Ext", "commit": COMMIT,
                    "node_requirements": ["nodes/requirements.txt"]}],
    "nodes": [{"folder": "ComfyUI-Pack", "repo": "https://github.com/a/ComfyUI-Pack", "commit": COMMIT}],
    "models": [{"path": "Stable-Diffusion/m.safetensors", "sha256": SHA, "url": "https://example.com/m.safetensors?x=1&y=2"}],
    "backends": [{"type": "audio-backend", "title": "Audio", "settings": {"Device": "cuda"}, "prewarm_settings": {"Device": "cpu"}}],
    "files": [{"path": "Extensions/Ext/config.fds", "content": "a: b\n"}],
}


def problems_of(change) -> list[str]:
    raw = copy.deepcopy(VALID)
    change(raw)
    return recipe_module.check(raw)[1]


def test_a_valid_recipe_passes_and_is_normalized():
    recipe, problems = recipe_module.check(copy.deepcopy(VALID))
    assert problems == []
    assert recipe["extensions"][0]["engine"] == "none"
    assert recipe["backends"][0]["title"] == "Audio"


@pytest.mark.parametrize("change,message", [
    (lambda r: r.update(schema_version=2), "schema_version"),
    (lambda r: r.update(name="Bad Name"), "'name'"),
    (lambda r: r.update(backend="other"), "'backend'"),
    (lambda r: r.update(surprise=1), "unknown key 'surprise'"),
    (lambda r: r.update(description="two\nlines"), "description"),
    (lambda r: r["extensions"][0].update(run="rm -rf /"), "unknown key 'run'"),
    (lambda r: r["extensions"][0].update(repo="http://github.com/a/b"), "https"),
    (lambda r: r["extensions"][0].update(repo="https://github.com/a/b;rm"), "https"),
    (lambda r: r["extensions"][0].update(commit="main"), "40-character"),
    (lambda r: r["extensions"][0].update(commit="A" * 40), "40-character"),
    (lambda r: r["extensions"][0].update(folder="Ext.delete"), ".delete"),
    (lambda r: r["extensions"][0].update(folder="../x"), "folder name"),
    (lambda r: r["extensions"][0].update(folder="SwarmUI-HartsyInference"), "already in the image"),
    (lambda r: r["extensions"][0].update(engine="$(id)"), "engine"),
    (lambda r: r["extensions"][0].update(node_requirements=["../up.txt"]), "node_requirements"),
    (lambda r: r["extensions"][0].update(node_requirements=["/abs.txt"]), "node_requirements"),
    (lambda r: r["extensions"][0].update(node_requirements=["not-text.sh"]), "node_requirements"),
    (lambda r: r["extensions"].append(dict(r["extensions"][0], folder="sWARMui-ext")), "listed twice"),
    (lambda r: r["nodes"][0].update(folder="a b"), "folder name"),
    (lambda r: r.update(backend="hartsyinference"), "need backend = \"comfyui\""),
    (lambda r: r["models"][0].update(path="../escape.safetensors"), "'path'"),
    (lambda r: r["models"][0].update(path="/abs/m.safetensors"), "'path'"),
    (lambda r: r["models"][0].update(path="a//b.safetensors"), "'path'"),
    (lambda r: r["models"][0].update(sha256="abc"), "sha256"),
    (lambda r: r["models"][0].pop("sha256"), "sha256"),
    (lambda r: r["models"][0].update(url="http://example.com/m"), "https"),
    (lambda r: r["models"][0].update(url="https://example.com/m $(id)"), "https"),
    (lambda r: r["models"].append(dict(r["models"][0])), "listed twice"),
    (lambda r: r["backends"][0].update(id=0), "backends"),
    (lambda r: r["backends"][0].update(type="bad type"), "backends"),
    (lambda r: r["files"][0].update(path="Backends.fds"), "written by the image"),
    (lambda r: r["files"][0].update(path="../x"), "'path'"),
    (lambda r: r["files"][0].update(content="x" * 70000), "64 KB"),
    (lambda r: r["files"][0].update(extra=1), "unknown key"),
])
def test_what_a_recipe_may_not_say(change, message):
    assert any(message in p for p in problems_of(change)), problems_of(change)


def test_a_comfyui_free_recipe_may_use_hartsyinference():
    def change(raw):
        raw.update(backend="hartsyinference", nodes=[])
        raw["extensions"][0]["node_requirements"] = []
    assert problems_of(change) == []


def test_load_reads_toml_and_checks_the_name_against_the_file(tmp_path):
    path = tmp_path / "my-image.toml"
    path.write_text('schema_version = 1\nname = "my-image"\nbackend = "comfyui"\n', encoding="utf-8")
    recipe, problems, digest = recipe_module.load(path)
    assert problems == [] and recipe["name"] == "my-image" and len(digest) == 64
    other = tmp_path / "other.toml"
    other.write_bytes(path.read_bytes())
    assert any("must match the file name" in p for p in recipe_module.load(other)[1])
    broken = tmp_path / "broken.toml"
    broken.write_text("not = [toml", encoding="utf-8")
    assert any("not valid TOML" in p for p in recipe_module.load(broken)[1])


def test_every_recipe_in_the_repo_is_valid():
    paths = sorted((KIT / "recipes").glob("*.toml"))
    assert paths, "the kit ships example recipes"
    for path in paths:
        assert recipe_module.load(path)[1] == [], path


# ── the generated Dockerfile ──────────────────────────────────────────────────────────────────────

def dockerfile(raw=None, user="swarm", source=SOURCE) -> str:
    recipe, problems = recipe_module.check(copy.deepcopy(raw or VALID))
    assert problems == []
    return make_dockerfile.render(recipe, source, user, "d" * 64)


def test_the_dockerfile_has_every_step_in_order():
    text = dockerfile()
    order = ["AS source-info", "AS ext-build", "build_ext.sh", "AS final", "USER swarm\nCOPY --chown=swarm:swarm kit/scripts/",
             "COPY --from=ext-build", "pip_requirements.sh", "install_node.sh", "fetch_model.sh", "COPY --chown=swarm:swarm data/0",
             "extra-backends.json", "prewarm.sh", "check_image.sh", "write_manifest.py", "LABEL ai.hartsy.swarmui.recipe"]
    positions = [text.index(marker) for marker in order]
    assert positions == sorted(positions), dict(zip(order, positions))
    assert text.rstrip().endswith("USER swarm")


def test_a_vast_image_ends_as_root_but_is_built_as_swarm():
    text = dockerfile(user="root")
    assert text.rstrip().endswith("USER root") and "\nUSER swarm\n" in text


def test_without_extensions_there_is_no_sdk_stage():
    raw = copy.deepcopy(VALID)
    raw["extensions"] = []
    assert "ext-build" not in dockerfile(raw)


def test_the_backend_check_runs_in_the_final_stage_even_without_extensions():
    raw = copy.deepcopy(VALID)
    raw["extensions"] = []
    text = dockerfile(raw)
    assert text.index("AS final") < text.index("kit/source_info.py /tmp/source-info") < text.index("install_node.sh")


def test_each_model_is_its_own_layer():
    raw = copy.deepcopy(VALID)
    raw["models"].append({"path": "VAE/v.safetensors", "sha256": "e" * 64, "url": "https://example.com/v"})
    assert dockerfile(raw).count("fetch_model.sh") == 2


def test_recipe_values_only_appear_as_arg_defaults():
    """A value reaches a shell only as a quoted variable: never inside a RUN line."""
    text = dockerfile()
    values = ["https://github.com/a/SwarmUI-Ext", COMMIT, SHA, "https://example.com/m.safetensors?x=1&y=2", "Stable-Diffusion/m.safetensors"]
    for line in text.splitlines():
        for value in values:
            if value in line:
                assert line.startswith("ARG "), line
    for line in text.splitlines():
        if line.startswith("RUN "):
            assert not re.search(r"https?://", line), line


def test_every_arg_used_by_a_run_is_declared_before_it():
    text = dockerfile()
    lines = text.splitlines()
    for number, line in enumerate(lines):
        if line.startswith("RUN "):
            for name in re.findall(r'"\$([A-Z0-9_]+)"', line):
                assert any(l.startswith(f"ARG {name}=") for l in lines[:number]), (name, line)


def test_the_hartsyinference_extension_must_load_in_the_prewarm_boot():
    def change(raw):
        raw.update(backend="hartsyinference", nodes=[])
        raw["extensions"][0]["node_requirements"] = []
    raw = copy.deepcopy(VALID)
    change(raw)
    assert 'ARG EXPECT_EXTENSIONS="SwarmUI-HartsyInference SwarmUI-Ext"' in dockerfile(raw)
    assert 'ARG EXPECT_EXTENSIONS="SwarmUI-Ext"' in dockerfile()


def test_the_data_a_recipe_supplies_is_kept_through_the_prewarm_cleanup():
    assert 'ARG KEEP_DATA="Extensions"' in dockerfile()


def test_the_sdk_image_is_the_one_the_base_image_builds_with():
    base = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert f"ARG DOTNET_SDK_IMAGE={make_dockerfile.DOTNET_SDK_IMAGE}\n" in base


def test_the_expected_backend_types_name_the_images_own_first():
    recipe, _ = recipe_module.check(copy.deepcopy(VALID))
    assert make_dockerfile.backend_types(recipe) == ["comfyui_selfstart", "audio-backend"]


def test_the_build_context_is_written(tmp_path):
    recipe, _ = recipe_module.check(copy.deepcopy(VALID))
    make_dockerfile.write_context(recipe, SOURCE, "swarm", "d" * 64, tmp_path)
    for name in ("Dockerfile", "extra-backends.json", "recipe.json", "expected-backends", "data/0", "kit/scripts/fetch_model.sh", "kit/scripts/write_manifest.py"):
        assert (tmp_path / name).is_file(), name
    assert (tmp_path / "data" / "0").read_text() == "a: b\n"
    assert json.loads((tmp_path / "extra-backends.json").read_text())[0]["type"] == "audio-backend"
    assert (tmp_path / "expected-backends").read_text().strip() == "comfyui_selfstart,audio-backend"


def test_scripts_in_the_build_context_have_unix_line_endings(tmp_path):
    recipe, _ = recipe_module.check(copy.deepcopy(VALID))
    make_dockerfile.write_context(recipe, SOURCE, "swarm", "d" * 64, tmp_path)
    for script in (tmp_path / "kit" / "scripts").iterdir():
        assert CR not in script.read_bytes(), script.name
    assert CR not in (tmp_path / "Dockerfile").read_bytes()


def run_cli(tmp_path, *extra):
    recipe = tmp_path / "my-image.toml"
    recipe.write_text('schema_version = 1\nname = "my-image"\nbackend = "comfyui"\n', encoding="utf-8")
    return subprocess.run([sys.executable, str(KIT / "make_dockerfile.py"), str(recipe), "--final-user", "swarm",
                           "--out", str(tmp_path / "out"), *extra], capture_output=True, text=True)


def test_the_source_image_must_be_pinned_by_digest(tmp_path):
    result = run_cli(tmp_path, "--source", "kalebbroo/swarmui-worker-runpod:2.0.0-comfyui")
    assert result.returncode == 1 and "@sha256" in result.stderr
    assert run_cli(tmp_path, "--source", "kalebbroo/swarmui-worker-runpod:2.0.0-comfyui", "--allow-unpinned").returncode == 0
    assert run_cli(tmp_path, "--source", SOURCE).returncode == 0
    assert run_cli(tmp_path, "--source", "bad image; rm -rf /").returncode == 1


# ── verify_image ──────────────────────────────────────────────────────────────────────────────────

SOURCE_CONFIG = {
    "Entrypoint": ["/usr/bin/tini", "--", "/bin/bash", "/opt/worker/entrypoint.sh"], "Cmd": None, "User": "swarm",
    "WorkingDir": "/opt/swarmui", "ExposedPorts": {"7801/tcp": {}}, "Healthcheck": {"Test": ["CMD-SHELL", "curl"]},
    "Env": ["PATH=/opt/worker/venv/bin:/usr/bin", "SWARMUI_VOLUME_MOUNTS=/runpod-volume:/workspace"],
    "Labels": {"ai.hartsy.swarmui.provider": "runpod", "ai.hartsy.swarmui.backend": "comfyui", "ai.hartsy.swarmui.user": "swarm"},
}


def test_an_unchanged_startup_passes():
    built = copy.deepcopy(SOURCE_CONFIG)
    built["Env"].append("EXTRA=1")
    built["Labels"]["ai.hartsy.swarmui.recipe"] = "my-image"
    assert verify_image.compare(built, SOURCE_CONFIG, "my-image") == []


@pytest.mark.parametrize("change,message", [
    (lambda c: c.update(Entrypoint=["/bin/sh"]), "Entrypoint"),
    (lambda c: c.update(Cmd=["x"]), "Cmd"),
    (lambda c: c.update(User="root"), "User"),
    (lambda c: c.update(ExposedPorts={}), "ExposedPorts"),
    (lambda c: c.update(Healthcheck=None), "Healthcheck"),
    (lambda c: c.update(WorkingDir="/"), "WorkingDir"),
    (lambda c: c["Env"].pop(), "SWARMUI_VOLUME_MOUNTS"),
    (lambda c: c["Labels"].update({"ai.hartsy.swarmui.provider": "vast"}), "provider"),
])
def test_a_changed_startup_is_reported(change, message):
    built = copy.deepcopy(SOURCE_CONFIG)
    built["Labels"]["ai.hartsy.swarmui.recipe"] = "my-image"
    change(built)
    assert any(message in p for p in verify_image.compare(built, SOURCE_CONFIG, "my-image"))


def test_a_missing_recipe_label_is_reported():
    assert any("recipe" in p for p in verify_image.compare(SOURCE_CONFIG, SOURCE_CONFIG, "my-image"))


# ── the manifest ──────────────────────────────────────────────────────────────────────────────────

def load_manifest_module():
    spec = importlib.util.spec_from_file_location("write_manifest", ROOT / "docker" / "write_manifest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_manifest_reports_the_recipe_nodes_and_models(tmp_path):
    (tmp_path / "nodes").mkdir()
    (tmp_path / "models").mkdir()
    (tmp_path / "recipe.json").write_text('{"name": "my-image"}')
    (tmp_path / "nodes" / "Pack.json").write_text('{"folder": "Pack", "commit": "abc"}')
    (tmp_path / "models" / "m.json").write_text('{"path": "m", "sha256": "x"}')
    custom = load_manifest_module().custom_content(str(tmp_path))
    assert custom["recipe"]["name"] == "my-image"
    assert custom["nodes"] == [{"folder": "Pack", "commit": "abc"}] and custom["models"][0]["path"] == "m"
    assert load_manifest_module().custom_content(str(tmp_path / "missing")) == {}


# ── the build scripts, against a fake ComfyUI ─────────────────────────────────────────────────────

needs_bash = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("git")), reason="needs bash and git")
FAKE_PYTHON = """#!/usr/bin/env bash
# pip freeze prints what the fake environment holds; pip install records what it was asked, and what constrained it.
if [ "$1 $2" = "-m pip" ] && [ "$3" = "freeze" ]; then cat "$FAKE_ENV"; exit 0; fi
case "$*" in *"pip install"*) echo "$PIP_CONSTRAINT | $*" >> "$FAKE_LOG"; echo "newpkg==1.0" >> "$FAKE_ENV"; exit 0;; esac
exit 0
"""


@pytest.fixture
def comfy(tmp_path):
    swarm = tmp_path / "swarm"
    python = swarm / "dlbackend" / "ComfyUI" / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(FAKE_PYTHON, newline="\n")
    python.chmod(0o755)
    (tmp_path / "env.txt").write_text("torch==2.11.0\n")
    (swarm / "src" / "BuiltinExtensions" / "ComfyUIBackend" / "DLNodes").mkdir(parents=True)
    env = {**os.environ, "SWARMUI_DIR": swarm.as_posix(), "BUILD_DIR": (tmp_path / "build").as_posix(), "KIT_INFO": (tmp_path / "info").as_posix(),
           "FAKE_ENV": (tmp_path / "env.txt").as_posix(), "FAKE_LOG": (tmp_path / "pip.log").as_posix()}
    return swarm, env, tmp_path


def make_repo(path: pathlib.Path, files: dict[str, str]) -> str:
    path.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(path)]
    subprocess.run([*git, "init", "-q"], check=True)
    for name, content in files.items():
        (path / name).write_text(content)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "x"], check=True)
    return subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def run_script(name, env, *args, cwd=None):
    return subprocess.run([shutil.which("bash"), (KIT / "scripts" / name).as_posix(), *args], env=env, capture_output=True, text=True, cwd=cwd)


@needs_bash
def test_a_node_pack_is_installed_under_the_lock_and_reported(comfy):
    swarm, env, tmp = comfy
    commit = make_repo(tmp / "repo", {"__init__.py": "", "requirements.txt": "newpkg\n"})
    result = run_script("install_node.sh", env, "Pack", (tmp / "repo").as_posix(), commit)
    assert result.returncode == 0, result.stderr
    pack = swarm / "src" / "BuiltinExtensions" / "ComfyUIBackend" / "DLNodes" / "Pack"
    assert (pack / "__init__.py").is_file() and not (pack / ".git").exists()
    assert f"{(tmp / 'build').as_posix()}/locks/comfyui.txt | " in (tmp / "pip.log").read_text()
    report = json.loads((tmp / "info" / "nodes" / "Pack.json").read_text())
    assert report["commit"] == commit and "newpkg==1.0" in report["packages_installed"]


@needs_bash
@pytest.mark.parametrize("unsupported", ["install.py", "install.sh", "setup.py"])
def test_a_node_pack_that_needs_more_is_refused_by_name(comfy, unsupported):
    _, env, tmp = comfy
    commit = make_repo(tmp / "repo", {"__init__.py": "", unsupported: "x"})
    result = run_script("install_node.sh", env, "Pack", (tmp / "repo").as_posix(), commit)
    assert result.returncode != 0 and unsupported in result.stderr


@needs_bash
def test_a_node_pack_needs_comfyui(comfy):
    swarm, env, tmp = comfy
    commit = make_repo(tmp / "repo", {"__init__.py": ""})
    shutil.rmtree(swarm / "dlbackend")
    assert "comfyui worker image" in run_script("install_node.sh", env, "Pack", (tmp / "repo").as_posix(), commit).stderr


@needs_bash
def test_extension_requirements_install_under_the_lock(comfy):
    swarm, env, tmp = comfy
    ext = swarm / "src" / "Extensions" / "Ext" / "nodes"
    ext.mkdir(parents=True)
    (ext / "requirements.txt").write_text("newpkg\n")
    assert run_script("pip_requirements.sh", env, "Ext", "nodes/requirements.txt").returncode == 0
    assert "locks/comfyui.txt | " in (tmp / "pip.log").read_text()
    assert "has no" in run_script("pip_requirements.sh", env, "Ext", "nodes/missing.txt").stderr


@needs_bash
@pytest.mark.parametrize("setting,image_engine,ok,expected", [
    ("none", "1.2.3", True, ""),
    ("image", "1.2.3", True, "1.2.3"),
    ("image", "", False, "has none"),
    ("1.2.3", "1.2.3", True, "1.2.3"),
    ("1.2.4", "1.2.3", False, "holds 1.2.3"),
    ("1.2.4", "", True, "1.2.4"),
])
def test_an_extensions_engine_follows_the_image(tmp_path, setting, image_engine, ok, expected):
    build = tmp_path / "build"
    build.mkdir()
    (build / "engine").write_text(image_engine + "\n")
    (build / "build_extension.sh").write_text('#!/usr/bin/env bash\necho "ENGINE=[$4] FOLDER=$1"\n', newline="\n")
    result = run_script("build_ext.sh", {**os.environ, "BUILD_DIR": build.as_posix()}, "Ext", "https://github.com/a/b", COMMIT, setting)
    assert (result.returncode == 0) == ok, result.stderr
    if ok:
        assert f"ENGINE=[{expected}] FOLDER=Ext" in result.stdout
    else:
        assert expected in result.stderr


@needs_bash
def test_a_model_is_checked_against_its_sha256(tmp_path):
    source = tmp_path / "m.bin"
    source.write_bytes(b"model bytes")
    import hashlib
    good = hashlib.sha256(b"model bytes").hexdigest()
    env = {**os.environ, "SWARMUI_DIR": (tmp_path / "swarm").as_posix(), "KIT_INFO": (tmp_path / "info").as_posix()}
    # The script is https-only, so a stand-in for curl copies the file to where -o says.
    stub = tmp_path / "curl-stub"
    stub.write_text(f'#!/usr/bin/env bash\nwhile [ "$1" != "-o" ]; do shift; done\ncp "{source.as_posix()}" "$2"\n', newline="\n")
    env["CURL"] = "bash curl-stub"  # relative, because the command is word-split and a temp folder's path may hold spaces
    ok = run_script("fetch_model.sh", env, "Stable-Diffusion/m.safetensors", good, "https://example.com/m", cwd=tmp_path)
    assert ok.returncode == 0, ok.stderr
    assert (tmp_path / "swarm" / "Models" / "Stable-Diffusion" / "m.safetensors").read_bytes() == b"model bytes"
    assert json.loads((tmp_path / "info" / "models" / "Stable-Diffusion_m.safetensors.json").read_text())["bytes"] == 11
    bad = run_script("fetch_model.sh", env, "Stable-Diffusion/n.safetensors", "0" * 64, "https://example.com/m", cwd=tmp_path)
    assert bad.returncode != 0


FAKE_DOTNET = """#!/usr/bin/env bash
# Stands in for `dotnet build <project> -c Release -o <out>/ <props>`: records the project file, leaves the DLL.
project="$2"; out="$6"; props="$7"
cp "$project" "$FAKE_LOG"
name="${props##*TargetName=}"
mkdir -p "$out"; touch "$out$name.dll"
"""


@needs_bash
@pytest.mark.parametrize("own_project", [False, True])
def test_an_extension_without_a_project_file_gets_the_one_swarmui_writes(tmp_path, own_project):
    files = {"Extension.cs": "// source\n"}
    if own_project:
        files["Own.csproj"] = "<Project />\n"
    commit = make_repo(tmp_path / "repo", files)
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "dotnet").write_text(FAKE_DOTNET, newline="\n")
    (fake / "dotnet").chmod(0o755)
    swarm = tmp_path / "swarm"
    swarm.mkdir()
    env = {**os.environ, "SWARMUI_DIR": swarm.as_posix(), "FAKE_LOG": (tmp_path / "project.txt").as_posix(),
           "PATH": str(fake) + os.pathsep + os.environ["PATH"]}
    result = subprocess.run([shutil.which("bash"), (ROOT / "docker" / "build_extension.sh").as_posix(), "SwarmUI-Example",
                             (tmp_path / "repo").as_posix(), commit], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    project = (tmp_path / "project.txt").read_text()
    if own_project:
        assert project == "<Project />\n"
    else:
        # What SwarmUI's ExtensionsManager.ReferenceCsproj writes, so the extension builds the way it would at startup.
        assert project.splitlines() == [
            '<Project Sdk="Microsoft.NET.Sdk.Web">', "    <PropertyGroup>", "        <AssemblyName>MyUnconfiguredExtension</AssemblyName>",
            "    </PropertyGroup>", '    <Import Project="../../SwarmUI.extension.props" />', "</Project>"]
    assert (swarm / "src" / "bin" / "extensions" / "SwarmExtensionSwarmUI-Example" / f"SwarmExtensionSwarmUI-Example-{commit[:8]}.dll").exists()
