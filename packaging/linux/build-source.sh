#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
set -euo pipefail
umask 022
export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-1798588800}"
root=$(cd -- "$(dirname -- "$0")/../.." && pwd -P)
out=$(realpath -m -- "${1:-$root/dist}")
mkdir -p "$out"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
"$root/packaging/source.sh" "$tmp" >/dev/null
version=$(awk '$1 == "Version:" { print $2 }' "$root/packaging/drivedrop.spec")
archive="$out/drivedrop-$version.tar.gz"
install -m 0644 "$tmp/drivedrop-$version.tar.gz" "$archive"
digest=$(sha256sum < "$archive" | cut -d ' ' -f1)
sed "s/@DIGEST@/$digest/" "$root/packaging/linux/PKGBUILD.in" > "$out/PKGBUILD"
echo "Built $archive and its PKGBUILD"
