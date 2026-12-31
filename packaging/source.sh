#!/usr/bin/bash
# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# Ship an explicit manifest. Local app state, signing keys and OAuth files are excluded.
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
dest=$(realpath -m -- "${1:-$root/dist}")
cd "$root"
mkdir -p "$dest"
export LC_ALL=C TZ=UTC SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-1798588800}"
version=$(awk '$1 == "Version:" { print $2 }' packaging/drivedrop.spec)
name="drivedrop-$version"
files=(
  .gitignore LICENSE NOTICE CHANGELOG.md LINUX.md REQUIRE_PUBLISHER README.md MAINTAINERS.md PRIVACY.md Makefile
  __main__.py drivedrop/{__init__,auth,cloud,drive,helper,personal,profile,provision,runtime,sync,ui}.py
  drivedrop.service org.drivedrop.DriveDrop.{desktop,svg}
  drivedrop/{backing,browser,changes,edits,filesystem,folder,folders,layout,marker,native,staging}.py
  nautilus/DriveDrop.py nautilus/emblem-drivedrop-{cloud,downloaded,synced}.svg
  tests/test_{backing,browser,changes,edits,filesystem,folders,layout,marker,native,nautilus}.py
  packaging/{prepare-client.py,build-rpm.sh,source.sh,drivedrop.spec}
  packaging/linux/{stage.sh,build-deb.sh,build-source.sh,PKGBUILD.in,vendor/fuse.py,vendor/LICENSE.fusepy}
  tests/test_{provision,publisher,scratch,installer}.py
  tests/__init__.py tests/test_{auth,cloud,drive,helper,pending,personal,runtime,sync}.py
)
for file in "${files[@]}"; do
    [[ -f "$file" && ! -L "$file" ]] || { echo "Expected a regular file: $file" >&2; exit 1; }
done
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime="@$SOURCE_DATE_EPOCH" \
    --transform="s,^,$name/," --format=gnu -cf - "${files[@]}" | gzip -n > "$dest/$name.tar.gz"
echo "Built $dest/$name.tar.gz"
