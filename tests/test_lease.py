"""Lease lifecycle against fake SwarmUI process and API objects."""

from __future__ import annotations

import asyncio
import logging

import pytest

from swarmui_worker.config import WorkerConfig
from swarmui_worker.idle import REASON_EXITED, REASON_IDLE, REASON_UNRESPONSIVE
from swarmui_worker.models import build_shadow_tree
from swarmui_worker.supervisor import (BACKENDS_ERRORED, BACKENDS_LOADING, BACKENDS_NONE, BACKENDS_RUNNING,
                                       BACKENDS_UNKNOWN, Supervisor)


class FakeProcess:
    def __init__(self):
        self.running = True


class FakeApi:
    def __init__(self, responses, interrupt=None, backends=None):
        self.responses = list(responses)
        self.calls: list[str] = []
        self.interrupt = interrupt or {"success": True}
        self.backends = list(backends or [])

    async def call(self, route, body=None):
        self.calls.append(route)
        if route == "InterruptAll":
            if isinstance(self.interrupt, Exception):
                raise self.interrupt
            return self.interrupt
        if route == "ListBackends":
            item = self.backends.pop(0) if len(self.backends) > 1 else self.backends[0]
            if isinstance(item, Exception):
                raise item
            return item
        if route != "GetGlobalStatus":
            return {"success": True}
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item


IDLE = {"status": {"live_gens": 0, "waiting_gens": 0, "loading_models": 0, "waiting_backends": 0}}
BUSY = {"status": {"live_gens": 1, "waiting_gens": 0, "loading_models": 0, "waiting_backends": 0}}


def make_supervisor(tmp_path, api, **env) -> Supervisor:
    config = WorkerConfig.from_env({"SWARMUI_DIR": str(tmp_path), "SWARMUI_POLL_INTERVAL": "0.5", **env})
    sup = Supervisor(config)
    sup.api = api
    sup.process = FakeProcess()
    return sup


def fast_clock(monkeypatch, step: float = 120.0):
    """Makes time.monotonic jump `step` seconds per call, and sleeps instant."""
    now = [0.0]

    def tick():
        now[0] += step
        return now[0]
    monkeypatch.setattr("swarmui_worker.supervisor.time.monotonic", tick)
    monkeypatch.setattr("swarmui_worker.idle.time.monotonic", tick)

    real_sleep = asyncio.sleep

    async def no_sleep(_):
        await real_sleep(0)
    monkeypatch.setattr("swarmui_worker.supervisor.asyncio.sleep", no_sleep)


def test_dead_api_ends_lease_as_unresponsive(tmp_path, monkeypatch):
    fast_clock(monkeypatch)
    sup = make_supervisor(tmp_path, FakeApi([BUSY, RuntimeError("connection refused")]))
    assert asyncio.run(sup.wait_for_release()) == REASON_UNRESPONSIVE


def test_error_reply_counts_as_failure(tmp_path, monkeypatch):
    fast_clock(monkeypatch)
    sup = make_supervisor(tmp_path, FakeApi([{"error": "broken", "error_id": "x"}]))
    assert asyncio.run(sup.wait_for_release()) == REASON_UNRESPONSIVE


def test_short_api_hiccup_does_not_end_a_busy_lease(tmp_path, monkeypatch):
    fast_clock(monkeypatch, step=1.0)
    api = FakeApi([BUSY, RuntimeError("timeout"), BUSY] + [IDLE] * 400)
    sup = make_supervisor(tmp_path, api, SWARMUI_IDLE_SECONDS="60")
    assert asyncio.run(sup.wait_for_release()) == REASON_IDLE


def test_exited_swarm_ends_lease(tmp_path):
    sup = make_supervisor(tmp_path, FakeApi([IDLE]))
    sup.process.running = False
    assert asyncio.run(sup.wait_for_release()) == REASON_EXITED


def test_end_lease_revokes_interrupts_then_wipes(tmp_path):
    api = FakeApi([IDLE])
    sup = make_supervisor(tmp_path, api)
    out = tmp_path / "Output" / "local"
    out.mkdir(parents=True)
    (out / "image.png").write_bytes(b"x")

    async def body():
        info = await sup.begin_lease()
        assert info.token
        with pytest.raises(RuntimeError):
            await sup.begin_lease()
        await sup.end_lease()
    asyncio.run(body())
    assert api.calls == ["InterruptAll"]
    assert not any((tmp_path / "Output").iterdir())
    assert sup.gateway._token is None


def test_non_finite_limits_fall_back_to_defaults(tmp_path):
    sup = make_supervisor(tmp_path, FakeApi([IDLE]), SWARMUI_MAX_LEASE_SECONDS="3600")
    assert sup.lease_limits(float("nan"), float("inf"), float("nan")) == (120.0, 600.0, 3600.0)


def test_shadow_root_may_not_overlap_models(tmp_path):
    models = tmp_path / "models"
    (models / "Lora").mkdir(parents=True)
    with pytest.raises(ValueError):
        build_shadow_tree(str(models), str(models))
    with pytest.raises(ValueError):
        build_shadow_tree(str(models), str(tmp_path))
    with pytest.raises(ValueError):
        build_shadow_tree(str(models), str(models / "Lora"))
    assert (models / "Lora").is_dir()


@pytest.mark.parametrize("interrupt", [RuntimeError("connection refused"), {"error": "boom", "error_id": "x"}])
def test_unconfirmed_interrupt_retires_the_worker(tmp_path, interrupt):
    sup = make_supervisor(tmp_path, FakeApi([IDLE], interrupt=interrupt))

    async def body():
        await sup.begin_lease()
        await sup.end_lease()
        assert sup.retired and sup.gateway._token is None
        with pytest.raises(RuntimeError, match="retired"):
            await sup.begin_lease()
        await asyncio.wait_for(sup.watch_process(), 2)
    asyncio.run(body())


def backends(status_name: str) -> dict:
    return {"0": {"id": 0, "type": "hartsyinference", "status": status_name, "enabled": True}}


def wait_for_backends(sup: Supervisor, deadline: float = 10 ** 9) -> None:
    asyncio.run(sup._wait_for_backends(deadline))


def test_start_waits_until_the_backends_run(tmp_path, monkeypatch):
    fast_clock(monkeypatch, step=1.0)
    api = FakeApi([IDLE], backends=[backends("waiting"), backends("loading"), backends("running")])
    sup = make_supervisor(tmp_path, api)
    wait_for_backends(sup)
    assert api.calls == ["ListBackends"] * 3
    assert sup.backend_state.status == BACKENDS_RUNNING
    assert sup.state_report()["backends"]["backends"] == [{"id": "0", "type": "hartsyinference", "status": "running"}]


def test_a_backend_that_stays_errored_is_reported_with_swarmuis_error(tmp_path, monkeypatch):
    fast_clock(monkeypatch, step=1.0)
    sup = make_supervisor(tmp_path, FakeApi([IDLE], backends=[backends("errored")]))
    sup._errors.emit(logging.LogRecord("swarmui", logging.INFO, "", 0, "%s",
                                       ("12:00:00.000 [Error] CUDA driver 550 is older than the required 580",), None))
    wait_for_backends(sup)
    assert sup.backend_state.status == BACKENDS_ERRORED
    assert sup.backend_state.error == "CUDA driver 550 is older than the required 580"


def test_a_backend_errored_for_one_check_is_given_a_second(tmp_path, monkeypatch):
    fast_clock(monkeypatch, step=1.0)
    sup = make_supervisor(tmp_path, FakeApi([IDLE], backends=[backends("errored"), backends("loading"), backends("running")]))
    wait_for_backends(sup)
    assert sup.backend_state.status == BACKENDS_RUNNING


def test_backends_still_loading_at_the_deadline_do_not_block_the_worker(tmp_path, monkeypatch):
    fast_clock(monkeypatch, step=100.0)
    sup = make_supervisor(tmp_path, FakeApi([IDLE], backends=[backends("loading")]))
    wait_for_backends(sup, deadline=250.0)
    assert sup.backend_state.status == BACKENDS_LOADING


def test_no_backend_and_a_silent_api_are_told_apart(tmp_path, monkeypatch):
    fast_clock(monkeypatch, step=100.0)
    sup = make_supervisor(tmp_path, FakeApi([IDLE], backends=[{}]))
    wait_for_backends(sup)
    assert sup.backend_state.status == BACKENDS_NONE
    sup = make_supervisor(tmp_path, FakeApi([IDLE], backends=[RuntimeError("connection refused")]))
    wait_for_backends(sup, deadline=250.0)
    assert sup.backend_state.status == BACKENDS_UNKNOWN and "connection refused" in sup.backend_state.error


def test_start_gives_the_backends_a_window_of_their_own(tmp_path, monkeypatch):
    """Preparing the models and starting SwarmUI must not eat the time the backends get to come up."""
    import swarmui_worker.supervisor as supervisor_mod
    from swarmui_worker.models import ModelState

    sup = make_supervisor(tmp_path, FakeApi([IDLE], backends=[backends("running")]), SWARMUI_BOOT_TIMEOUT="100")
    clock = [1000.0]
    monkeypatch.setattr(supervisor_mod.time, "monotonic", lambda: clock[0])

    def prepare(*args):
        clock[0] += 90  # a slow volume walk
        return "", ModelState("empty", "", 0)

    class Gateway:
        async def set_token(self, token): pass
        async def start(self, *args): pass
        def set_upstream_ready(self, ready): pass

    class Process:
        running = True
        async def start(self): pass
        async def wait_until_up(self, api, timeout): clock[0] += 5

    seen = []

    async def wait(deadline):
        seen.append(deadline - clock[0])

    monkeypatch.setattr(supervisor_mod, "prepare_model_root", prepare)
    monkeypatch.setattr(supervisor_mod, "write_settings", lambda *a: None)
    sup.gateway, sup.process = Gateway(), Process()
    monkeypatch.setattr(sup, "_wait_for_backends", wait)
    asyncio.run(sup.start())
    assert seen == [100.0]  # the full boot timeout, not what was left of it after 95 seconds


def test_swarmuis_output_reaches_the_error_capture_whatever_the_log_level():
    from swarmui_worker.swarm import SwarmProcess, swarm_log
    from swarmui_worker.supervisor import RecentErrors

    errors = RecentErrors()
    process = SwarmProcess("/nowhere", 7801, on_line=errors.feed)
    previous = swarm_log.level
    swarm_log.setLevel(logging.CRITICAL)  # as SWARMUI_LOG_LEVEL=ERROR would leave the info-level relay
    try:
        process._relay_line("12:00:00.000 [Error] backend exploded")
    finally:
        swarm_log.setLevel(previous)
    assert errors.text() == "backend exploded"


def test_a_lease_ending_clears_swarmuis_error_lines_so_the_next_holder_never_sees_them(tmp_path):
    sup = make_supervisor(tmp_path, FakeApi([IDLE]))

    async def body():
        await sup.begin_lease()
        sup._errors.feed("12:00:00.000 [Error] generation of 'a private prompt' failed")
        assert "private prompt" in sup._errors.text()
        await sup.end_lease()
    asyncio.run(body())
    assert sup._errors.text() == ""
