#!/usr/bin/env bash
# Installs one ComfyUI custom node pack into SwarmUI's managed node folder, at a commit.
#   install_node.sh <folder> <repo> <commit>
#
# What a node pack may need in schema 1: a git repository at a commit, and optionally a requirements.txt, installed
# under the image's lock file so nothing can replace torch. A pack that needs more (install.py, system packages,
# its own downloads) is refused by name; it needs a different kind of image than this kit builds.
set -euo pipefail

folder="${1:?folder}"
repo="${2:?repo}"
commit="${3:?commit}"
swarm="${SWARMUI_DIR:-/opt/swarmui}"
comfy="$swarm/dlbackend/ComfyUI"
dest="$swarm/src/BuiltinExtensions/ComfyUIBackend/DLNodes/$folder"
build="${BUILD_DIR:-/build}"
info="${KIT_INFO:-/opt/worker/kit-info}/nodes"

if [ ! -x "$comfy/venv/bin/python" ]; then
    echo "There is no ComfyUI in this image; node packs need a comfyui worker image." >&2
    exit 1
fi
if [ -e "$dest" ]; then
    echo "$dest already exists" >&2
    exit 1
fi
git init -q "$dest"
git -C "$dest" remote add origin "$repo"
git -C "$dest" fetch -q --depth 1 origin "$commit"
git -C "$dest" checkout -q FETCH_HEAD
got="$(git -C "$dest" rev-parse HEAD)"
if [ "$got" != "$commit" ]; then
    echo "Asked for $commit of $repo but got $got" >&2
    exit 1
fi

for unsupported in install.py install.sh setup.py; do
    if [ -e "$dest/$unsupported" ]; then
        echo "Node pack '$folder' ships $unsupported. The kit only supports node packs that are a git repo plus an optional requirements.txt." >&2
        exit 1
    fi
done

packages=""
if [ -f "$dest/requirements.txt" ]; then
    before="$("$comfy/venv/bin/python" -m pip freeze --all | sort)"
    PIP_CONSTRAINT="$build/locks/comfyui.txt" "$comfy/venv/bin/python" -s -m pip install --no-cache-dir -r "$dest/requirements.txt"
    packages="$(comm -13 <(printf '%s\n' "$before") <("$comfy/venv/bin/python" -m pip freeze --all | sort) | paste -sd, -)"
fi

# SwarmUI would pull a managed node's git repository at start if updates were on; they are off, and without the
# .git folder it cannot be asked to. The commit is kept in the manifest.
rm -rf "$dest/.git"

# Whether it imports is settled by the build's prewarm boot, which loads ComfyUI with every node pack in place and
# fails the build on an import error.
mkdir -p "$info"
printf '{"folder": "%s", "repo": "%s", "commit": "%s", "packages_installed": "%s"}\n' \
    "$folder" "$repo" "$commit" "$packages" > "$info/$folder.json"
echo "Installed node pack $folder at ${commit:0:12}"
