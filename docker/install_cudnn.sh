#!/bin/bash
# Pinned from NVIDIA's compute/cudnn/redist/redistrib_9.21.0.json.
# Keep the driver-specific builds separate. Never expose both sonames to the loader.
set -euo pipefail
version=9.21.0.82
for major in 12 13; do
    case "$major" in
        12) sha=9f97dde6528a1733550c79ee3f5ba3e9a0638e0e1670e4b167d56e0ef6d5910b ;;
        13) sha=f52b44a8cd5e9560ace9e2656771b2f03598ddee2cf41cf252b8a29867e5381c ;;
    esac
    name="cudnn-linux-x86_64-${version}_cuda${major}-archive"
    dest="/opt/cudnn/cuda$major"
    mkdir -p "$dest"
    curl --fail --location --silent --show-error --retry 3 --max-time 900 \
        "https://developer.download.nvidia.com/compute/cudnn/redist/cudnn/linux-x86_64/$name.tar.xz" -o /tmp/cudnn.tar.xz
    echo "$sha  /tmp/cudnn.tar.xz" | sha256sum -c -
    tar -xJf /tmp/cudnn.tar.xz --strip-components=1 -C "$dest" --exclude='*.a'
    rm /tmp/cudnn.tar.xz
    LD_LIBRARY_PATH="$dest/lib:${LD_LIBRARY_PATH:-}" python3 - "$major" <<'PY'
import ctypes
import sys
lib = ctypes.CDLL("libcudnn.so.9")
if lib.cudnnGetCudartVersion() // 1000 != int(sys.argv[1]) or lib.cudnnGetVersion() < 92100:
    raise RuntimeError("Unexpected cuDNN version or CUDA major")
PY
done
