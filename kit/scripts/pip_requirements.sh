#!/usr/bin/env bash
# Installs a requirements.txt that ships inside an extension (its ComfyUI nodes register themselves from the
# extension's own folder, and nothing else installs what they import), under the image's lock file.
#   pip_requirements.sh <extension folder> <requirements path inside it>
set -euo pipefail

folder="${1:?extension folder}"
rel="${2:?requirements path}"
swarm="${SWARMUI_DIR:-/opt/swarmui}"
comfy="$swarm/dlbackend/ComfyUI"
build="${BUILD_DIR:-/build}"
file="$swarm/src/Extensions/$folder/$rel"

if [ ! -x "$comfy/venv/bin/python" ]; then
    echo "There is no ComfyUI in this image; an extension's node requirements need a comfyui worker image." >&2
    exit 1
fi
if [ ! -f "$file" ]; then
    echo "Extension '$folder' has no $rel" >&2
    exit 1
fi
PIP_CONSTRAINT="$build/locks/comfyui.txt" "$comfy/venv/bin/python" -s -m pip install --no-cache-dir -r "$file"
