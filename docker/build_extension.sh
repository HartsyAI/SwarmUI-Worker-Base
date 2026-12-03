#!/usr/bin/env bash
# Fetches one SwarmUI extension at a commit and builds it exactly as SwarmUI would at startup, so
# SwarmUI finds the result and never tries to build it again. The runtime image has no .NET SDK:
# an extension SwarmUI wants to rebuild fails to load at every cold start.
#
#   build_extension.sh <folder> <repo> <ref> [<HartsyInference engine version>]
#
# <folder> is the extension's folder name under src/Extensions. It decides the DLL's name, so it must
# be the name the extension expects. Needs the .NET SDK, git, and a built SwarmUI in $SWARMUI_DIR.
#
# This mirrors BuildExtension in SwarmUI's src/Core/ExtensionsManager.cs. If that changes, change this:
#   - the DLL is src/bin/extensions/SwarmExtension<folder>/SwarmExtension<folder>-<hash>.dll, where
#     <hash> is the first 8 characters of `git rev-parse HEAD` in the extension's folder;
#   - `dotnet build <project> -c Release -o <that folder>` with BaseIntermediateOutputPath set to
#     src/obj/extensions/SwarmExtension<folder>/ and TargetName set to the DLL's name;
#   - the extension's own bin/ and obj/ folders must not exist;
#   - an extension with no project file gets the generated SwarmAutoGenExtensionProjectFile.csproj.
set -euo pipefail

folder="${1:?folder}"
repo="${2:?repo}"
ref="${3:?ref}"
engine="${4:-}"
swarm="${SWARMUI_DIR:-/opt/swarmui}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! [[ "$folder" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || [[ "$folder" == *.delete || "$folder" == *.disable ]]; then
    # SwarmUI deletes folders ending in .delete and skips ones ending in .disable.
    echo "Bad extension folder name '$folder'" >&2
    exit 1
fi
if [ -n "$engine" ] && ! [[ "$engine" =~ ^[0-9A-Za-z.+-]+$ ]]; then
    echo "Bad engine version '$engine'" >&2
    exit 1
fi

ext="$swarm/src/Extensions/$folder"
if [ -e "$ext" ]; then
    echo "$ext already exists" >&2
    exit 1
fi
# `git clone --depth 1` cannot target an arbitrary commit, so fetch it.
git init -q "$ext"
git -C "$ext" remote add origin "$repo"
git -C "$ext" fetch -q --depth 1 origin "$ref"
git -C "$ext" checkout -q FETCH_HEAD

commit="$(git -C "$ext" rev-parse HEAD)"
hash="${commit:0:8}"
if ! [[ "$hash" =~ ^[0-9a-f]{8}$ ]]; then
    # SwarmUI names the DLL "-unknown" when git gives it no hash, which would not match this build.
    echo "Could not read the commit of $ext (got '$commit')" >&2
    exit 1
fi

# SwarmUI sorts the folder's project files by whether their path contains "extension". Every path
# under src/Extensions does, so it really takes whichever the file system lists first. With more than
# one project file that is not predictable, and this build could pick a different one than SwarmUI.
mapfile -t projects < <(find "$ext" -maxdepth 1 -name '*.csproj' | sort)
if [ "${#projects[@]}" -eq 0 ]; then
    # An extension with no project file of its own gets the one SwarmUI writes for it (ExtensionsManager.ReferenceCsproj).
    # Many extensions are just source files and rely on this.
    printf '%s
' '<Project Sdk="Microsoft.NET.Sdk.Web">' '    <PropertyGroup>'         '        <AssemblyName>MyUnconfiguredExtension</AssemblyName>' '    </PropertyGroup>'         '    <Import Project="../../SwarmUI.extension.props" />' '</Project>' > "$ext/SwarmAutoGenExtensionProjectFile.csproj"
    projects=("$ext/SwarmAutoGenExtensionProjectFile.csproj")
fi
if [ "${#projects[@]}" -ne 1 ]; then
    echo "Extension '$folder' has ${#projects[@]} project files at its top level; exactly one is supported" >&2
    exit 1
fi
project="${projects[0]}"

rm -rf "$ext/bin" "$ext/obj"
dll="SwarmExtension$folder"
out="$swarm/src/bin/extensions/$dll"
props="-p:BaseIntermediateOutputPath=$swarm/src/obj/extensions/$dll/;TargetName=$dll-$hash"
args=(build "$project" -c Release -o "$out/" "$props")
if [ -n "$engine" ]; then
    # Extensions reference the HartsyInference engine at a floating version. Pin it for this build.
    args+=("-p:CustomAfterMicrosoftCommonTargets=$here/engine_pin.targets;HartsyEngineVersion=$engine")
fi
(cd "$ext" && dotnet "${args[@]}")

if [ ! -f "$out/$dll-$hash.dll" ]; then
    echo "Build of '$folder' did not produce $out/$dll-$hash.dll" >&2
    exit 1
fi
rm -rf "$ext/bin" "$ext/obj"

# Which engine the build really got, from NuGet's own record of the restore.
restored="$(grep -o '"HartsyInference/[^"]*"' "$swarm/src/obj/extensions/$dll/project.assets.json" 2> /dev/null | head -1 | cut -d/ -f2 | tr -d '"' || true)"
if [ -n "$engine" ] && [ "$restored" != "$engine" ]; then
    echo "Extension '$folder' was to be built on HartsyInference engine $engine, but the build restored '${restored:-none}'" >&2
    exit 1
fi

# Read back into the image's build manifest.
printf '{"folder": "%s", "repo": "%s", "commit": "%s", "engine": "%s"}\n' "$folder" "$repo" "$commit" "$restored" > "$out/build-info.json"
echo "Built extension $folder at ${commit:0:12}${restored:+ on HartsyInference engine $restored}"
