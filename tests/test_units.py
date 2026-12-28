"""Pure-logic tests: idle state machine, activity parsing, config, redaction, model tree."""

from __future__ import annotations

import base64
import json
import logging
import os
import traceback

import pytest

from swarmui_worker import logs
from swarmui_worker.config import ConfigError, WorkerConfig
from swarmui_worker.idle import (REASON_IDLE, REASON_MAX_LIFETIME, REASON_NEVER_USED, IdleMonitor,
                                 is_busy)
from swarmui_worker.models import (MODELS_EMPTY, MODELS_FAILED, MODELS_NONE, MODELS_READY, build_shadow_tree,
                                   count_model_files, find_model_root, prepare_model_root)
from swarmui_worker.startup import TRANSPORT_KEY, StartupConfig, volume_mounts
from swarmui_worker.startup import main as startup_main
from swarmui_worker.supervisor import (BACKENDS_ERRORED, BACKENDS_LOADING, BACKENDS_NONE, BACKENDS_RUNNING,
                                       BACKENDS_UNKNOWN, RecentErrors, summarize_backends)
from swarmui_worker.swarm import child_env, write_settings


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def status(**counts: int) -> dict:
    base = {"live_gens": 0, "waiting_gens": 0, "loading_models": 0, "waiting_backends": 0}
    base.update(counts)
    return {"status": base}


# ── is_busy ──────────────────────────────────────────────────────────────────

def test_is_busy_counts_only_generation_work():
    assert not is_busy(status())
    for key in ("live_gens", "waiting_gens", "loading_models", "waiting_backends"):
        assert is_busy(status(**{key: 1}))


def test_is_busy_treats_unknown_shapes_as_busy():
    assert is_busy({})
    assert is_busy({"status": "weird"})
    assert is_busy({"status": {"live_gens": "1"}})


# ── IdleMonitor ──────────────────────────────────────────────────────────────

def test_startup_grace_holds_then_releases_unused_lease():
    clock = Clock()
    m = IdleMonitor(idle_seconds=120, startup_grace_seconds=600, max_seconds=0, clock=clock)
    clock.now += 599
    m.observe(False)
    assert m.release_reason() is None
    clock.now += 1
    assert m.release_reason() == REASON_NEVER_USED


def test_idle_counts_from_last_activity_not_from_start():
    clock = Clock()
    m = IdleMonitor(idle_seconds=120, startup_grace_seconds=600, max_seconds=0, clock=clock)
    clock.now += 500
    m.observe(True)
    clock.now += 119
    m.observe(False)
    assert m.release_reason() is None
    clock.now += 1
    assert m.release_reason() == REASON_IDLE


def test_never_releases_while_busy_even_past_cap():
    clock = Clock()
    m = IdleMonitor(idle_seconds=10, startup_grace_seconds=10, max_seconds=60, clock=clock)
    clock.now += 1000
    m.observe(True)
    assert m.release_reason() is None
    m.observe(False)
    assert m.release_reason() == REASON_MAX_LIFETIME


# ── WorkerConfig ─────────────────────────────────────────────────────────────

def test_config_defaults():
    c = WorkerConfig.from_env({})
    assert c.swarm_port == 7810 and c.public_port == 7801
    assert c.token is None and c.shadow_models and not c.allow_url_login


@pytest.mark.parametrize("env,fragment", [
    ({"SWARMUI_INTERNAL_PORT": "7801"}, "must differ"),
    ({"SWARMUI_IDLE_SECONDS": "abc"}, "must be a number"),
    ({"SWARMUI_IDLE_SECONDS": "1"}, "at least"),
    ({"SWARMUI_SHADOW_MODELS": "maybe"}, "true or false"),
    ({"SWARMUI_WORKER_TOKEN": "t" * 40}, "set worker_token in SWARMUI_WORKER_CONFIG"),
    ({"SWARMUI_PUBLIC_PORT": "7900"}, "set public_port in SWARMUI_WORKER_CONFIG"),
])
def test_config_rejects_bad_values(env, fragment):
    with pytest.raises(ConfigError, match=fragment):
        WorkerConfig.from_env(env)


def test_config_takes_the_token_and_port_from_the_startup_config():
    token = "t" * 40
    raw = encode({"worker_token": token, "public_port": 7900})
    try:
        c = WorkerConfig.from_env({TRANSPORT_KEY: raw})
        assert c.token == token and c.public_port == 7900
        assert token not in repr(c) and token not in repr(StartupConfig.parse(raw))
        # Neither the token nor the encoded value that holds it may reach a log line.
        assert logs.redact(f"{raw} {token}") == f"{logs.REDACTED} {logs.REDACTED}"
    finally:
        logs.forget_secret(token)
        logs.forget_secret(raw)
    with pytest.raises(ConfigError, match="must differ"):
        WorkerConfig.from_env({TRANSPORT_KEY: encode({"public_port": 7810})})


# ── StartupConfig ────────────────────────────────────────────────────────────

def encode(data) -> str:
    """The way the Cloud Backends extension sends a config: unpadded base64url JSON."""
    text = data if isinstance(data, str) else json.dumps(data)
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def test_startup_config_defaults_when_absent_or_blank():
    assert StartupConfig.from_env({}) == StartupConfig()
    assert StartupConfig.from_env({TRANSPORT_KEY: "  ", "SWARMUI_WORKER_TOKEN": " "}) == StartupConfig()
    assert StartupConfig.parse("{}") == StartupConfig(worker_token=None, public_port=7801, volume_path=None)


@pytest.mark.parametrize("length", range(32, 36))
def test_startup_config_reads_plain_and_base64url_json(length):
    # Four token lengths cover every base64 padding case.
    data = {"worker_token": "a" * length, "public_port": 7802, "volume_path": "/workspace"}
    expected = StartupConfig(worker_token="a" * length, public_port=7802, volume_path="/workspace")
    assert StartupConfig.parse(json.dumps(data)) == expected
    assert StartupConfig.parse(encode(data)) == expected


def test_startup_config_reads_what_the_extension_sends():
    # Produced by CloudWorkerConfig.Encode() in SwarmUI-CloudBackends, whose tests pin the same value.
    sent = ("eyJ3b3JrZXJfdG9rZW4iOiJhYmNkZWZnaGlqa2xtbm9wcXJzdHV2d3h5ejAxMjM0NSIsInB1YmxpY19wb3J0Ijo3ODAyLCJ2b2x1bWVfcGF0aCI6Ii93b3Jrc3BhY2UifQ")
    assert StartupConfig.parse(sent) == StartupConfig("abcdefghijklmnopqrstuvwxyz012345", 7802, "/workspace")


def test_startup_config_reads_blank_and_null_fields_as_unset():
    assert StartupConfig.parse('{"worker_token": " ", "public_port": null, "volume_path": ""}') == StartupConfig()


@pytest.mark.parametrize("raw,fragment", [
    ("not base64!", "JSON object"),
    ("__4", "JSON object"),  # base64url of bytes that are not UTF-8
    (encode("nope"), "not valid JSON"),
    ("{oops", "not valid JSON"),
    (encode("[]"), "must be a JSON object"),
    ('{"worker_token": "short"}', "at least 32"),
    ('{"worker_token": 12345678901234567890123456789012345}', "must be a string"),
    ('{"public_port": "7801"}', "must be an integer"),
    ('{"public_port": true}', "must be an integer"),
    ('{"public_port": 7801.0}', "must be an integer"),
    ('{"public_port": 0}', "between"),
    ('{"public_port": 70000}', "between"),
    ('{"volume_path": "workspace"}', "absolute path"),
    ('{"volume_path": "/a\\n/b"}', "absolute path"),
    ('{"volume_path": "/a\\u0000b"}', "control characters"),
    ('{"volume_path": "/a\\ud800"}', "control characters"),
    (json.dumps({"worker_token": "a" * 40 + "\n" + "b"}), "printable ASCII"),
    (json.dumps({"worker_token": "a" * 40 + " b"}), "printable ASCII"),
    (json.dumps({"worker_token": "\u00e9" * 40}), "printable ASCII"),
    (json.dumps({"worker_token": "a" * 40 + "\ud800"}), "printable ASCII"),
    ('{"worker_tokn": "x"}', "unknown field"),
    ('{"public_port": 1, "public_port": 2}', "duplicate field"),
])
def test_startup_config_rejects_bad_values(raw, fragment):
    with pytest.raises(ConfigError, match=fragment):
        StartupConfig.parse(raw)


@pytest.mark.parametrize("raw", ['{"worker_token": "sekrit"}', '{"sekrit": 1}', '{"worker_token": "sekrit', "sekrit!", encode("sekrit")])
def test_config_error_never_echoes_the_value(raw):
    with pytest.raises(ConfigError) as info:
        WorkerConfig.from_env({TRANSPORT_KEY: raw})
    shown = "".join(traceback.format_exception(info.value))
    assert "sekrit" not in str(info.value) and raw not in str(info.value)
    # The chained cause is suppressed too, so a logged traceback cannot show it either.
    assert "JSONDecodeError" not in shown


def test_entrypoint_command_prints_only_the_volume_path(monkeypatch, capsys):
    monkeypatch.setenv(TRANSPORT_KEY, encode({"worker_token": "z" * 40, "volume_path": "/runpod-volume"}))
    assert startup_main(["volume_path"]) == 0
    assert capsys.readouterr().out == "/runpod-volume\n"
    assert startup_main(["worker_token"]) == 2
    assert "z" * 40 not in "".join(capsys.readouterr())
    monkeypatch.delenv(TRANSPORT_KEY)
    assert startup_main(["volume_path"]) == 0
    assert capsys.readouterr().out == "\n"
    monkeypatch.setenv(TRANSPORT_KEY, "{oops")
    assert startup_main(["volume_path"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "not valid JSON" in captured.err


def test_swarmui_never_receives_the_worker_config():
    env = child_env({TRANSPORT_KEY: "x", "RUNPOD_API_KEY": "y", "PATH": "/bin"})
    assert env == {"PATH": "/bin"}


# ── Redaction ────────────────────────────────────────────────────────────────

def test_redacting_filter_scrubs_messages_args_and_tracebacks():
    secret = "s" * 40
    logs.register_secret(secret)
    try:
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "key=%s", (secret,), None)
        logs.RedactingFilter().filter(record)
        assert secret not in record.getMessage()
        try:
            raise RuntimeError(f"boom {secret}")
        except RuntimeError:
            import sys
            record = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
        logs.RedactingFilter().filter(record)
        assert secret not in record.exc_text
    finally:
        logs.forget_secret(secret)
    assert logs.redact(secret) == secret


# ── Shadow model tree ────────────────────────────────────────────────────────

def _can_symlink() -> bool:
    """Windows only lets a process create symlinks with Developer Mode or elevation; Linux (the worker, and CI) always can."""
    import tempfile
    with tempfile.TemporaryDirectory() as folder:
        try:
            os.symlink(folder, os.path.join(folder, "link"))
        except OSError:
            return False
    return True


needs_symlinks = pytest.mark.skipif(not _can_symlink(), reason="this machine cannot create symlinks (Windows without Developer Mode)")

@needs_symlinks
def test_shadow_tree_links_files_and_keeps_metadata_dbs_private(tmp_path):
    src = tmp_path / "volume"
    (src / "Stable-Diffusion" / "sub").mkdir(parents=True)
    (src / "Stable-Diffusion" / "a.safetensors").write_bytes(b"x")
    (src / "Stable-Diffusion" / "sub" / "b.safetensors").write_bytes(b"y")
    (src / "Stable-Diffusion" / "model_metadata.ldb").write_bytes(b"db")
    (src / "Stable-Diffusion" / "model_metadata-log.ldb").write_bytes(b"db")
    shadow = tmp_path / "shadow"
    assert build_shadow_tree(str(src), str(shadow)) == 2
    link = shadow / "Stable-Diffusion" / "a.safetensors"
    assert link.is_symlink() and link.read_bytes() == b"x"
    assert (shadow / "Stable-Diffusion" / "sub" / "b.safetensors").is_symlink()
    assert not (shadow / "Stable-Diffusion" / "model_metadata.ldb").exists()
    # A worker writing its own db lands on local disk, not the shared volume.
    (shadow / "Stable-Diffusion" / "model_metadata.ldb").write_bytes(b"mine")
    assert (src / "Stable-Diffusion" / "model_metadata.ldb").read_bytes() == b"db"


@needs_symlinks
def test_shadow_tree_rebuild_replaces_old_tree_and_survives_cycles(tmp_path):
    src = tmp_path / "volume"
    (src / "Lora").mkdir(parents=True)
    (src / "Lora" / "x.safetensors").write_bytes(b"1")
    os.symlink(src, src / "Lora" / "loop")
    shadow = tmp_path / "shadow"
    build_shadow_tree(str(src), str(shadow))
    (src / "Lora" / "x.safetensors").unlink()
    (src / "Lora" / "y.safetensors").write_bytes(b"2")
    build_shadow_tree(str(src), str(shadow))
    assert not (shadow / "Lora" / "x.safetensors").exists()
    assert (shadow / "Lora" / "y.safetensors").is_symlink()


def test_shadow_tree_missing_root_is_a_clear_error(tmp_path):
    with pytest.raises(FileNotFoundError, match="does not exist"):
        build_shadow_tree(str(tmp_path / "nope"), str(tmp_path / "shadow"))


def test_tls_config_must_be_paired_and_exist(tmp_path):
    with pytest.raises(ConfigError, match="set together"):
        WorkerConfig.from_env({"SWARMUI_TLS_CERT": "/x"})
    with pytest.raises(ConfigError, match="does not exist"):
        WorkerConfig.from_env({"SWARMUI_TLS_CERT": "/nope.crt", "SWARMUI_TLS_KEY": "/nope.key"})
    (tmp_path / "c").write_text("x")
    (tmp_path / "k").write_text("x")
    c = WorkerConfig.from_env({"SWARMUI_TLS_CERT": str(tmp_path / "c"), "SWARMUI_TLS_KEY": str(tmp_path / "k")})
    assert c.tls_cert.endswith("c")


def test_lease_limits_honor_client_values_within_bounds():
    from swarmui_worker.supervisor import Supervisor
    sup = Supervisor(WorkerConfig.from_env({"SWARMUI_MAX_LEASE_SECONDS": "3600"}))
    assert sup.lease_limits() == (120.0, 600.0, 3600.0)
    assert sup.lease_limits(300, 900, 1800) == (300.0, 900.0, 1800.0)
    # Out-of-range requests are clamped; the cap can only be lowered.
    assert sup.lease_limits(1, 99999, 99999) == (5.0, 3600.0, 3600.0)


def test_swarmui_log_level_is_optional_and_checked():
    assert WorkerConfig.from_env({}).swarm_log_level == ""
    assert WorkerConfig.from_env({"SWARMUI_SWARM_LOG_LEVEL": " Debug "}).swarm_log_level == "debug"
    with pytest.raises(ConfigError, match="SWARMUI_SWARM_LOG_LEVEL"):
        WorkerConfig.from_env({"SWARMUI_SWARM_LOG_LEVEL": "loud"})


def test_recent_errors_redacts_secrets():
    logs.register_secret("s3cret-worker-token-value-0123456789")
    try:
        errors = RecentErrors()
        errors.emit(logging.LogRecord("swarmui", logging.INFO, "", 0, "%s",
                                      ("12:00:00.000 [Error] refused s3cret-worker-token-value-0123456789",), None))
        assert "s3cret" not in errors.text() and "refused" in errors.text()
    finally:
        logs.forget_secret("s3cret-worker-token-value-0123456789")


# ── worker settings ──────────────────────────────────────────────────────────

def test_settings_turn_off_the_update_check_and_set_the_model_root(tmp_path):
    write_settings(str(tmp_path), "/models")
    text = (tmp_path / "Data" / "Settings.fds").read_text(encoding="utf-8")
    assert "IsInstalled: true\n" in text
    assert "Maintenance:\n\tCheckForUpdates: false\n" in text
    assert "Paths:\n\tModelRoot: /models\n" in text
    assert "Metadata:" not in text
    write_settings(str(tmp_path), "/shadow", True)
    text = (tmp_path / "Data" / "Settings.fds").read_text(encoding="utf-8")
    assert "Metadata:\n\tImageMetadataIncludeModelHash: false\n\tEditMetadataWriteJSON: true\n" in text
    write_settings(str(tmp_path), "")
    assert "ModelRoot" not in (tmp_path / "Data" / "Settings.fds").read_text(encoding="utf-8")


# ── model state ──────────────────────────────────────────────────────────────

def model_folder(root, *names):
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    root.mkdir(parents=True, exist_ok=True)
    return root


def test_only_model_files_are_counted(tmp_path):
    root = model_folder(tmp_path / "m", "Stable-Diffusion/a.safetensors", "Lora/sub/b.GGUF", "Lora/readme.txt",
                        "Stable-Diffusion/model_metadata.ldb")
    assert count_model_files(str(root)) == 2
    assert count_model_files(str(tmp_path / "missing")) == 0


def test_no_model_root_uses_the_image_models_or_reports_none(tmp_path):
    image = model_folder(tmp_path / "image")
    root, state = prepare_model_root("", True, str(tmp_path / "shadow"), str(image))
    assert root == "" and state.status == MODELS_NONE and state.files == 0
    model_folder(image, "diffusion_models/baked.safetensors")
    root, state = prepare_model_root("", True, str(tmp_path / "shadow"), str(image))
    assert root == "" and state.status == MODELS_READY and state.files == 1 and state.hidden_baked_files == 0


def test_model_root_reports_ready_empty_and_hidden_baked_models(tmp_path):
    image = model_folder(tmp_path / "image", "diffusion_models/baked.safetensors")
    volume = model_folder(tmp_path / "volume")
    root, state = prepare_model_root(str(volume), False, str(tmp_path / "shadow"), str(image))
    assert root == str(volume) and state.status == MODELS_EMPTY and state.hidden_baked_files == 1
    model_folder(volume, "Stable-Diffusion/a.safetensors", "Lora/b.safetensors")
    root, state = prepare_model_root(str(volume), False, str(tmp_path / "shadow"), str(image))
    assert state.status == MODELS_READY and state.files == 2 and state.hidden_baked_files == 1
    assert state.to_json() == {"status": "ready", "root": str(volume), "files": 2, "hidden_baked_files": 1, "detail": ""}


def test_model_root_given_as_the_image_models_hides_nothing(tmp_path):
    image = model_folder(tmp_path / "image", "diffusion_models/baked.safetensors")
    _, state = prepare_model_root(str(image), False, str(tmp_path / "shadow"), str(image))
    assert state.status == MODELS_READY and state.files == 1 and state.hidden_baked_files == 0


@needs_symlinks
def test_shadowed_model_root_is_linked_and_counted(tmp_path):
    volume = model_folder(tmp_path / "volume", "Stable-Diffusion/a.safetensors")
    shadow = tmp_path / "shadow"
    root, state = prepare_model_root(str(volume), True, str(shadow), str(tmp_path / "image"))
    assert root == str(shadow) and state.status == MODELS_READY and state.files == 1
    assert (shadow / "Stable-Diffusion" / "a.safetensors").is_symlink()


def test_unusable_model_root_falls_back_instead_of_stopping_the_worker(tmp_path):
    image = model_folder(tmp_path / "image", "diffusion_models/baked.safetensors")
    root, state = prepare_model_root(str(tmp_path / "missing"), True, str(tmp_path / "shadow"), str(image))
    assert root == "" and state.status == MODELS_FAILED and state.files == 1 and "does not exist" in state.detail
    volume = model_folder(tmp_path / "volume", "a.safetensors")
    # A shadow root inside the model root would be wiped along with the models.
    root, state = prepare_model_root(str(volume), True, str(volume / "shadow"), str(image))
    assert root == "" and state.status == MODELS_FAILED and (volume / "a.safetensors").exists()


# ── choosing the model root ──────────────────────────────────────────────────

def test_a_configured_volume_path_is_the_only_place_searched(tmp_path):
    volume = tmp_path / "volume"
    other = model_folder(tmp_path / "other" / "Models", "Stable-Diffusion/a.safetensors").parent
    model_folder(volume / "Models")
    root, notes, problem = find_model_root(str(volume), [str(other)])
    # The other mount point has models and the configured one has none, and it is still not used.
    assert root == str(volume / "Models") and "0 model files" in notes[0] and problem == ""


def test_a_configured_volume_path_with_no_models_folder_is_a_problem_not_a_fallback(tmp_path):
    other = model_folder(tmp_path / "other" / "Models", "Stable-Diffusion/a.safetensors").parent
    (tmp_path / "bare").mkdir()
    root, _, problem = find_model_root(str(tmp_path / "bare"), [str(other)])
    assert root == "" and "holds no Models folder" in problem
    root, _, problem = find_model_root(str(tmp_path / "missing"), [str(other)])
    assert root == "" and "does not exist" in problem


def test_a_volume_path_that_is_the_models_folder_is_used_as_it_is(tmp_path):
    named = model_folder(tmp_path / "vol" / "Models", "Lora/a.safetensors")
    assert find_model_root(str(named), [])[0] == str(named)
    # Recognised by what it holds, whatever it is called.
    unnamed = model_folder(tmp_path / "my-stuff", "diffusion_models/a.safetensors")
    assert find_model_root(str(unnamed), [])[0] == str(unnamed)


def test_a_mount_point_is_never_taken_for_the_models_folder_itself(tmp_path):
    # Someone's /workspace with a checkpoints folder in it is not a Models folder nobody configured.
    mount = model_folder(tmp_path / "workspace", "checkpoints/a.safetensors")
    assert find_model_root("", [str(mount)]) == ("", [f"No Models folder found on a volume (looked under {mount})"], "")


def test_the_version_1_layout_comes_first_unless_it_is_empty(tmp_path):
    volume = tmp_path / "volume"
    old = model_folder(volume / "SwarmUI" / "Models", "Stable-Diffusion/old.safetensors")
    new = model_folder(volume / "Models", "Stable-Diffusion/new.safetensors")
    root, notes, _ = find_model_root(str(volume), [])
    assert root == str(old) and len(notes) == 2 and "(using this one)" in notes[0]
    (old / "Stable-Diffusion" / "old.safetensors").unlink()
    root, notes, _ = find_model_root(str(volume), [])
    assert root == str(new) and "holds no model files" in notes[-1]


def test_without_a_volume_path_the_usual_mount_points_are_searched(tmp_path):
    first = tmp_path / "runpod-volume"
    second = tmp_path / "workspace"
    assert find_model_root("", [str(first), str(second)]) == (
        "", [f"No Models folder found on a volume (looked under {first}, {second})"], "")
    assert find_model_root("", []) == ("", [], "")
    model_folder(first / "Models")
    model_folder(second / "Models", "Stable-Diffusion/a.safetensors")
    # An empty folder on the first mount point loses to one with models on the second.
    assert find_model_root("", [str(first), str(second)])[0] == str(second / "Models")
    (second / "Models" / "Stable-Diffusion" / "a.safetensors").unlink()
    assert find_model_root("", [str(first), str(second)])[0] == str(first / "Models")


def test_the_worker_finds_the_models_on_its_volume_by_itself(tmp_path):
    image = model_folder(tmp_path / "image")
    volume = tmp_path / "volume"
    model_folder(volume / "Models", "Stable-Diffusion/a.safetensors")
    root, state = prepare_model_root("", False, str(tmp_path / "shadow"), str(image), volume_path=str(volume))
    assert root == str(volume / "Models") and state.status == MODELS_READY and state.root == str(volume / "Models")
    root, state = prepare_model_root("", False, str(tmp_path / "shadow"), str(image), mounts=[str(volume)])
    assert root == str(volume / "Models") and state.files == 1


def test_a_volume_with_no_models_folder_leaves_the_baked_models_in_use(tmp_path):
    # What Cloud Backends sets up for a new pod: a volume path is always configured, and the volume starts empty.
    image = model_folder(tmp_path / "image", "diffusion_models/baked.safetensors")
    (tmp_path / "volume").mkdir()
    for volume in (tmp_path / "volume", tmp_path / "missing"):
        root, state = prepare_model_root("", True, str(tmp_path / "shadow"), str(image), volume_path=str(volume))
        assert root == "" and state.status == MODELS_FAILED
        assert state.root == str(volume) and state.files == 1 and state.hidden_baked_files == 0
        assert str(volume) in state.detail
    assert not (tmp_path / "shadow").exists()


def test_an_explicit_model_root_is_taken_as_given_whatever_the_volume_holds(tmp_path):
    image = model_folder(tmp_path / "image")
    volume = tmp_path / "volume"
    model_folder(volume / "Models", "Stable-Diffusion/a.safetensors")
    chosen = model_folder(tmp_path / "chosen")
    root, state = prepare_model_root(str(chosen), False, str(tmp_path / "shadow"), str(image),
                                     volume_path=str(volume), mounts=[str(volume)])
    assert root == str(chosen) and state.status == MODELS_EMPTY and state.root == str(chosen)


def test_volume_mounts_come_from_the_environment_and_are_checked():
    assert volume_mounts({}) == ()
    assert volume_mounts({"SWARMUI_VOLUME_MOUNTS": " /runpod-volume : /workspace:"}) == ("/runpod-volume", "/workspace")
    assert WorkerConfig.from_env({"SWARMUI_VOLUME_MOUNTS": "/workspace"}).volume_mounts == ("/workspace",)
    assert WorkerConfig.from_env({TRANSPORT_KEY: '{"volume_path": "/vol"}'}).volume_path == "/vol"
    assert WorkerConfig.from_env({}).volume_path == ""
    with pytest.raises(ConfigError, match="SWARMUI_VOLUME_MOUNTS"):
        WorkerConfig.from_env({"SWARMUI_VOLUME_MOUNTS": "workspace"})


def test_the_model_root_command_shows_what_the_worker_would_pick(monkeypatch, capsys):
    asked = []

    def fake_find(volume_path, mounts):
        asked.append((volume_path, tuple(mounts)))
        if volume_path == "/bare":
            return "", [], "The configured volume path /bare holds no Models folder"
        return "/vol/Models", ["Models folder /vol/Models: 1 model files (using this one)"], ""
    monkeypatch.setattr("swarmui_worker.models.find_model_root", fake_find)
    monkeypatch.setenv("SWARMUI_VOLUME_MOUNTS", "/runpod-volume:/workspace")
    monkeypatch.setenv(TRANSPORT_KEY, json.dumps({"volume_path": "/vol"}))
    assert startup_main(["model_root"]) == 0
    out = capsys.readouterr()
    assert out.out == "/vol/Models\n" and "1 model files" in out.err
    monkeypatch.setenv(TRANSPORT_KEY, json.dumps({"volume_path": "/bare"}))
    assert startup_main(["model_root"]) == 0
    out = capsys.readouterr()
    assert out.out == "\n" and "holds no Models folder" in out.err
    assert asked == [("/vol", ("/runpod-volume", "/workspace")), ("/bare", ("/runpod-volume", "/workspace"))]
    monkeypatch.setenv(TRANSPORT_KEY, '{"unknown": 1}')
    assert startup_main(["model_root"]) == 2
    out = capsys.readouterr()
    assert out.out == "" and "Invalid configuration" in out.err
    assert startup_main(["model_root", "/extra"]) == 2
    assert startup_main(["nonsense"]) == 2


# ── backend state ────────────────────────────────────────────────────────────

def backend(status_name: str, kind: str = "comfyui_selfstart", enabled: bool = True) -> dict:
    return {"type": kind, "status": status_name, "enabled": enabled, "id": 0}


@pytest.mark.parametrize("reply,expected", [
    ({"0": backend("running")}, BACKENDS_RUNNING),
    ({"0": backend("running"), "1": backend("loading", "audio-backend")}, BACKENDS_LOADING),
    ({"0": backend("running"), "1": backend("errored", "audio-backend")}, BACKENDS_ERRORED),
    ({"0": backend("waiting")}, BACKENDS_LOADING),
    ({"0": backend("disabled"), "1": backend("running", enabled=False)}, BACKENDS_NONE),
    ({}, BACKENDS_NONE),
    ({"error": "nope", "error_id": "x"}, BACKENDS_UNKNOWN),
])
def test_backend_replies_are_summarized(reply, expected):
    assert summarize_backends(reply).status == expected


def test_backend_summary_lists_only_enabled_backends():
    state = summarize_backends({"0": backend("RUNNING"), "1": backend("disabled", "audio-backend")})
    assert state.to_json() == {"status": "running", "error": "",
                               "backends": [{"id": "0", "type": "comfyui_selfstart", "status": "running"}]}


def test_recent_errors_keeps_only_error_lines_newest_last():
    errors = RecentErrors(keep=3)
    for line in ("12:00:00.000 [Init] starting", "12:00:01.000 [Error] one", "12:00:02.000 [Warning] w",
                 "12:00:03.000 [Error] two", "12:00:04.000 [Error] three", "12:00:05.000 [Error] four"):
        errors.emit(logging.LogRecord("swarmui", logging.INFO, "", 0, "%s", (line,), None))
    assert errors.text() == "two | three | four"
    assert errors.text(last=1) == "four"
    assert len(errors.text(limit=5)) == 5
