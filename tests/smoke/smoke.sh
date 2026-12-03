#!/usr/bin/env bash
# CPU smoke test for a built image. It runs the image twice:
#   1. As shipped, with a model folder mounted: the gateway enforces auth, SwarmUI answers through it,
#      the expected backends are configured, the mounted model is linked and listed, and no secret
#      reaches the logs or SwarmUI.
#   2. With no network at all and its backends in their CPU form: SwarmUI, its extensions and every
#      backend must still come up, which proves a cold worker depends on nothing it has to download.
#
# Usage: tests/smoke/smoke.sh <image> <backend> [<expected backend types, comma separated>]
# An image with more backends than its own (a custom image) passes the full list as the third argument.
#
# The runner has no GPU, so a real generation is never part of this test.
set -euo pipefail

IMAGE="$1"
BACKEND="$2"
own_type="$([ "$BACKEND" = comfyui ] && echo comfyui_selfstart || echo hartsyinference)"
EXPECTED="${3:-$own_type}"
PORT="${SMOKE_PORT:-17801}"
TOKEN="$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 48)"
# base64url without padding, as the Cloud Backends extension sends it.
CONFIG="$(printf '{"worker_token":"%s"}' "$TOKEN" | base64 -w0 | tr '+/' '-_' | tr -d '=')"
NAME="swarmui-smoke-$$"
OFFLINE="swarmui-smoke-offline-$$"
BASE="http://127.0.0.1:${PORT}"
MODELS="$(mktemp -d)"
FIXTURE="Stable-Diffusion/smoke-fixture.safetensors"

save_logs() {
    # Only while the container exists: after it is removed this would overwrite a saved log with an error.
    if docker inspect "$1" > /dev/null 2>&1; then
        docker logs "$1" > "$2" 2>&1 || true
    fi
}

cleanup() {
    save_logs "$NAME" smoke-container.log
    save_logs "$OFFLINE" smoke-offline.log
    docker rm -f "$NAME" "$OFFLINE" > /dev/null 2>&1 || true
    rm -rf "$MODELS"
}
trap cleanup EXIT

fail() {
    echo "SMOKE FAIL: $*" >&2
    exit 1
}

api() {
    # POSTs a JSON body to a SwarmUI API route through the gateway, with the token.
    curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d "$2" "$BASE/API/$1"
}

# A real, tiny safetensors file (an 8-byte header length, a JSON header, one 4-byte tensor), so SwarmUI
# reads it as a model rather than this only proving that a folder holds a file.
mkdir -p "$MODELS/Stable-Diffusion"
python3 - "$MODELS/$FIXTURE" << 'EOF'
import json, struct, sys
header = json.dumps({"__metadata__": {"modelspec.title": "Smoke fixture"},
                     "w": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
header += b" " * (-len(header) % 8)
with open(sys.argv[1], "wb") as f:
    f.write(struct.pack("<Q", len(header)) + header + b"\0\0\0\0")
EOF
chmod -R a+rX "$MODELS"

docker run -d --name "$NAME" -p "127.0.0.1:${PORT}:7801" -e SWARMUI_WORKER_CONFIG="$CONFIG" \
    -v "$MODELS:/models:ro" -e SWARMUI_MODEL_ROOT=/models "$IMAGE" > /dev/null

echo "Waiting for SwarmUI behind the gateway..."
for _ in $(seq 1 180); do
    code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $TOKEN" \
        -H 'Content-Type: application/json' -d '{}' "$BASE/API/GetNewSession" || true)"
    [ "$code" = "200" ] && break
    if ! docker inspect -f '{{.State.Running}}' "$NAME" | grep -q true; then
        fail "container exited during startup"
    fi
    sleep 5
done
[ "$code" = "200" ] || fail "SwarmUI never answered through the gateway (last HTTP $code)"

echo "Checking the gateway refuses unauthenticated and wrong-token requests..."
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -d '{}' "$BASE/API/GetNewSession")"
[ "$code" = "401" ] || fail "no-token request got HTTP $code, expected 401"
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Authorization: Bearer wrong' -d '{}' "$BASE/API/GetNewSession")"
[ "$code" = "401" ] || fail "wrong-token request got HTTP $code, expected 401"
code="$(curl -s -o /dev/null -w '%{http_code}' "$BASE/Text2Image?worker_token=$TOKEN")"
[ "$code" = "401" ] || fail "URL login is on by default (HTTP $code)"

echo "Checking the configured backends are exactly: $EXPECTED"
session="$(api GetNewSession '{}' | python3 -c 'import sys,json; print(json.load(sys.stdin)["session_id"])')"
backends="$(api ListBackends "{\"session_id\": \"$session\"}")"
echo "$backends" | EXPECTED="$EXPECTED" python3 -c "
import os, sys, json
data = json.load(sys.stdin)
types = sorted(b.get('type') for b in data.values() if isinstance(b, dict))
expected = sorted(t for t in os.environ['EXPECTED'].split(',') if t)
missing = [t for t in expected if t not in types]
unexpected = [t for t in types if t not in expected]
assert not missing and not unexpected and len(types) == len(expected), \
    f'backends {types}, expected {expected} (missing {missing}, unexpected {unexpected})'
print('backends ok:', types)
" || fail "backend check failed: $backends"

echo "Checking the mounted model is linked into the worker's own tree..."
docker exec "$NAME" test -L "/tmp/swarmui-models/$FIXTURE" || fail "the model was not linked into /tmp/swarmui-models"
docker exec "$NAME" test -f "/tmp/swarmui-models/$FIXTURE" || fail "the model's link does not resolve"

echo "Checking SwarmUI lists the mounted model..."
listed=""
for _ in $(seq 1 24); do
    listed="$(api ListModels "{\"session_id\": \"$session\", \"path\": \"\", \"depth\": 4, \"subtype\": \"Stable-Diffusion\"}")"
    grep -q "smoke-fixture" <<< "$listed" && break
    sleep 5
done
grep -q "smoke-fixture" <<< "$listed" || fail "SwarmUI does not list the mounted model: $listed"

logs="$(docker logs "$NAME" 2>&1)"
echo "Checking the worker reported its model root..."
grep -q "Model root /models: 1 model files" <<< "$logs" || fail "the worker did not report 1 model file under /models"

if [ "$BACKEND" = hartsyinference ]; then
    # This runner has no GPU, which makes it the test for the opposite of a silent CPU fallback:
    # HartsyInference must be errored here, and the worker must say so.
    echo "Checking HartsyInference refuses to run without a GPU..."
    for _ in $(seq 1 24); do
        logs="$(docker logs "$NAME" 2>&1)"
        grep -q "A backend failed to start" <<< "$logs" && break
        grep -q "Backends running; worker ready" <<< "$logs" && fail "HartsyInference is running on a machine with no GPU: it fell back to the CPU"
        sleep 5
    done
    grep -q "A backend failed to start" <<< "$logs" || fail "the worker never reported the backend's failure on a machine with no GPU"
fi

echo "Checking the token never reached the logs..."
# Read in full first: with pipefail, grep -q stopping at a match would fail the pipe and hide the leak.
logs="$(docker logs "$NAME" 2>&1)"
grep -qF -e "$TOKEN" -e "$CONFIG" <<< "$logs" && fail "worker token appears in container logs"

echo "Checking SwarmUI never received the token..."
swarm_env="$(docker exec "$NAME" sh -c 'for e in /proc/[0-9]*/environ; do p="${e%/environ}"; case "$(readlink "$p/exe" 2>/dev/null)" in */SwarmUI) tr "\0" "\n" < "$e";; esac; done')"
[ -n "$swarm_env" ] || fail "could not read SwarmUI's environment"
grep -qF -e "SWARMUI_WORKER_CONFIG" -e "$TOKEN" -e "$CONFIG" <<< "$swarm_env" && fail "the worker config reached SwarmUI's environment"

echo "Checking SwarmUI listens on loopback only..."
addr="$(docker exec "$NAME" sh -c "hostname -i | cut -d' ' -f1")"
[ -n "$addr" ] || fail "could not read the container's own address"
code="$(docker exec "$NAME" curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://$addr:7810/" || true)"
# 000 is a refused connection; any HTTP answer, whatever its status, means SwarmUI listens beyond loopback.
[ "$code" = "000" ] || fail "SwarmUI's internal port answers on a non-loopback address ($addr): HTTP $code"

save_logs "$NAME" smoke-container.log
docker rm -f "$NAME" > /dev/null 2>&1 || true

echo "Starting again with no network, backends on CPU..."
# The image ships its backends in their GPU form; rewrite them as the build's own prewarm boot does.
# An image with extra backends keeps their list at /build/extra-backends.json.
# SwarmUI runs at debug level here, the only level at which it says what it installs.
# shellcheck disable=SC2016
docker run -d --name "$OFFLINE" --network none -e SWARMUI_WORKER_CONFIG="$CONFIG" -e SWARMUI_SWARM_LOG_LEVEL=debug \
    --entrypoint /bin/sh "$IMAGE" -c '
    extra=""
    if [ -f /build/extra-backends.json ]; then extra="--extra /build/extra-backends.json"; fi
    python3 /build/backends.py "$1" --prewarm $extra && exec /opt/worker/venv/bin/python -m swarmui_worker
' sh "$BACKEND" > /dev/null

ready=""
for _ in $(seq 1 180); do
    logs="$(docker logs "$OFFLINE" 2>&1)"
    if grep -q "Backends running; worker ready" <<< "$logs"; then ready=1; break; fi
    grep -q "A backend failed to start" <<< "$logs" && fail "a backend failed to start without a network"
    if ! docker inspect -f '{{.State.Running}}' "$OFFLINE" | grep -q true; then
        fail "container exited during startup without a network"
    fi
    sleep 5
done
[ -n "$ready" ] || fail "the backends never reached running without a network"

echo "Checking the cold start installed nothing..."
# SwarmUI does not notice when a pip call fails, so a package it wants and cannot install is retried at
# every cold start: a silent delay, and a network dependency. The build is meant to leave none wanted.
installs="$(grep -oE "(Installing|Updating) '[^']+' for ComfyUI" <<< "$logs" | sort -u || true)"
[ -z "$installs" ] || fail "SwarmUI tried to install packages at a cold start: $installs"

echo "SMOKE PASS ($BACKEND)"
