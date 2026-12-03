# Custom worker images

A generic Hartsy worker image holds SwarmUI, one backend (ComfyUI or HartsyInference) and nothing else. A **custom image** adds
what you choose: SwarmUI extensions, ComfyUI node packs, models, and the settings files an extension needs. You write a short
recipe, run a workflow, and get an image under your own Docker Hub name that you use like any other worker image.

You never build SwarmUI or ComfyUI yourself. A custom image is built **on top of** a published RunPod or Vast worker image, so it
keeps that provider's startup, handler and gateway exactly as they are.

## When you need one

A generic worker **silently ignores** settings from an extension it does not have. If you ask a worker for an image with an
extension's setting (a post-render effect, a wildcard directive) and the worker does not have that extension, you get a plain
image and no error. The same goes for a workflow that uses a ComfyUI node the worker does not have, and for models that live on a
volume you cannot attach (Vast Serverless).

Install the same extensions on your own SwarmUI too: the extension in your SwarmUI adds the settings to the UI, and the one in
the worker is what acts on them.

Only extensions that act on **generation** do anything on a worker. Cloud Backends forwards generation requests; an extension
that adds its own pages or a chat (LLMAssistant, ThreeD, UI-only extensions) does nothing there.

## Quick start

1. **Fork** [SwarmUI-Worker-Base](https://github.com/HartsyAI/SwarmUI-Worker-Base) on GitHub.
2. **Copy a recipe** from `kit/recipes/` to `kit/recipes/<your-name>.toml` and edit it (the reference is below). The file name
   and the recipe's `name` must match.
3. **Add two secrets** to your fork (Settings, Secrets and variables, Actions): `DOCKERHUB_USERNAME`, and `DOCKERHUB_TOKEN`, a
   Docker Hub access token that can push.
4. **Run the workflow**: Actions, "Custom image", Run workflow. It asks for:
   - the recipe's name,
   - the worker image to build on, for example `kalebbroo/swarmui-worker-runpod:2.0.0-comfyui` (RunPod) or
     `kalebbroo/swarmui-worker-vast:1.0.0-comfyui` (Vast). Its backend (`comfyui` or `hartsyinference`) must be the recipe's,
   - the tag to push, in your account: `yourname/swarmui-worker-runpod:my-image`.
5. **Use that tag** as the container image in Cloud Backends, in place of the generic one.

The workflow never runs for a pull request, so nobody else's code can reach your Docker Hub secrets. It refuses to replace a tag that
already exists: pick a new tag for each change.

To build on your own machine instead, with Docker and Python 3.11 or newer:

```powershell
python kit/make_dockerfile.py kit/recipes/my-image.toml `
    --source kalebbroo/swarmui-worker-runpod:2.0.0-comfyui@sha256:<digest> --final-user swarm --out build
docker build -t yourname/swarmui-worker-runpod:my-image build
python kit/verify_image.py yourname/swarmui-worker-runpod:my-image kalebbroo/swarmui-worker-runpod@sha256:<digest> --recipe my-image
```

`--final-user` is the user the source image runs as: `swarm` for RunPod images, `root` for Vast images (see its
`ai.hartsy.swarmui.user` label). `--allow-unpinned` accepts a tag in place of a digest, for local experiments only.

## What the build does

1. Reads the source image, and stops if its backend is not the recipe's.
2. Builds each extension in a .NET SDK stage exactly as SwarmUI would at startup, and copies the source and DLL into the image.
   (The worker image has no .NET SDK, so an extension SwarmUI wanted to build at startup would fail to load at every cold start.)
3. Installs each extension's `node_requirements`, each ComfyUI node pack, and each model, one layer per model, each model
   checked against its sha256.
4. Writes the recipe's `Data/` files and extra backends.
5. Starts SwarmUI once on CPU with all of it. Every extension must load from its DLL and every backend must reach running, or the
   build fails. ComfyUI node packs that fail to import fail here too.
6. Rewrites the backends for the GPU, adds the recipe to the image's build manifest, and restores the user.

Afterwards the workflow checks the image keeps its source's entrypoint, ports, healthcheck, user and labels, and runs the
CPU smoke test from the generic images over it. **No GPU is involved**, so a real generation is for you to try once the image is up.

## Recipe reference

A recipe is a TOML file, read by `kit/recipe.py`. Anything not listed here is an error, so a typo is found when you run it, and
no recipe can add a line to the Dockerfile.

```toml
schema_version = 1
name = "my-image"                 # lowercase letters, digits and '-'; must equal the file name
description = "What it is for"    # optional, one line
backend = "comfyui"               # or "hartsyinference"
tested_with = "2.0.0-comfyui"     # optional: the worker tag you last tested on. Information only, not a compatibility promise.

[[extensions]]                    # a SwarmUI extension
folder = "SwarmUI-Example"        # its folder under src/Extensions; decides its DLL's name, so use the name it expects
repo = "https://github.com/someone/SwarmUI-Example"
commit = "<40-character commit hash>"
engine = "image"                  # optional, see "HartsyInference engine" below
node_requirements = ["comfy_nodes/requirements.txt"]   # optional: requirements files inside the extension to install

[[nodes]]                         # a ComfyUI custom node pack (comfyui backend only)
folder = "ComfyUI-Example"
repo = "https://github.com/someone/ComfyUI-Example"
commit = "<40-character commit hash>"

[[models]]                        # a model, under SwarmUI's Models folder
path = "Stable-Diffusion/example.safetensors"
sha256 = "<64 hex characters>"    # required
url = "https://example.com/example.safetensors"

[[backends]]                      # an extra backend for Backends.fds, after the image's own (id 1, 2, ...)
type = "example-backend"
title = "Example"
settings = { Device = "cuda" }
prewarm_settings = { Device = "cpu" }    # laid over settings for the build's CPU boot

[[files]]                         # a file under SwarmUI's Data folder, for an extension that reads one
path = "Extensions/Example/config.fds"
content = "key: value\n"
```

Rules, all checked before anything is built:

- Repositories and URLs are `https://` only, with plain characters. Commits are full 40-character hashes: a branch name would
  make two builds differ.
- Paths are relative, with no `..`. Folder names are letters, digits, `.`, `_` and `-`, and cannot end in `.delete` or `.disable`
  (SwarmUI deletes and skips those).
- Every model needs its sha256. A mismatch fails the build, so a changed or hijacked download never ends up in an image.
- `Backends.fds` and `Settings.fds` cannot be supplied under `[[files]]`; the image writes them.
- `SwarmUI-HartsyInference` cannot be listed: a HartsyInference image already has it.

## ComfyUI node packs

A node pack is a git repository at a commit. If it has a `requirements.txt`, that is installed under the image's lock file, so a
pack cannot replace torch or anything else the image is pinned to.

**Not supported in recipe schema 1**, and refused by name when the build finds it: a pack that ships `install.py`, `install.sh` or
`setup.py`, needs system packages or external programs, or downloads its own models at install time. Those need a different
image than this kit builds. (`pyproject.toml` alone is fine.)

An extension that registers its own ComfyUI nodes from its folder lists the requirements file in `node_requirements`.

An extension may have no project file of its own (many are a few `.cs` files): the build gives it the project SwarmUI would
write for it, so it compiles the same way. An extension that does have one needs exactly one `.csproj` at its top level.

## HartsyInference engine

Extensions that use the HartsyInference engine each ship their own copy, at a version that normally floats. A worker holds one:

- On a **hartsyinference** image the engine is the version the image was built on. `engine = "image"` builds the extension on
  it. Naming another version fails the build.
- On a **comfyui** image there is no engine, so an extension that needs one states its version: `engine = "<version>"`.
- An extension that does not use the engine leaves `engine` out.

## What a build records

`docker run --rm --entrypoint cat <image> /opt/worker/build-manifest.json` shows everything in an image: the recipe (with its
sha256), each extension's commit and engine, each node pack's commit and the packages it installed, each model's path, sha256 and
size, the source image, and the full Python environments.

## Example recipes

| Recipe | Backend | Shows |
|---|---|---|
| `postrender` | comfyui | An extension and the node pack it drives: PostRender with ProPost (film grain, vignette, LUTs). Needs the same extension on your own SwarmUI |
| `custom-nodes` | comfyui | One ComfyUI node pack for custom workflows |
| `krea2-turbo` | hartsyinference | Models baked in: Krea 2 Turbo, for Vast Serverless, which cannot attach a volume |
| `audiolab` | hartsyinference | An extension that uses the HartsyInference engine (`engine = "image"`). No audio weights are baked in, so the first audio request downloads them |

`kit/ci/` holds the recipes this repository's own CI builds on every change. They are test fixtures, not examples to copy.

## Not covered

- **Private images and other registries.** The workflow reads the source image from Docker Hub and pushes to Docker Hub.
- **Loading extensions from a volume at runtime.** Extensions are part of the image.
- **Combining baked models with a volume.** A worker warns that baked models are hidden when a volume is attached.
- **Vast.** The kit's checks run against the RunPod and base images in CI. A Vast-based image is built the same way, but has not
  been run on a Vast GPU.
