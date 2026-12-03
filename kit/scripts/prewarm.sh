#!/usr/bin/env bash
# The build-time boot of a custom image: SwarmUI starts once on CPU with every backend of the image, proves the
# extensions loaded from their DLLs and every backend reached running, and the image's Backends.fds is then written
# in its GPU form. The same two checks as the base image, over this image's whole list.
#
# Environment: BACKEND, EXPECT_EXTENSIONS (space separated folder names), KEEP_DATA (space separated names
# directly under Data/ the recipe supplied).
set -euo pipefail

: "${BACKEND:?}"
export PIP_CONSTRAINT=/build/locks/comfyui.txt
args=()
for folder in ${EXPECT_EXTENSIONS:-}; do args+=(--expect-extension "$folder"); done
for name in ${KEEP_DATA:-}; do args+=(--keep "$name"); done

python3 /build/backends.py "$BACKEND" --prewarm --extra /build/extra-backends.json
/opt/worker/venv/bin/python /build/prewarm.py "${args[@]}"
python3 /build/backends.py "$BACKEND" --extra /build/extra-backends.json
