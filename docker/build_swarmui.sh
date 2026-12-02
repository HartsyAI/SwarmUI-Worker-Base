#!/usr/bin/env bash
# Builds SwarmUI (and, for BACKEND=hartsyinference, the HartsyInference extension, through build_extension.sh)
# at pinned commits.
# Runs in the .NET SDK stage; the runtime image only ever receives the build output.
set -euo pipefail

: "${SWARMUI_REPO:?}" "${SWARMUI_REF:?}" "${BACKEND:?}"

# Checks out an exact commit. `git clone --depth 1` cannot target an arbitrary sha, so fetch it.
fetch_ref() {
    local dest="$1" repo="$2" ref="$3"
    git init -q "$dest"
    git -C "$dest" remote add origin "$repo"
    git -C "$dest" fetch -q --depth 1 origin "$ref"
    git -C "$dest" checkout -q FETCH_HEAD
}

fetch_ref /opt/swarmui "$SWARMUI_REPO" "$SWARMUI_REF"
cd /opt/swarmui
dotnet build src/SwarmUI.csproj --configuration Release -o ./src/bin/live_release
git rev-parse HEAD > src/bin/last_build

case "$BACKEND" in
    comfyui)
        ;;
    hartsyinference)
        : "${HARTSYINFERENCE_REPO:?}" "${HARTSYINFERENCE_REF:?}"
        # "latest" (a local build with the defaults) leaves the engine floating; CI always passes the version to pin.
        engine="${HARTSYINFERENCE_ENGINE:-latest}"
        if [ "$engine" = latest ]; then engine=""; fi
        bash "$(dirname "$0")/build_extension.sh" SwarmUI-HartsyInference "$HARTSYINFERENCE_REPO" "$HARTSYINFERENCE_REF" "$engine"
        ;;
    *)
        echo "Unknown BACKEND '$BACKEND' (expected comfyui or hartsyinference)" >&2
        exit 1
        ;;
esac

# Intermediate build files are never needed at runtime.
rm -rf /opt/swarmui/src/obj
