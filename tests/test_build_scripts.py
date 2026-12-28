"""The image build's own scripts (docker/): backend config and the prewarm checks."""

from __future__ import annotations

import importlib.util
import pathlib

import pytest

DOCKER = pathlib.Path(__file__).resolve().parent.parent / "docker"


def load(name: str):
    spec = importlib.util.spec_from_file_location(f"docker_{name}", DOCKER / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backends = load("backends")
prewarm = load("prewarm")


# ── backends.py ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("backend", ["comfyui", "hartsyinference"])
@pytest.mark.parametrize("prewarm", [True, False])
def test_single_gpu_advertises_one_execution_slot(backend, prewarm):
    lines = backends.render(backend, prewarm=prewarm).splitlines()
    assert [line.strip() for line in lines if "OverQueue:" in line] == ["OverQueue: 0"]


def test_comfyui_backend_runs_on_cpu_only_for_the_prewarm_boot():
    assert "\t\tExtraArgs: --cpu\n" in backends.render("comfyui", prewarm=True)
    text = backends.render("comfyui", prewarm=False)
    assert text.startswith("0:\n\ttype: comfyui_selfstart\n\ttitle: ComfyUI\n\tenabled: true\n\tsettings:\n")
    assert "\t\tExtraArgs: \n" in text
    # Nothing may update itself or download on a cold worker.
    for line in ("AutoUpdate: false", "UpdateManagedNodes: false", "FrontendVersion: None"):
        assert f"\t\t{line}\n" in text


def test_hartsyinference_never_falls_back_to_cpu_on_a_worker():
    assert "\t\tComputeBackend: cpu\n" in backends.render("hartsyinference", prewarm=True)
    text = backends.render("hartsyinference", prewarm=False)
    assert "\t\tComputeBackend: cuda\n" in text and "ComputeBackend: auto" not in text


def test_extra_backends_follow_the_images_own_and_take_prewarm_overrides():
    extra = backends.check_extra([{"type": "audio-backend", "title": "AudioLab",
                                   "settings": {"Device": "cuda", "Enabled": True}, "prewarm_settings": {"Device": "cpu"}},
                                  {"type": "other"}])
    text = backends.render("hartsyinference", prewarm=False, extra=extra)
    assert "1:\n\ttype: audio-backend\n\ttitle: AudioLab\n\tenabled: true\n\tsettings:\n\t\tDevice: cuda\n\t\tEnabled: true\n" in text
    assert "2:\n\ttype: other\n\ttitle: other\n\tenabled: true\n\tsettings:\n" in text
    assert "\t\tDevice: cpu\n" in backends.render("hartsyinference", prewarm=True, extra=extra)
    assert text.count("\ttype: ") == 3


@pytest.mark.parametrize("extra", [
    {"type": "x"},
    [{"type": "bad type"}],
    [{"type": "x", "id": 0}],
    [{"type": "x", "title": "a:b"}],
    [{"type": "x", "settings": {"bad key": 1}}],
    [{"type": "x", "settings": {"Key": "two\nlines"}}],
    [{"type": "x", "settings": {"Key": "back\\slash"}}],
    [{"type": "x", "settings": {"Key": ["list"]}}],
    [{"type": "x", "prewarm_settings": {"Key": None}}],
])
def test_extra_backends_are_validated(extra):
    with pytest.raises(SystemExit):
        backends.check_extra(extra)


# ── prewarm.py ───────────────────────────────────────────────────────────────

LOADED = "12:00:00.000 [Debug] Don't need to rebuild extension src/Extensions/SwarmUI-HartsyInference/SwarmUI-HartsyInference.csproj, already built."


def test_a_clean_startup_log_passes_the_extension_check():
    lines = ["12:00:00.000 [Init] Prepping extension: Hartsy.Extensions.HartsyInference...", LOADED,
             "12:00:01.000 [Debug] [ComfyUI-0/STDERR] Import times for custom nodes:"]
    assert prewarm.find_problems(lines, ["SwarmUI-HartsyInference"]) == []
    assert prewarm.find_problems(lines, []) == []


def test_an_expected_extension_that_did_not_load_fails_the_build():
    problems = prewarm.find_problems([LOADED], ["SwarmUI-HartsyInference", "SwarmUI-AudioLab"])
    assert problems == ["extension 'SwarmUI-AudioLab' was not loaded from a prebuilt DLL"]
    # A folder whose name merely starts the same is a different extension.
    assert prewarm.find_problems([LOADED], ["SwarmUI-Hartsy"]) != []


@pytest.mark.parametrize("line", [
    "[Debug] Building extension project: src/Extensions/X/X.csproj...",
    "[Error] Build of extension project src/Extensions/X/X.csproj failed! Raw output:",
    "[Error] Failed to build extension in folder SwarmUI/src/Extensions/X: boom",
    "[Error] Failed to load or prep built extension in folder SwarmUI/src/Extensions/X: boom",
    "[Error] Failed to create extension of type X.Y: boom",
    "[Error] Could not determine path for extension 'X'. Searched in src/Extensions/X for 'X.cs'",
    "[Error] Multiple extensions with the same name X! Something will break.",
    "[Error] Unknown backend type 'audio-backend' in save file, skipping backend #1.",
    "[Debug] [ComfyUI-0/STDERR]    0.0 seconds (IMPORT FAILED): /opt/swarmui/src/x/custom_nodes/y",
    "[Debug] [ComfyUI-0/STDERR] Cannot import /x/y module for custom nodes: No module named 'z'",
])
def test_every_silent_load_failure_fails_the_build(line):
    problems = prewarm.find_problems([LOADED, line], ["SwarmUI-HartsyInference"])
    assert len(problems) == 1 and line.strip() in problems[0]


def test_a_failed_pip_install_by_swarmui_fails_the_build():
    ok = "[Debug] [ComfyUI (Installing 'kornia')/STDOUT] Successfully installed kornia-0.8.1"
    bad = "[Debug] [ComfyUI (Updating 'numpy')/STDERR] ERROR: Cannot install numpy==1.26.4 because these package versions have conflicting dependencies."
    assert prewarm.find_problems([LOADED, ok], ["SwarmUI-HartsyInference"]) == []
    problems = prewarm.find_problems([LOADED, ok, bad], ["SwarmUI-HartsyInference"])
    assert len(problems) == 1 and "failed to install" in problems[0] and "numpy==1.26.4" in problems[0]
    # An error line from anything else is not a pip failure.
    assert prewarm.find_problems([LOADED, "[Debug] [ComfyUI-0/STDERR] ERROR: lora key not loaded"], []) == []


def test_cleanup_keeps_only_the_backend_config_and_what_the_image_asked_for(tmp_path, monkeypatch):
    monkeypatch.setattr(prewarm, "SWARM_DIR", str(tmp_path))
    data = tmp_path / "Data"
    (data / "Users").mkdir(parents=True)
    (data / "AudioLab").mkdir()
    for name in ("Backends.fds", "Settings.fds", "AudioLabInstalledEngines.json", "Users/x.ldb", "AudioLab/keep.json"):
        (data / name).write_text("x", encoding="utf-8")
    (tmp_path / "Output").mkdir()
    prewarm.clean_runtime_state(["AudioLabInstalledEngines.json", "AudioLab"])
    assert sorted(p.name for p in data.iterdir()) == ["AudioLab", "AudioLabInstalledEngines.json", "Backends.fds"]
    assert not (tmp_path / "Output").exists()
    prewarm.clean_runtime_state()
    assert [p.name for p in data.iterdir()] == ["Backends.fds"]


# ── write_manifest.py ────────────────────────────────────────────────────────

manifest = load("write_manifest")
COLLECTED = {"python": "3.12.3", "extensions": [], "engines": [], "environments": {"worker": ["pip==26.3"], "comfyui": []}}


def test_the_base_build_starts_the_manifest():
    made = manifest.update(None, COLLECTED, "base", "1.0.0", "abc", {"backend": "comfyui"}, "2026-12-02T00:00:00Z")
    assert made["schema"] == 1 and made["provider"] == "base" and made["python"] == "3.12.3"
    assert made["facts"] == {"backend": "comfyui"}
    assert made["layers"] == [{"provider": "base", "version": "1.0.0", "revision": "abc", "built": "2026-12-02T00:00:00Z"}]


def test_an_image_built_on_top_adds_a_layer_and_rereads_the_image():
    base = manifest.update(None, COLLECTED, "base", "1.0.0", "abc", {"backend": "comfyui", "cuda_image": "x@sha256:1"}, "t1")
    later = dict(COLLECTED, extensions=[{"folder": "SwarmUI-AudioLab", "engine": "2.0.0"}], engines=["2.0.0"])
    made = manifest.update(base, later, "runpod", "2.0.0", "", {"base_image": "base@sha256:2"}, "t2")
    assert made["provider"] == "runpod"
    assert [layer["provider"] for layer in made["layers"]] == ["base", "runpod"]
    # An empty value is left out of a layer rather than recorded as known.
    assert "revision" not in made["layers"][1]
    assert made["facts"] == {"backend": "comfyui", "cuda_image": "x@sha256:1", "base_image": "base@sha256:2"}
    assert made["extensions"] == later["extensions"] and made["engines"] == ["2.0.0"]
    # The earlier manifest is not changed in place.
    assert len(base["layers"]) == 1 and "base_image" not in base["facts"]
