# syntax=docker/dockerfile:1.7
#
# Provider-neutral SwarmUI worker image by Hartsy.
#
# Build one image per backend:
#   docker build --build-arg BACKEND=comfyui         -t kalebbroo/swarmui-worker-base:dev-comfyui .
#   docker build --build-arg BACKEND=hartsyinference -t kalebbroo/swarmui-worker-base:dev-hartsyinference .
#
# Provider images (RunPod, Vast.ai) build FROM this one and add only their provider adapter.
#
# Everything this image is built from is pinned, so one commit of this repo always builds the same thing:
# both base images by digest, SwarmUI and ComfyUI by commit, and both Python environments by lock file
# (docker/locks). The exception is the OS packages, which come from Ubuntu's and Microsoft's repositories
# at build time; their versions are recorded in the image's build manifest instead. Releases are never
# rebuilt for that reason: a tested image is promoted as it is.

# Both by digest: a tag can be moved to a different image. To take a newer one, change tag and digest together.
ARG CUDA_IMAGE=nvidia/cuda:12.8.1-runtime-ubuntu24.04@sha256:ebef3c171eeef0298e4eb2e4be843105edf3b8b0ac45e0b43acee358e8046867
ARG DOTNET_SDK_IMAGE=mcr.microsoft.com/dotnet/sdk:8.0-noble@sha256:3d5cad4bb76fd0130aefd6c629f7267c4aad40cccc86f7fbd1c81e277b58493b
ARG SWARMUI_REF=6e785c71bd111f527bd26b1e802f1f4e0aaff4fa

# ── Stage 1: build SwarmUI (and the HartsyInference extension) with the .NET SDK ──────────────────
FROM ${DOTNET_SDK_IMAGE} AS swarm-build

ARG BACKEND=comfyui
ARG SWARMUI_REPO=https://github.com/mcmonkeyprojects/SwarmUI
ARG SWARMUI_REF
ARG HARTSYINFERENCE_REPO=https://github.com/HartsyAI/SwarmUI-HartsyInference-Backend
# The HartsyInference extension tracks its main branch, and references its engine at a floating version. CI passes the
# commit and the engine version it resolved, and the build is pinned to exactly those. A local build with these defaults
# takes the newest of both, and can reuse a cached build; pass both build args, or --no-cache-filter swarm-build.
ARG HARTSYINFERENCE_REF=main
ARG HARTSYINFERENCE_ENGINE=latest

ENV DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1
COPY docker/build_swarmui.sh docker/build_extension.sh docker/engine_pin.targets /build/
RUN BACKEND="$BACKEND" SWARMUI_REPO="$SWARMUI_REPO" SWARMUI_REF="$SWARMUI_REF" \
    HARTSYINFERENCE_REPO="$HARTSYINFERENCE_REPO" HARTSYINFERENCE_REF="$HARTSYINFERENCE_REF" \
    HARTSYINFERENCE_ENGINE="$HARTSYINFERENCE_ENGINE" \
    bash /build/build_swarmui.sh

# ── Stage 2: runtime ─────────────────────────────────────────────────────────────────────────────
FROM ${CUDA_IMAGE} AS runtime

ARG BACKEND=comfyui
ARG COMFYUI_REPO=https://github.com/comfyanonymous/ComfyUI
# ComfyUI v0.46.0. SwarmUI pins no ComfyUI commit of its own (its installer takes ComfyUI's newest), so this is the
# last ComfyUI release from before SWARMUI_REF: what SwarmUI at that commit was written and used against.
ARG COMFYUI_REF=a277b5bf213e8a44fa34817b7770b54f86ef4cea
# SwarmUI's installer uses the newest CUDA wheels; cu128 runs on the far wider range of host drivers
# that cloud GPUs actually have (driver 570+). The torch pair must come from this index and match each other.
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cu128
ARG TORCH_VERSION=2.11.0+cu128
ARG TORCHVISION_VERSION=0.26.0+cu128
# pip for both Python environments. Must equal the pip line in each file under docker/locks.
ARG PIP_VERSION=26.3
ARG VERSION=dev
ARG REVISION=unknown
ARG SWARMUI_REF
ARG CUDA_IMAGE
ARG DOTNET_SDK_IMAGE

LABEL org.opencontainers.image.title="swarmui-worker-base" \
      org.opencontainers.image.description="Provider-neutral SwarmUI worker by Hartsy (backend: ${BACKEND})" \
      org.opencontainers.image.vendor="Hartsy" \
      org.opencontainers.image.url="https://hartsy.ai" \
      org.opencontainers.image.source="https://github.com/HartsyAI/SwarmUI-Worker-Base" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      ai.hartsy.swarmui.ref="${SWARMUI_REF}" \
      ai.hartsy.swarmui.backend="${BACKEND}" \
      ai.hartsy.swarmui.provider="base" \
      ai.hartsy.swarmui.user="swarm"

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    SWARMUI_DIR=/opt/swarmui \
    PYTHONPATH=/opt/worker/lib \
    PATH=/opt/worker/venv/bin:$PATH \
    HOME=/opt/swarmui/home

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      aspnetcore-runtime-8.0 ca-certificates curl git ffmpeg libgl1 libglib2.0-0 \
      python3 python3-venv python3-pip tini xz-utils \
 && rm -rf /var/lib/apt/lists/* \
 && git config --system --add safe.directory '*' \
 && useradd --no-create-home --home-dir /opt/swarmui/home --uid 10001 --shell /usr/sbin/nologin swarm

COPY docker/install_cudnn.sh /build/install_cudnn.sh
RUN if [ "$BACKEND" = "hartsyinference" ]; then bash /build/install_cudnn.sh; fi

COPY --from=swarm-build --chown=swarm:swarm /opt/swarmui /opt/swarmui

# The build's own scripts stay in the image: an image built on top of this one (a provider image, or a custom image
# with more extensions) reuses them, so they always match the SwarmUI they were written for.
COPY --chown=swarm:swarm docker/install_comfyui.sh docker/build_extension.sh docker/engine_pin.targets \
     docker/backends.py docker/prewarm.py docker/write_manifest.py /build/
COPY --chown=swarm:swarm docker/locks /build/locks

# The worker supervisor: its own venv, never shared with ComfyUI's, installed exactly as its lock file says.
COPY --chown=swarm:swarm src/swarmui_worker /opt/worker/lib/swarmui_worker
RUN python3 -m venv /opt/worker/venv \
 && /opt/worker/venv/bin/pip install --no-cache-dir "pip==${PIP_VERSION}" \
 && /opt/worker/venv/bin/pip install --no-cache-dir --no-deps -r /build/locks/worker.txt \
 && chown -R swarm:swarm /opt/worker

USER swarm
RUN mkdir -p /opt/swarmui/home /opt/swarmui/Models

RUN if [ "$BACKEND" = "comfyui" ]; then \
      COMFYUI_REPO="$COMFYUI_REPO" COMFYUI_REF="$COMFYUI_REF" TORCH_INDEX_URL="$TORCH_INDEX_URL" \
      PIP_VERSION="$PIP_VERSION" TORCH_VERSION="$TORCH_VERSION" TORCHVISION_VERSION="$TORCHVISION_VERSION" \
      PIP_CONSTRAINT=/build/locks/comfyui.txt \
      bash /build/install_comfyui.sh; \
    fi

# First boot happens here, on CPU, so SwarmUI installs what it wants (held to the same lock file) and proves the
# image works: every backend running, and for HartsyInference its extension loaded from the DLL built above.
# The build manifest is written last, from what is really in the image.
RUN export PIP_CONSTRAINT=/build/locks/comfyui.txt \
 && python3 /build/backends.py "$BACKEND" --prewarm \
 && if [ "$BACKEND" = "hartsyinference" ]; then expect="--expect-extension SwarmUI-HartsyInference"; else expect=""; fi \
 && /opt/worker/venv/bin/python /build/prewarm.py $expect \
 && python3 /build/backends.py "$BACKEND" \
 && /opt/worker/venv/bin/python /build/write_manifest.py --provider base --version "$VERSION" --revision "$REVISION" \
      --set "backend=$BACKEND" --set "cuda_image=$CUDA_IMAGE" --set "dotnet_sdk_image=$DOTNET_SDK_IMAGE" \
      --set "torch_index=$TORCH_INDEX_URL"

WORKDIR /opt/swarmui
# The gateway is the only public port. SwarmUI itself listens on 127.0.0.1:7810.
EXPOSE 7801

HEALTHCHECK --interval=30s --timeout=10s --start-period=15m --retries=3 \
  CMD curl -fsS -o /dev/null -X POST -H 'Content-Type: application/json' -d '{}' \
      "http://127.0.0.1:${SWARMUI_INTERNAL_PORT:-7810}/API/GetNewSession" || exit 1

# Standalone mode (rented pods/instances; needs SWARMUI_WORKER_CONFIG). Provider images override this.
# tini is PID 1: it forwards signals and reaps orphaned backend processes.
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/worker/venv/bin/python", "-m", "swarmui_worker"]
