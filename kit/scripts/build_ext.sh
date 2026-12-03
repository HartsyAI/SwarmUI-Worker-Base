#!/usr/bin/env bash
# Builds one extension in the .NET SDK stage of a custom image, through the base image's build_extension.sh.
#   build_ext.sh <folder> <repo> <commit> <engine>
# <engine> is "none" (the extension does not use the HartsyInference engine), "image" (the engine version the
# source image was built on), or an explicit engine version.
#
# A recipe never resolves "latest". On a HartsyInference image the engine is the one the image holds, and an extension
# that names another version is refused: two copies of the engine in one image are never what anyone meant.
set -euo pipefail

folder="${1:?folder}"
repo="${2:?repo}"
commit="${3:?commit}"
setting="${4:?engine}"
build="${BUILD_DIR:-/build}"
image_engine="$(tr -d '[:space:]' < "$build/engine")"

engine=""
case "$setting" in
    none) ;;
    image)
        if [ -z "$image_engine" ]; then
            echo "Extension '$folder' asks for the image's HartsyInference engine, but this image has none. Give the engine version in the recipe (engine = \"<version>\")." >&2
            exit 1
        fi
        engine="$image_engine"
        ;;
    *)
        if [ -n "$image_engine" ] && [ "$setting" != "$image_engine" ]; then
            echo "Extension '$folder' asks for HartsyInference engine $setting, but the image holds $image_engine." >&2
            exit 1
        fi
        engine="$setting"
        ;;
esac
exec bash "$build/build_extension.sh" "$folder" "$repo" "$commit" "$engine"
