#!/usr/bin/env bash
# Checks a finished custom image for what the build must have left: every extension's folder and DLL, owned by the
# worker's user; nothing in the worker's folders owned by anyone else.
#   check_image.sh <extension folder>...
set -euo pipefail

swarm="${SWARMUI_DIR:-/opt/swarmui}"
for folder in "$@"; do
    [ -d "$swarm/src/Extensions/$folder/.git" ] || { echo "Extension '$folder' has no source folder in the image" >&2; exit 1; }
    commit="$(git -C "$swarm/src/Extensions/$folder" rev-parse HEAD)"
    dll="$swarm/src/bin/extensions/SwarmExtension$folder/SwarmExtension$folder-${commit:0:8}.dll"
    [ -f "$dll" ] || { echo "Extension '$folder' has no built DLL at $dll" >&2; exit 1; }
done
# Only folders that exist: a HartsyInference image has no ComfyUI node folder, and find's failure would end the script.
roots=()
for root in "$swarm/src/Extensions" "$swarm/src/bin/extensions" "$swarm/Models" "$swarm/Data"         "$swarm/src/BuiltinExtensions/ComfyUIBackend/DLNodes"; do
    [ -d "$root" ] && roots+=("$root")
done
stray="$(find "${roots[@]}" ! -user swarm -print | head -5)"
if [ -n "$stray" ]; then
    echo "Files the worker's user does not own:" >&2
    echo "$stray" >&2
    exit 1
fi
echo "Image contents ok"
