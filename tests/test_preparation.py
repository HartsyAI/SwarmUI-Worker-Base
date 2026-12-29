"""Staging from a mounted cache through the authenticated gateway, without a GPU."""

from __future__ import annotations

import asyncio
import hashlib
import os

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from swarmui_worker import preparation
from swarmui_worker.config import ConfigError, WorkerConfig
from swarmui_worker.gateway import CANCEL_PATH, PREPARE_PATH
from swarmui_worker.idle import REASON_IDLE, REASON_MAX_LIFETIME
from swarmui_worker.models import build_shadow_tree
from swarmui_worker.preparation import ModelPreparation, parse_request
from swarmui_worker.supervisor import Supervisor
from swarmui_worker.swarm import child_env


class Swarm:
    """The worker must explicitly refresh. Only then does ListModels return what is on disk."""

    def __init__(self, shadow):
        self.shadow = shadow
        self.refreshes = 0
        self.listed = {}
        self.skip = 0
        self.unloaded = False

    async def call(self, route, body=None):
        if route == "GetGlobalStatus":
            return {"status": {}}
        if route == "InterruptAll":
            return {"success": True}
        if route == "FreeBackendMemory":
            assert body == {"system_ram": True}
            self.unloaded = True
            return {"result": True, "count": 1}
        if route == "ListModels":
            assert body["allowRemote"] is False
            return {"files": self.listed.get(body["subtype"], [])}
        assert route == "TriggerRefresh" and body["strong"]
        self.refreshes += 1
        if self.skip:
            self.skip -= 1
            return {}
        self.listed.clear()
        for folder, subtype in [("Stable-Diffusion", "Stable-Diffusion"), ("diffusion_models", "Stable-Diffusion"),
                                ("Lora", "LoRA"), ("VAE", "VAE")]:
            root = self.shadow / folder
            self.listed.setdefault(subtype, []).extend(
                {"name": f.relative_to(root).as_posix()} for f in root.rglob("*.safetensors"))
        return {}


def model(kind="LoRA", name="style.safetensors", data=b"abc"):
    return {"type": kind, "name": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def manifest(*files, key="a" * 32):
    return {"id": key, "files": list(files or [model()])}


@pytest.fixture
def worker(tmp_path):
    cache, shadow, original = tmp_path / "cache", tmp_path / "private", tmp_path / "Models"
    for folder in (cache, shadow, original):
        folder.mkdir()
    return ModelPreparation(str(cache), str(shadow), str(original), Swarm(shadow), 5)


async def finish(worker, body):
    response = worker.submit(body)
    if response["state"] == "pending":
        await asyncio.wait_for(worker.jobs[hashlib.sha256(body["id"].encode()).digest()].task, 5)
        response = worker.submit(body)
    return response


@pytest.mark.parametrize("change", [
    {"type": "Other"}, {"size": False}, {"size": 0}, {"size": 64 * 1024**3 + 1}, {"size": 1.2},
    {"sha256": "not-a-digest"}, {"sha256": "../../" + "a" * 58}, {"url": "https://example.invalid"},
    {"name": "style.ckpt"}, {"name": "/path.safetensors"}, {"name": "style/../x.safetensors"},
    {"name": "dir//name.safetensors"}, {"name": "x\\file.safetensors"}, {"name": ".safetensors"},
    {"name": "foo:bar.safetensors"}, {"name": "dir/ hidden.safetensors"}, {"name": "\0x.safetensors"},
    {"name": "a/" * 20 + "x.safetensors"}, {"name": "a" * 256 + ".safetensors"}
])
def test_rejects_invalid_file(change):
    with pytest.raises(ValueError):
        parse_request(manifest(model() | change))


@pytest.mark.parametrize("body", [
    None, {}, manifest(key="A" * 32), manifest(key="0" * 31), {"id": "a" * 32, "files": []},
    manifest(model("Stable-Diffusion"), model("Diffusion-Models")),
    manifest(*(model(name=f"{i}.safetensors") for i in range(33))),
    manifest(model() | {"size": 64 * 1024**3}, model(name="b.safetensors")),
])
def test_rejects_invalid_request(body):
    with pytest.raises(ValueError):
        parse_request(body)


@pytest.mark.parametrize("env", [
    {"SWARMUI_MODEL_CACHE_ROOT": "relative"}, {"SWARMUI_SHADOW_MODELS": "false"},
    {"SWARMUI_WORKER_CONFIG": '{"worker_token":"' + "t" * 48 + '"}'}, {"SWARMUI_SHADOW_ROOT": "/volume"},
    {"SWARMUI_SHADOW_ROOT": "/volume/cache/Models"}, {"SWARMUI_PREPARE_TIMEOUT": "0"},
    {"SWARMUI_SHADOW_ROOT": "/models", "SWARMUI_MODEL_ROOT": "/models"},
    {"SWARMUI_SHADOW_ROOT": "/shared/private", "SWARMUI_VOLUME_MOUNTS": "/shared"},
    {"SWARMUI_SHADOW_ROOT": "/shared", "SWARMUI_WORKER_CONFIG": '{"volume_path": "/shared/models"}'},
])
def test_opt_in_requires_private_tree_and_lease(env):
    with pytest.raises(ConfigError):
        WorkerConfig.from_env({"SWARMUI_MODEL_CACHE_ROOT": "/volume/cache", **env})


@pytest.mark.parametrize("url", [
    "http://store.example", "https://", "https://user:password@store.example", "https://store.example/path",
    "https://store.example?token=secret", "https://store.example/#anchor", "https://store.example:wrong",
    "https://store.example:0", "https://store.example:65536", "https://store.example\\other", "https://two hosts",
])
def test_source_must_be_an_https_origin(url):
    with pytest.raises(ConfigError) as ex:
        WorkerConfig.from_env({"SWARMUI_MODEL_SOURCE_URL": url})
    assert url not in str(ex.value)


def test_source_is_an_alternative_to_a_mount_and_not_passed_to_swarm(monkeypatch):
    monkeypatch.setenv("SWARMUI_MODEL_SOURCE_URL", "https://storage.example:8443/")
    config = WorkerConfig.from_env()
    assert config.model_source_url == "https://storage.example:8443"
    assert "SWARMUI_MODEL_SOURCE_URL" not in child_env(os.environ)
    monkeypatch.setenv("SWARMUI_MODEL_CACHE_ROOT", "/volume/cache")
    with pytest.raises(ConfigError):
        WorkerConfig.from_env()


def test_source_waits_for_authorization_verifies_and_fetches_each_digest_once(worker):
    key = "a" * 32
    calls = []
    data = b"abc" * 1500000
    item = model(data=data)

    async def serve(request):
        assert request.path == "/api/placements/cache/content/" + item["sha256"]
        assert request.headers["X-Preparation-Id"] == key and request.headers["Accept-Encoding"] == "identity"
        assert "Authorization" not in request.headers
        calls.append(request.path)
        if len(calls) < 3:
            return web.Response(status=404 if len(calls) == 1 else 409)
        return web.Response(body=data)

    async def body():
        app = web.Application()
        app.router.add_get("/{tail:.*}", serve)
        async with TestServer(app) as server:
            # The loopback test server only substitutes transport. Production config requires HTTPS.
            worker.source_url = str(server.make_url("")).rstrip("/")
            worker.cache = None
            request = manifest(item, item | {"name": "another.safetensors"}, key=key)
            assert await finish(worker, request) == {"state": "ready"}
            assert worker.submit(request) == {"state": "ready"}
            assert key not in repr(worker.jobs) and len(calls) == 3
            assert (worker.root / "Lora/style.safetensors").read_bytes() == data
            assert (worker.root / "Lora/another.safetensors").read_bytes() == data
            await worker.close()
    asyncio.run(body())


@pytest.mark.parametrize("status,data,error", [
    (302, b"", "source_refused"), (401, b"", "source_refused"), (200, b"abcd", "size_mismatch"),
    (200, b"bad", "hash_mismatch"), (200, None, "size_mismatch"),
])
def test_source_rejects_redirect_refusal_missing_length_and_bad_bytes(worker, status, data, error):
    called = []

    async def serve(request):
        called.append(request.path)
        if data is None:
            response = web.StreamResponse()
            response.enable_chunked_encoding()
            await response.prepare(request)
            await response.write(b"abc")
            return response
        return web.Response(status=status, body=data, headers={"Location": "/must-not-follow"})

    async def body():
        app = web.Application()
        app.router.add_get("/{tail:.*}", serve)
        async with TestServer(app) as server:
            worker.source_url = str(server.make_url("")).rstrip("/")
            assert await finish(worker, manifest()) == {"state": "failed", "error": error}
            assert not list(worker.root.iterdir()) and len(called) == 1
            await worker.close()
    asyncio.run(body())


def test_source_pending_respects_deadline_and_cancellation(worker):
    called = asyncio.Event()

    async def serve(request):
        called.set()
        return web.Response(status=409)

    async def body():
        app = web.Application()
        app.router.add_get("/{tail:.*}", serve)
        async with TestServer(app) as server:
            worker.source_url = str(server.make_url("")).rstrip("/")
            (worker.root / "Lora").mkdir()
            (worker.root / "Lora/style.safetensors").write_bytes(b"abc")
            vae = model("VAE", data=b"missing")
            checkpoint = model("Stable-Diffusion", data=b"another")
            request = manifest(model(), vae, checkpoint, model(name="alias.safetensors", data=b"missing"))
            worker.submit(request)
            await asyncio.wait_for(called.wait(), 3)
            assert worker.submit(request) == {"state": "pending", "missing": [vae["sha256"], checkpoint["sha256"]]}
            assert worker.cancel(request["id"])["error"] == "cancelled"
            worker.timeout = .1
            assert (await finish(worker, manifest(vae, key="b" * 32)))["error"] == "timeout"
            await worker.close()
            assert list(worker.root.rglob("*.safetensors")) == [worker.root / "Lora/style.safetensors"]
    asyncio.run(body())


def test_whole_set_waits_for_last_file_and_survives_volume_expiry(worker):
    async def body():
        files = [model("Stable-Diffusion"), model("Diffusion-Models", "flux.safetensors"), model("VAE"),
                 model("LoRA", "portrait/a.safetensors", b"xyz")]
        request = manifest(*files)
        (worker.cache / files[0]["sha256"]).write_bytes(b"abc")
        assert worker.submit(request) == worker.submit(request) == {"state": "pending"}
        assert worker.submit(manifest())["error"] == "id_conflict"
        await asyncio.sleep(.05)
        assert worker.busy and not list(worker.root.rglob("*.safetensors"))
        (worker.cache / files[-1]["sha256"]).write_bytes(b"xyz")
        assert await finish(worker, request) == {"state": "ready"}
        assert worker.submit(request) == {"state": "ready"} and worker.api.refreshes == 1
        for path in worker.cache.iterdir():
            path.unlink()
        saved = worker.root / "Lora/portrait/a.safetensors"
        assert saved.read_bytes() == b"xyz" and not saved.is_symlink()
        assert (worker.root / "diffusion_models/flux.safetensors").read_bytes() == b"abc"
        assert await finish(worker, manifest(*files, key="b" * 32)) == {"state": "ready"}
        await worker.close()
        assert worker.api.unloaded and not list(worker.root.rglob("*.safetensors")) and not any(worker.api.listed.values())
    asyncio.run(body())


def test_refresh_skipped_by_swarm_is_retried(worker, monkeypatch):
    real_sleep = asyncio.sleep

    async def skip(seconds):
        assert seconds >= 10
        await real_sleep(0)

    async def body():
        (worker.cache / model()["sha256"]).write_bytes(b"abc")
        worker.api.skip = 1
        assert await finish(worker, manifest()) == {"state": "ready"}
        assert worker.api.refreshes == 2
        await worker.close()
    monkeypatch.setattr(preparation.asyncio, "sleep", skip)
    asyncio.run(body())


@pytest.mark.parametrize("data,error", [(b"bad", "hash_mismatch"), (b"short", "size_mismatch")])
def test_mismatch_leaves_no_model_and_does_not_modify_cache(worker, data, error):
    async def body():
        path = worker.cache / model()["sha256"]
        path.write_bytes(data)
        assert await finish(worker, manifest()) == {"state": "failed", "error": error}
        assert not list(worker.root.iterdir()) and path.read_bytes() == data
        await worker.close()
    asyncio.run(body())


def test_stale_partial_object_gets_one_fresh_read(worker, monkeypatch):
    reads = []
    path = worker.cache / model()["sha256"]

    async def publish(seconds):
        reads.append(seconds)
        path.write_bytes(b"abc")

    async def body():
        path.write_bytes(b"a")
        assert await finish(worker, manifest()) == {"state": "ready"}
        assert reads == [2]
        assert (worker.root / "Lora/style.safetensors").read_bytes() == b"abc"
        await worker.close()
    monkeypatch.setattr(preparation.asyncio, "sleep", publish)
    asyncio.run(body())


def test_cancelling_another_request_never_unlinks_a_ready_model(worker):
    async def body():
        (worker.cache / model()["sha256"]).write_bytes(b"abc")
        ready = manifest()
        assert await finish(worker, ready) == {"state": "ready"}
        later = manifest(model(), model("VAE", data=b"missing"), key="b" * 32)
        assert worker.submit(later)["state"] == "pending"
        await asyncio.sleep(.05)
        assert worker.cancel(later["id"])["error"] == "cancelled"
        await worker.jobs[hashlib.sha256(later["id"].encode()).digest()].task
        assert worker.cancel(ready["id"]) == {"state": "ready"}
        assert (worker.root / "Lora/style.safetensors").read_bytes() == b"abc"
        await worker.close()
    asyncio.run(body())


def test_existing_link_is_verified_never_replaced_or_removed(worker):
    async def body():
        original = worker.original / "Lora/style.safetensors"
        original.parent.mkdir()
        original.write_bytes(b"abc")
        build_shadow_tree(str(worker.original), str(worker.root))
        linked = worker.root / "Lora/style.safetensors"
        assert await finish(worker, manifest()) == {"state": "ready"}
        assert (await finish(worker, manifest(model(data=b"xyz"), key="c" * 32)))["error"] == "hash_mismatch"
        await worker.close()
        assert not worker.api.unloaded and linked.is_symlink() and linked.read_bytes() == b"abc"
    asyncio.run(body())


def test_unique_checkpoint_alias_is_verified_once_until_contents_change(worker, monkeypatch):
    verified = []
    verify = preparation._verify

    def counted(*args):
        verified.append(args[0])
        return verify(*args)

    async def body():
        path = worker.original / "diffusion_models/checkpoint.safetensors"
        path.parent.mkdir()
        path.write_bytes(b"abc")
        build_shadow_tree(str(worker.original), str(worker.root))
        monkeypatch.setattr(preparation, "_verify", counted)
        item = model("Stable-Diffusion", path.name)
        assert await finish(worker, manifest(item)) == {"state": "ready"}
        assert await finish(worker, manifest(item, key="b" * 32)) == {"state": "ready"}
        assert verified == [path]
        assert not (worker.root / "Stable-Diffusion" / path.name).exists()
        # Replacing a file with one of the same size and modification time must invalidate verification.
        replacement = path.parent / "updated"
        replacement.write_bytes(b"xyz")
        os.utime(replacement, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
        replacement.replace(path)
        assert (await finish(worker, manifest(item, key="c" * 32)))["error"] == "hash_mismatch"
        assert verified == [path, path]
        (worker.root / "Stable-Diffusion").mkdir()
        (worker.root / "Stable-Diffusion" / path.name).write_bytes(b"abc")
        assert (await finish(worker, manifest(item, key="d" * 32)))["error"] == "model_conflict"
        await worker.close()
        assert not worker._verified
    asyncio.run(body())


def test_warm_prepared_file_needs_no_second_read(worker, monkeypatch):
    async def body():
        (worker.cache / model()["sha256"]).write_bytes(b"abc")
        assert await finish(worker, manifest()) == {"state": "ready"}
        monkeypatch.setattr(preparation, "_verify", lambda *args: pytest.fail("unexpected second read"))
        assert await finish(worker, manifest(key="b" * 32)) == {"state": "ready"}
        await worker.close()
    asyncio.run(body())


def test_no_symlink_targets_or_sources(worker):
    async def body():
        (worker.root / "Lora").symlink_to(worker.original, target_is_directory=True)
        assert (await finish(worker, manifest()))["error"] == "model_conflict"
        (worker.root / "Lora").unlink()
        source = worker.original / "unexpected"
        source.write_bytes(b"abc")
        (worker.cache / model()["sha256"]).symlink_to(source)
        assert (await finish(worker, manifest(key="b" * 32)))["state"] == "failed"
        await worker.close()
        assert source.read_bytes() == b"abc" and not list(worker.root.iterdir())
    asyncio.run(body())


def test_publication_cannot_replace_racing_file_and_rolls_back(worker, monkeypatch):
    link = os.link

    def race(temp, target):
        if target.name == "racing.safetensors":
            target.write_bytes(b"preinstalled")
        link(temp, target)

    async def body():
        (worker.cache / model()["sha256"]).write_bytes(b"abc")
        request = manifest(model(), model(name="racing.safetensors"))
        assert (await finish(worker, request))["state"] == "failed"
        await worker.close()
        assert (worker.root / "Lora/racing.safetensors").read_bytes() == b"preinstalled"
        assert not (worker.root / "Lora/style.safetensors").exists()
    monkeypatch.setattr(os, "link", race)
    asyncio.run(body())


def test_timeout_and_disk_reserve(worker, monkeypatch):
    async def body():
        worker.timeout = .05
        assert (await finish(worker, manifest()))["error"] == "timeout"
        monkeypatch.setattr(preparation, "DISK_RESERVE", 2**60)
        assert (await finish(worker, manifest(key="b" * 32)))["error"] == "insufficient_space"
        await worker.close()
        assert not list(worker.root.iterdir()) and not worker.busy
    asyncio.run(body())


def test_cancel_during_refresh_reconciles_listing_before_another_job(worker):
    async def body():
        real_call = worker.api.call
        scanned = asyncio.Event()

        async def block(route, data):
            result = await real_call(route, data)
            if not scanned.is_set():
                scanned.set()
                await asyncio.Event().wait()
            return result

        worker.api.call = block
        (worker.cache / model()["sha256"]).write_bytes(b"abc")
        request = manifest()
        worker.submit(request)
        await asyncio.wait_for(scanned.wait(), 3)
        assert worker.api.listed["LoRA"]
        worker.cancel(request["id"])
        await worker.jobs[hashlib.sha256(request["id"].encode()).digest()].task
        assert not worker.api.listed["LoRA"] and worker.listing_ready
        assert not list(worker.root.rglob("*.safetensors"))
        assert await finish(worker, manifest(key="b" * 32)) == {"state": "ready"}
        await worker.close()
        assert not worker.api.listed["LoRA"]
        assert not list(worker.root.rglob("*.safetensors"))
    asyncio.run(body())


def test_unconfirmed_rollback_blocks_stale_lists_and_new_preparations(worker):
    async def body():
        real_call = worker.api.call

        async def fail_listing(route, data):
            if route == "ListModels":
                return {"error": "unavailable"}
            return await real_call(route, data)

        worker.api.call = fail_listing
        (worker.cache / model()["sha256"]).write_bytes(b"abc")
        assert (await finish(worker, manifest()))["state"] == "failed"
        assert not worker.listing_ready and not list(worker.root.rglob("*.safetensors"))
        sup = Supervisor(WorkerConfig.from_env({}))
        sup.gateway.set_upstream_ready(True)
        async with TestClient(TestServer(sup.gateway.make_app())) as client:
            lease = await sup.begin_lease()
            sup.gateway.preparation = worker
            auth = {"Authorization": "Bearer " + lease.token}
            assert (await client.post("/API/ListModels", headers=auth, json={})).status == 503
            assert (await finish(worker, manifest(key="b" * 32)))["error"] == "refresh_failed"
            worker.api.call = real_call
            await worker.close()
    asyncio.run(body())


def test_gateway_is_lease_bound_and_cancels_missing_file(worker, tmp_path, caplog):
    caplog.set_level("DEBUG", logger="swarmui_worker.gateway")

    async def body():
        config = WorkerConfig.from_env({"SWARMUI_MODEL_CACHE_ROOT": str(worker.cache),
                                        "SWARMUI_SHADOW_ROOT": str(worker.root), "SWARMUI_DIR": str(tmp_path)})
        sup = Supervisor(config)
        sup.api = worker.api
        sup._original_models = str(worker.original)
        sup.gateway.set_upstream_ready(True)
        async with TestClient(TestServer(sup.gateway.make_app())) as client:
            lease = await sup.begin_lease()
            auth = {"Authorization": "Bearer " + lease.token}
            request = manifest()
            assert (await client.post(PREPARE_PATH, json=request)).status == 401
            assert (await client.post(PREPARE_PATH, headers=auth, json={})).status == 400
            assert (await client.post(PREPARE_PATH, headers=auth, data=b"x" * 70000)).status == 413
            for _ in range(2):
                response = await client.post(PREPARE_PATH, headers=auth, json=request)
                assert response.status == 200 and (await response.json())["state"] == "pending"
            assert (await client.post(CANCEL_PATH, json={"id": request["id"]})).status == 401
            assert (await client.post(CANCEL_PATH, headers=auth, json={})).status == 400
            cancelled = await client.post(CANCEL_PATH, headers=auth, json={"id": request["id"]})
            assert (await cancelled.json())["error"] == "cancelled"
            assert (await (await client.post(PREPARE_PATH, headers=auth, json=request)).json())["state"] == "failed"
            await sup.end_lease()
            second = await sup.begin_lease()
            assert (await client.post(PREPARE_PATH, headers=auth, json=request)).status == 401
            auth = {"Authorization": "Bearer " + second.token}
            (worker.cache / model()["sha256"]).write_bytes(b"abc")
            assert (await (await client.post(PREPARE_PATH, headers=auth, json=request)).json())["state"] == "pending"
            assert await finish(sup.gateway.preparation, request) == {"state": "ready"}
            assert (await (await client.post(PREPARE_PATH, headers=auth, json=request)).json()) == {"state": "ready"}
            await sup.end_lease()
            assert not list(worker.root.rglob("*.safetensors")) and not sup.retired
    asyncio.run(body())
    assert "a" * 32 not in caplog.text


def test_preparation_freezes_idle_but_not_lease_cap(worker, monkeypatch):
    async def body():
        sup = Supervisor(WorkerConfig.from_env({"SWARMUI_POLL_INTERVAL": "0.5"}))
        sup.gateway.preparation = worker
        sup.api = worker.api
        sup.process = type("Process", (), {"running": True})()
        request = manifest()
        worker.submit(request)
        reasons = iter([REASON_IDLE, REASON_MAX_LIFETIME])
        monkeypatch.setattr("swarmui_worker.idle.IdleMonitor.release_reason", lambda self: next(reasons))
        assert await sup.wait_for_release() == REASON_MAX_LIFETIME
        await sup.end_lease()
        assert not list(worker.root.iterdir())
    asyncio.run(body())


def test_gateway_requires_opt_in():
    async def body():
        sup = Supervisor(WorkerConfig.from_env({}))
        sup.gateway.set_upstream_ready(True)
        async with TestClient(TestServer(sup.gateway.make_app())) as client:
            lease = await sup.begin_lease()
            auth = {"Authorization": "Bearer " + lease.token}
            response = await client.post(PREPARE_PATH, headers=auth, json=manifest())
            assert response.status == 404 and (await response.json())["error"] == "disabled"
    asyncio.run(body())


@pytest.mark.parametrize("volume", [False, True])
def test_startup_links_volume_or_baked_models_and_isolates_lease(worker, tmp_path, volume, monkeypatch):
    original = worker.original if volume else tmp_path / "image/Models"
    original.mkdir(parents=True, exist_ok=True)
    (original / "VAE").mkdir()
    (original / "VAE/base.safetensors").write_bytes(b"baked")
    sup = Supervisor(WorkerConfig.from_env({"SWARMUI_MODEL_CACHE_ROOT": str(worker.cache),
                                            "SWARMUI_SHADOW_ROOT": str(worker.root), "SWARMUI_DIR": str(tmp_path / "image"),
                                            "SWARMUI_MODEL_ROOT": str(original) if volume else ""}))
    sup.api = worker.api

    async def noop(*args):
        pass

    monkeypatch.setattr(sup.gateway, "start", noop)
    monkeypatch.setattr(sup.process, "start", noop)
    monkeypatch.setattr(sup.process, "wait_until_up", noop)
    monkeypatch.setattr(sup, "_wait_for_backends", noop)

    async def body():
        await sup.start()
        await sup.begin_lease()
        (worker.cache / model()["sha256"]).write_bytes(b"abc")
        assert (worker.root / "VAE/base.safetensors").is_symlink()
        assert await finish(sup.gateway.preparation, manifest()) == {"state": "ready"}
        await sup.end_lease()
        assert not sup.retired and not (worker.root / "Lora/style.safetensors").exists()
        assert not (original / "Lora/style.safetensors").exists()
        assert (original / "VAE/base.safetensors").read_bytes() == b"baked"
    asyncio.run(body())


def test_cleanup_never_unlinks_replacement_and_retires_worker(worker):
    async def body():
        sup = Supervisor(WorkerConfig.from_env({}))
        sup.api = worker.api
        await sup.begin_lease()
        sup.gateway.preparation = worker
        (worker.cache / model()["sha256"]).write_bytes(b"abc")
        assert await finish(worker, manifest()) == {"state": "ready"}
        target = worker.root / "Lora/style.safetensors"
        other = worker.root / "other"
        other.write_bytes(b"other")
        other.replace(target)
        await sup.end_lease()
        assert sup.retired and target.read_bytes() == b"other"
        with pytest.raises(RuntimeError, match="retired"):
            await sup.begin_lease()
    asyncio.run(body())
