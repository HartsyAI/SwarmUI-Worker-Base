#!/usr/bin/env bash
# Downloads one model into the image's Models folder and checks it against the recipe's sha256.
#   fetch_model.sh <path under Models> <sha256> <https url>
# One call is one Dockerfile layer, so a client pulls a recipe's models in parallel.
set -euo pipefail

rel="${1:?path}"
sha="${2:?sha256}"
url="${3:?url}"
dest="${SWARMUI_DIR:-/opt/swarmui}/Models/$rel"
info="${KIT_INFO:-/opt/worker/kit-info}/models"

mkdir -p "$(dirname "$dest")" "$info"
# HTTPS only, through every redirect.
# CURL is only ever set by the tests, to stand in for curl; it is unquoted on purpose, so it can be a command and a script.
# shellcheck disable=SC2086
${CURL:-curl} -fL --proto '=https' --proto-redir '=https' --retry 5 --retry-delay 10 -o "$dest" "$url"
echo "$sha  $dest" | sha256sum -c -
if [ ! -s "$dest" ]; then
    echo "$dest is empty" >&2
    exit 1
fi
printf '{"path": "%s", "sha256": "%s", "url": "%s", "bytes": %s}\n' "$rel" "$sha" "$url" "$(stat -c %s "$dest")" \
    > "$info/$(printf '%s' "$rel" | tr '/' '_').json"
