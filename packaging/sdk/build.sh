#!/usr/bin/env bash
# Build the npm package of the ARCHON SDK from archon/web/static:
#   packaging/sdk/build.sh [OUTPUT_DIR]   ->  OUTPUT_DIR/archon-sdk-VERSION.tgz (default dist/)
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
static="$root/archon/web/static"
out=$(mkdir -p "${1:-$root/dist}" && cd "${1:-$root/dist}" && pwd)

version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$root/archon/__init__.py")
sdk_version=$(sed -n 's/^export const SDK_VERSION = "\(.*\)";$/\1/p' "$static/archon-client.js")
if [ "$version" != "$sdk_version" ]; then
  echo "build.sh: SDK_VERSION ($sdk_version) differs from ARCHON $version" >&2
  exit 1
fi

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
cp "$static"/archon-client.js "$static"/archon-elements.js "$static"/archon.js "$static"/zstd.js \
   "$static"/lzma.js "$stage/"
cp -r "$here/types" "$stage/"
# The SDK is part of archon-core (Apache-2.0), also when built from the full tree.
license="$root/LICENSE"
[ -f "$root/tools/public_core/files/LICENSE" ] && license="$root/tools/public_core/files/LICENSE"
cp "$license" "$stage/LICENSE"
sed "s/VERSION/$version/g" "$here/README.md" > "$stage/README.md"
sed "s/\"version\": \"0.0.0\"/\"version\": \"$version\"/" "$here/package.json" > "$stage/package.json"

(cd "$stage" && npm pack --silent --pack-destination "$out" >/dev/null)
echo "$out/archon-sdk-$version.tgz"
