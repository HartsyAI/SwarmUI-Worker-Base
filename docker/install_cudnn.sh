#!/bin/bash
# Pinned from NVIDIA's compute/cudnn/redist/redistrib_9.21.0.json.
# Keep the driver-specific builds separate. Never expose both sonames to the loader.
set -euo pipefail
version=9.21.0.82
# NVIDIA cuda/redist/redistrib_{12.8.1,13.0.2}.json. The runtime base provides
# CUDA 12.8, but cuDNN dynamically opens matching CUDA libraries during inference.
install_cuda_libs() {
    local name="$1" release="$2" digest="$3"
    local archive="$name-linux-x86_64-$release-archive"
    curl --fail --location --silent --show-error --retry 3 --max-time 900 \
        "https://developer.download.nvidia.com/compute/cuda/redist/$name/linux-x86_64/$archive.tar.xz" -o /tmp/runtime.tar.xz
    echo "$digest  /tmp/runtime.tar.xz" | sha256sum -c -
    tar -xJf /tmp/runtime.tar.xz --strip-components=1 -C "$dest" --exclude='*.a' "$archive/lib"
    rm /tmp/runtime.tar.xz
}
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
    if [ "$major" = 13 ]; then
        install_cuda_libs cuda_cudart 13.0.96 25b8071951baba827be1580b841d363464f6ee6c39f48d33a81646f90cc95ed1
        install_cuda_libs cuda_nvrtc 13.0.88 00038aac08e1dba6f1933237dbfb217ac6452ae24fab970edcac808f103ca64b
        install_cuda_libs libnvjitlink 13.0.88 25f9763fd60122a4f728eec22ac4e64e46ea8679e140234f15eaec008e6c41a8
        install_cuda_libs libcublas 13.1.0.3 88bc951efd906032a371153ca61975e0d9c4761e4012169169a6b3a47931606e
    else
        install_cuda_libs cuda_nvrtc 12.8.93 992f5e4d95cb499f41e442245efa877dbd60c711451afe680a26700d61eb3843
    fi
    LD_LIBRARY_PATH="$dest/lib:${LD_LIBRARY_PATH:-}" python3 - "$major" <<'PY'
import ctypes
import sys
for name in ("cudart", "nvrtc", "nvJitLink", "cublasLt", "cublas"):
    ctypes.CDLL(f"lib{name}.so.{sys.argv[1]}")
lib = ctypes.CDLL("libcudnn.so.9")
if lib.cudnnGetCudartVersion() // 1000 != int(sys.argv[1]) or lib.cudnnGetVersion() < 92100:
    raise RuntimeError("Unexpected cuDNN version or CUDA major")
PY
done
