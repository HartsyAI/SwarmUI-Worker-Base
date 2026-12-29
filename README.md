# SwarmUI Worker Base

CUDA 13 workers include matching cuBLAS, CUDA runtime, JIT linker and NVRTC libraries alongside cuDNN. The build checks their shared libraries without a GPU. With a mounted shadow model tree, generated image metadata omits model hashes and Swarm writes metadata edits to JSON to avoid copying checkpoints on each cold start. Direct model roots keep Swarm's defaults.

The HartsyInference image includes verified cuDNN 9.21 builds for CUDA 12 and 13 on Linux x86-64. The supervisor selects the build matching the host driver before starting SwarmUI. Other driver majors retain engine discovery. The image includes xz for fallback NVIDIA archive extraction. The gateway sends WebSocket control pings during quiet model loads. Lease deadlines still apply.

A provider-neutral Docker image that runs [SwarmUI](https://github.com/mcmonkeyprojects/SwarmUI) as a secure, self-releasing cloud GPU worker. It is the foundation for Hartsy's provider workers:

| Image | Provider | Repo |
|---|---|---|
| `kalebbroo/swarmui-worker-base` | none (this repo) | [SwarmUI-Worker-Base](https://github.com/HartsyAI/SwarmUI-Worker-Base) |
| `kalebbroo/swarmui-worker-runpod` | RunPod Serverless and Pods | [RunPod-Worker-SwarmUI](https://github.com/HartsyAI/RunPod-Worker-SwarmUI) |
| `kalebbroo/swarmui-worker-vast` | Vast.ai Serverless and Instances | [Vast-Worker-SwarmUI](https://github.com/HartsyAI/Vast-Worker-SwarmUI) |

The workers are designed for the [Cloud Backends](https://github.com/HartsyAI/SwarmUI-CloudBackends) SwarmUI extension, which starts them on demand, sends generations to them, and lets them shut down when idle.

## What the image does

- **Runs SwarmUI on loopback only.** SwarmUI trusts every local caller as its admin, so it never listens on a public interface.
- **Puts an authenticated gateway in front of it.** Port `7801` is the only public port. Every HTTP and WebSocket request must carry `Authorization: Bearer <token>` (or the cookie from the optional one-time browser login). Requests without it get `401`. Between serverless leases no token is valid at all, and rotating the token cuts off every open connection.
- **Releases a lease when idle.** Behind a provider adapter, the supervisor watches SwarmUI's own activity counters (`/API/GetGlobalStatus`) and releases the lease once no generation has run for the idle window, so provider billing stops. Standalone mode has no lease: a pod or instance runs until whoever started it stops it.
- **Starts clean for every lease.** A serverless lease gets a new token (a worker configured with a fixed `worker_token` keeps it, and ending a lease only drops its connections). Ending a lease closes every open connection, interrupts anything still generating, and wipes outputs, so the next holder of a warm worker cannot reach the previous one's session or images.
- **Fails safe.** If SwarmUI stops answering for five minutes (or the idle window, if longer), the lease ends. If SwarmUI exits, the worker process exits too, so the provider replaces it. If a lease ends and the worker cannot confirm that SwarmUI stopped generating, the worker retires itself: it refuses further leases and exits, so the next lease never shares a GPU with the last one's work.
- **Keeps shared model storage safe.** When models live on a volume shared by several workers, each worker reads them through a private tree of symlinks, so SwarmUI's per-folder metadata databases are never written to shared storage.
- **Says what it can do.** A worker is ready when its backends are running, not just when SwarmUI answers. It keeps the state of its backends (running, still loading, or errored with SwarmUI's last error lines) and of its models (no model root, an empty one, how many model files, or a root it could not use), for a provider adapter to pass on. A backend that cannot use the GPU is errored, never quietly running on the CPU: HartsyInference is set to CUDA outright.
- **Starts fast, with no network.** SwarmUI, the backend, and every Python dependency the backend installs on first run are baked in. Auto-update and SwarmUI's update check are off. CI starts every image with networking disabled and requires its backends to come up.
- **Is built from pinned inputs.** Both base images by digest, SwarmUI and ComfyUI by commit, both Python environments by lock file, and the HartsyInference engine by exact version. Each image carries a [build manifest](#build-manifest) saying what it was built from.

With the private model tree (the default), files SwarmUI downloads at run time are written to that tree (`SWARMUI_SHADOW_ROOT`, `/tmp/swarmui-models`) and not to the volume. That covers downloads started through SwarmUI's own API and the companion files (a text encoder, a VAE) it fetches the first time a model is used. They are gone when the worker stops, so put everything a model needs on the volume. The tree is built once, when the worker starts: models added to the volume afterwards are not seen until the next worker starts.

## Tags

Images are published to Docker Hub as `kalebbroo/swarmui-worker-base:<version>-<backend>`:

- `<backend>` is `comfyui` (the full ComfyUI backend) or `hartsyinference` (Hartsy's pure C# backend: a smaller image with a faster cold start).
- Host drivers: `comfyui` needs NVIDIA driver 570 or newer (CUDA 12.8). `hartsyinference` needs driver 580 or newer (CUDA 13): its GPU kernels ship as PTX ISA 9.0, which the host driver compiles.
- `<version>` is a release such as `1.0.0`, or `1.0` for the newest `1.0.x`.
- `edge-<backend>` tracks `main`, `pr-<number>-<backend>` is a pull request's build, and `rc-<version>-<backend>` is a release candidate. None of these is for production: they move.

Always pin a release version in production. A release is never rebuilt or replaced: it is the release candidate that was tested, given its release tags (see [Releasing](#releasing)).

## Running it

Standalone mode is for a rented machine (a pod or an instance) that stays up until you stop it. It requires a fixed token:

```bash
TOKEN="$(openssl rand -hex 32)"
echo "$TOKEN"
docker run --gpus all -p 7801:7801 \
  -e SWARMUI_WORKER_CONFIG="{\"worker_token\": \"$TOKEN\"}" \
  -e SWARMUI_MODEL_ROOT=/workspace/models \
  -v /path/to/models:/workspace/models \
  kalebbroo/swarmui-worker-base:1.0.0-comfyui
```

Connect a SwarmUI to it with a **Swarm API** backend, whose address is `http://<host>:7801` and whose `AuthorizationHeader` is `Bearer <token>`.

### Connecting to a worker

- **A browser gets `401`.** The gateway answers every request that has no `Authorization: Bearer <token>` header with `401`, and a browser cannot send that header from a plain address. This is intended. For debugging, set `SWARMUI_WORKER_ALLOW_URL_LOGIN=1`: opening `https://<host>/Text2Image?worker_token=<token>` then sets a cookie and redirects. Leave it off in production, since tokens in URLs end up in logs and history.
- **Use the WebSocket routes for generation.** A provider's HTTP proxy may cut a plain request off while a model loads: RunPod's answers `524` after about 100 seconds. SwarmUI's WebSocket routes (for example `GenerateText2ImageWS`) keep the connection alive, and are what Cloud Backends uses.
- **While SwarmUI starts**, a request with a valid token gets `503` (`worker_starting`, retry after 5 seconds), and `502` (`worker_upstream_down`) if SwarmUI cannot be reached.
- **On RunPod Serverless**, list `7801/http` under the template's exposed HTTP ports. Without it the worker's proxy address answers `404`.
- **Readable models.** The image runs as the unprivileged user `swarm` (uid 10001), so the mounted models must be readable by it.

Serverless providers do not use standalone mode. Their images drive leases through the supervisor API (see [Building a provider image](#building-a-provider-image)).

## Configuration

### Worker config

`SWARMUI_WORKER_CONFIG` is one JSON object, which a client such as [Cloud Backends](https://github.com/HartsyAI/SwarmUI-CloudBackends) sets when it creates the container. It can be plain JSON, or JSON encoded as base64url (safe where a provider turns the value into docker arguments). An unknown field, a duplicate field or a wrong type stops the worker at startup, and so does `SWARMUI_WORKER_TOKEN` or `SWARMUI_PUBLIC_PORT`, which this replaced.

| Field | Default | Meaning |
|---|---|---|
| `worker_token` | *(none)* | String, at least 32 characters, printable ASCII without spaces. A fixed token. Required in standalone mode. Serverless adapters leave it out, so each lease gets its own token. |
| `public_port` | `7801` | Integer. The gateway port, and the only port to expose. |
| `volume_path` | *(none)* | Absolute path where the provider mounted the volume with the models. The worker looks for the Models folder there (see [Where the models come from](#where-the-models-come-from)). |

The worker keeps this value out of its logs, and out of the environment of SwarmUI and everything SwarmUI starts. SwarmUI runs as the same user as the worker, so code installed into it, such as a custom node, could still look the value up in `/proc`: install only what you trust.

### Tunables

| Variable | Default | Meaning |
|---|---|---|
| `SWARMUI_MODEL_ROOT` | found on the volume | The Models folder to use, exactly as given. Set it only to override the search described below. |
| `SWARMUI_VOLUME_MOUNTS` | *(none)* | Where the provider usually mounts a volume: absolute paths separated by `:`. Searched for a Models folder when the worker config has no `volume_path`. Provider images set it. |
| `SWARMUI_SHADOW_MODELS` | `true` | Read models through a private symlink tree (see above). |
| `SWARMUI_SHADOW_ROOT` | `/tmp/swarmui-models` | Where that tree is built. It is wiped on start, so it must not overlap the model root. |
| `SWARMUI_MODEL_CACHE_ROOT` | *(disabled)* | Absolute path to a directory of [staged model files](#preparing-models-during-a-lease). Requires a serverless lease and the private model tree. |
| `SWARMUI_MODEL_SOURCE_URL` | *(disabled)* | Alternative HTTPS origin for [remote staging](#preparing-models-during-a-lease). Configure only one source. |
| `SWARMUI_PREPARE_TIMEOUT` | `600` | Seconds to wait for a complete preparation request, including the queue, storage, copy and refresh. Range 15–3600. |
| `SWARMUI_IDLE_SECONDS` | `120` | Release a lease after this long with no generation activity. Leases only: it does nothing in standalone mode. |
| `SWARMUI_STARTUP_GRACE_SECONDS` | `600` | How long a new lease may wait for its first generation. Leases only. |
| `SWARMUI_MAX_LEASE_SECONDS` | `3600` | Longest lease (0 means no limit). Never interrupts a running generation; set the provider's execution timeout above it. Leases only. |
| `SWARMUI_PUBLIC_HOST` | `0.0.0.0` | Interface the gateway binds to. |
| `SWARMUI_INTERNAL_PORT` | `7810` | SwarmUI's loopback port. |
| `SWARMUI_TLS_CERT` / `SWARMUI_TLS_KEY` | *(none)* | PEM certificate and key, to serve the gateway over HTTPS (e.g. Vast.ai's `/etc/instance.crt`). Set both or neither. |
| `SWARMUI_WORKER_ALLOW_URL_LOGIN` | `false` | Allow a browser to log in once with `?worker_token=...`, which sets an HttpOnly cookie. Off by default, because tokens in URLs can end up in logs and browser history. |
| `SWARMUI_BOOT_TIMEOUT` | `900` | Longest SwarmUI may take to answer, and longest the worker then waits for its backends. Backends still loading after that are reported as loading, and the worker carries on. |
| `SWARMUI_POLL_INTERVAL` | `5` | Seconds between activity checks. |
| `SWARMUI_DIR` | `/opt/swarmui` | The SwarmUI install. Outputs under its `Output` folder are wiped between leases. |
| `SWARMUI_LOG_JSON` / `SWARMUI_LOG_LEVEL` | `true` / `INFO` | JSON log lines for collectors, and the log level. Tokens are always redacted. |
| `SWARMUI_SWARM_LOG_LEVEL` | SwarmUI's default | SwarmUI's own log level (`debug`, `info`, `warning`, ...). `debug` shows what its backends do while they start, including ComfyUI's output. |

### Preparing models during a lease

To let a serverless client prepare missing files on a running worker, configure one source. Use the private model tree and only stage models the lease holder may use. A worker can start empty if the provider allows it.

- **Mounted volume.** Set `SWARMUI_MODEL_CACHE_ROOT` to the staging directory, for example `/runpod-volume/ModelCache/v1`. Keep it separate from both `Models` and the private tree. Publish each complete file under its lowercase SHA-256 digest, with no extension. The worker reads this directory and never modifies it. A stale or incomplete object gets one fresh read after two seconds.
- **HTTPS.** Set `SWARMUI_MODEL_SOURCE_URL` to a trusted origin such as `https://storage.example.org`. The worker sends `GET /api/placements/cache/content/{sha256}` with the request ID in `X-Preparation-Id`. The source must authorize that ID for the requested digest and return the raw file with status 200 and an exact `Content-Length`. The worker retries 404 and 409 within the preparation deadline and refuses redirects. Use an unpredictable ID for each request and keep it out of logs.

Use the lease's `Authorization: Bearer` header for these calls. Send `POST /worker/prepare-models` with a fresh 32-character lowercase hex ID and the files needed by a generation. For example, a request for a LoRA has this shape (replace the example digest and size with the actual values).

```json
{
  "id": "ab12ab12ab12ab12ab12ab12ab12ab12",
  "files": [{
    "type": "LoRA",
    "name": "portraits/ink.safetensors",
    "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "size": 12345678
  }]
}
```

Repeat the same POST to poll. While `state` is `pending`, the worker waits for the files, copies them to private disk, verifies sizes and full-file hashes, and refreshes SwarmUI. When `state` is `ready`, SwarmUI has listed each file. Refresh any mirrored listings on the client and dispatch to this worker. A `failed` response includes an `error` code. Use a new ID to retry. To cancel pending work, send `POST /worker/cancel-model-preparation` with only the `id` field in the JSON body. Ready files remain available for other generations in the lease.

- Types are `Stable-Diffusion`, `Diffusion-Models`, `LoRA` and `VAE`. Use a relative `.safetensors` name, with forward slashes between folders. SwarmUI lists files in `diffusion_models` under `Stable-Diffusion`.
- A pending reply can include `missing`, a list of requested digests the worker needs to fetch based on its actual files. A client can use this to grant access to just those files even if its last model listing is stale.
- The worker verifies an existing file in place. If more than one checkpoint folder holds the requested name, preparation fails. For the rest of the lease the worker reuses a verification only while the file's identity, size and timestamps match.
- Each request can name up to 32 files totaling 64 GiB. The worker allows eight pending requests and 256 IDs per lease. It caps staged copies at 64 GiB per lease and reserves 1 GiB of free disk. Allow enough container disk for your models. Existing files must match and are never replaced.
- Pending work and a 15-second handoff after success protect against idle release. The maximum lease duration still applies. Polling alone never extends the lease.
- At lease end, the worker cancels pending requests, removes its own copies, asks the backends to release cached weights, then checks that the files disappeared from SwarmUI. A worker that cannot confirm cleanup retires.

### Where the models come from

The worker picks its model root when it starts, by one rule for every provider:

1. `SWARMUI_MODEL_ROOT`, if set, is used exactly as given.
2. Otherwise a `volume_path` in the worker config is the only place searched: the path itself if it is a Models folder (it is named `Models`, or holds one of SwarmUI's model folders such as `Stable-Diffusion`), then `SwarmUI/Models`, then `Models` under it.
3. With no `volume_path`, each path in `SWARMUI_VOLUME_MOUNTS` is searched for `SwarmUI/Models` and `Models`.
4. Among the folders found, the first in the search order that holds model files wins over any that hold none. The log says which was chosen and why.
5. If nothing is found, the image's own `Models` folder is used.

A configured `volume_path` with no Models folder (a new, empty volume, or a path that does not exist) is never swapped for some other path. The worker uses the image's own models, logs the problem, and reports it (`models.status` is `failed`, below).

SwarmUI reads one model root. While a volume is in use, models baked into the image are not visible, and the worker logs and reports how many it hid.

`python -m swarmui_worker.startup model_root` prints the folder the search would pick, and explains on stderr.

## Building

```bash
docker build --build-arg BACKEND=comfyui -t swarmui-worker-base:local-comfyui .
docker build --build-arg BACKEND=hartsyinference -t swarmui-worker-base:local-hartsyinference .
```

With the defaults, a `hartsyinference` build takes the newest extension commit and engine, and a repeat build can reuse Docker's cached SwarmUI stage with an older one. To choose, pass both `--build-arg HARTSYINFERENCE_REF=<commit>` and `--build-arg HARTSYINFERENCE_ENGINE=<version>`: the build is then pinned to exactly those, and fails if it got another engine. CI always passes both.

| Build argument | Default | Meaning |
|---|---|---|
| `BACKEND` | `comfyui` | `comfyui` or `hartsyinference`. |
| `CUDA_IMAGE`, `DOTNET_SDK_IMAGE` | pinned by digest | The runtime and build base images. Change tag and digest together. |
| `SWARMUI_REF` | pinned commit | SwarmUI commit to build. |
| `COMFYUI_REF` | pinned commit | ComfyUI commit (`comfyui` only). SwarmUI pins no ComfyUI commit itself, so this is the last ComfyUI release from before `SWARMUI_REF`. Move the two together. |
| `HARTSYINFERENCE_REF` | `main` | HartsyInference extension commit or branch (`hartsyinference` only). |
| `HARTSYINFERENCE_ENGINE` | `latest` | HartsyInference engine version to pin the build to, or `latest` to take the newest. |
| `TORCH_INDEX_URL` | CUDA 12.8 wheels | PyTorch wheel index (`comfyui` only). |
| `TORCH_VERSION`, `TORCHVISION_VERSION` | pinned | The torch pair from that index (`comfyui` only). They must match each other. |
| `PIP_VERSION` | pinned | pip in both Python environments. |

**Why CUDA 12.8 wheels.** SwarmUI's own installer uses the newest CUDA wheels (13.0 today), which need host driver 580 or newer. Many rented GPUs still run a 570-series driver, and the 12.8 wheels run on those and on everything newer. The cost is that the newest torch is not always published for 12.8. Move to newer wheels only when a model needs a torch that 12.8 does not have, and raise the driver numbers in the guides when you do.

### What the build checks

The build boots SwarmUI once, on CPU, so SwarmUI installs its backend's dependencies itself, held to the lock file. The build fails if:

- any backend does not reach `running`;
- SwarmUI tries to rebuild an extension (the runtime image has no .NET SDK), or an extension fails to load, or one that was expected did not load from its prebuilt DLL;
- a configured backend's type is not registered, or a ComfyUI custom node fails to import.

SwarmUI itself only logs these and carries on, which is why the build has to look.

### Lock files

`docker/locks/worker.txt` and `docker/locks/comfyui.txt` list every Python package in the two environments at an exact version. The image is built to them, and CI fails when `pip freeze --all` in the built image says anything else.

To change a package, or after moving `SWARMUI_REF`, `COMFYUI_REF` or the torch pair: push the change, let CI fail on the lock check, download the `locks-<backend>` artifact of that run, and replace the lines of the lock file with the artifact's `locks-out/<name>.txt`. Read the difference before committing it: it is the full list of what changed in the image.

### Build manifest

Every image holds `/opt/worker/build-manifest.json`, written at the end of the build from what is really in the image:

```bash
docker run --rm --entrypoint cat kalebbroo/swarmui-worker-base:1.0.0-comfyui /opt/worker/build-manifest.json
```

It records the base image digests, the SwarmUI and ComfyUI commits, Python and torch, each extension's commit and engine version, both Python environments in full, and the OS packages. OS packages are the one input that is not pinned (they come from Ubuntu's and Microsoft's repositories at build time), so the manifest is where their versions are found. An image built on top of this one adds its own layer to the manifest with `write_manifest.py` (see below).

## Building a provider image

A provider image starts `FROM kalebbroo/swarmui-worker-base:<version>-<backend>`, adds its provider SDK to `/opt/worker/venv`, and drives leases through `BackgroundSupervisor`:

```python
from swarmui_worker.config import WorkerConfig
from swarmui_worker.supervisor import BackgroundSupervisor

supervisor = BackgroundSupervisor(WorkerConfig.from_env())
supervisor.start()                              # blocking: gateway listening, SwarmUI up, backends settled

async def serve_one_lease():
    backends = await supervisor.check_backends()  # "running", "loading", "errored", "none" or "unknown"
    # ... if backends.status == "errored", refuse the lease with backends.error instead ...
    lease = await supervisor.begin_lease()      # fresh token for this lease
    # ... hand lease.token, the public URL and supervisor.state_report() to the client via the provider's channel ...
    reason = await supervisor.wait_for_release()  # returns once idle / never used / capped
    await supervisor.end_lease()                # revoke token, drop connections, wipe outputs
```

`state_report()` is the same object for every provider, so a client reads one shape:

```json
{
  "models": {"status": "ready", "root": "/runpod-volume/SwarmUI/Models", "files": 42, "hidden_baked_files": 0, "detail": ""},
  "backends": {"status": "running", "backends": [{"id": "0", "type": "comfyui_selfstart", "status": "running"}], "error": ""}
}
```

`models.status` is `ready`, `empty` (the model root holds no model files), `no_model_root` (no Models folder was found on a volume or mount, and the image holds no models), or `failed` (the configured volume or model root could not be used; `detail` says why, the image's own models are in use, and `files` counts those). `start()` does not raise for a failed backend or model root. A worker that never starts is replaced in a loop and never answers a lease, so the reason would reach nobody.

The worker finds the models itself (see [Where the models come from](#where-the-models-come-from)). A provider image only says where its provider mounts volumes:

```dockerfile
ENV SWARMUI_VOLUME_MOUNTS=/runpod-volume:/workspace
```

End the provider image's build by adding its layer to the build manifest, and set its own labels:

```dockerfile
LABEL ai.hartsy.swarmui.provider="myprovider" ai.hartsy.swarmui.user="swarm"
RUN /opt/worker/venv/bin/python /build/write_manifest.py --provider myprovider --version "$VERSION" --revision "$REVISION"
```

`ai.hartsy.swarmui.user` is the user the image ends as, which a custom image built on top has to restore.

The supervisor runs on its own thread and event loop, so it keeps serving between the provider SDK's jobs, whatever event loop that SDK uses. Keep `/usr/bin/tini --` at the front of the provider image's `ENTRYPOINT`, so signals reach the worker and orphaned backend processes are reaped.

Baking models into an image (for providers with no volume, such as Vast.ai Serverless) belongs in the provider image; see the [Vast worker](https://github.com/HartsyAI/Vast-Worker-SwarmUI#images).

## Custom images

A custom image adds your own extensions, ComfyUI node packs, models and settings files to a published RunPod or Vast worker image. You describe it in a short recipe (`kit/recipes/*.toml`) and run the "Custom image" workflow in your fork, or build it locally. A generic worker silently ignores settings from an extension it does not have; this is how to give it the extension. See [kit/README.md](kit/README.md).

## Development

```bash
pip install -r docker/locks/worker.txt "pytest>=8"
python -m pytest
bash tests/smoke/smoke.sh <image> <backend>   # CPU smoke test against a built image
```

The smoke test starts the image twice: once as shipped with a model folder mounted, and once with no network and its backends on CPU. It has no GPU, so it never generates an image; that is tested on rented GPUs before a release.

## Releasing

A release is a tested image given its release tags. Nothing is built for it.

1. From `main`, run the **CI** workflow by hand with the release version, for example `1.0.0`. It builds, tests and pushes `rc-1.0.0-<backend>`. Pushing needs the Docker Hub secrets and the repository variable `PUBLISH_IMAGES` set to `true`; without them CI builds and tests but pushes nothing, and pull requests from forks never push. It will not replace a candidate it already pushed for the same commit, since that one may be under test; a candidate from an older commit is replaced.
2. Test those images on real GPUs.
3. Tag the commit they were built from `v1.0.0` and push the tag. The **Release** workflow copies each candidate, by digest, to `1.0.0-<backend>` and `1.0-<backend>`.

The Release workflow first runs a **check** job for both backends and copies nothing until every check has passed. It stops if there is no candidate, if the registry cannot be read, if the candidate was built from a different commit than the tag, if the candidate's version label is not the tag's version, or if the release tag already points at a different image. A release tag that already points at this very candidate is fine, so a promotion that failed halfway can be re-run. The tag must be `v` and three numbers. The series tag (`1.0-<backend>`) only moves forward: releasing 1.0.1 after 1.0.5 leaves it alone. The CI workflow cannot publish a release tag at all.

## License

MIT, see [LICENSE](LICENSE).
