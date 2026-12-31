#!/usr/bin/bash
# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# From a Fedora source checkout, install rpm-build and desktop-file-utils.
# Run packaging/build-rpm.sh [destination-directory]. No sudo needed to build.
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
dest=$(realpath -m -- "${1:-$root/dist}")
cd "$root"
if ! command -v rpmbuild >/dev/null || ! command -v desktop-file-validate >/dev/null; then
    echo 'Install the build tools with sudo dnf install rpm-build desktop-file-utils' >&2
    exit 1
fi
top=$(mktemp -d)
trap 'rm -rf -- "$top"' EXIT
mkdir -p "$top"/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS} "$dest"
export LC_ALL=C TZ=UTC SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-1798588800}"
spec=packaging/drivedrop.spec
packaging/source.sh "$top/SOURCES"
rpmbuild -bb --define "_topdir $top" \
    --define '_buildhost localhost' \
    --define 'use_source_date_epoch_as_buildtime 1' \
    --define 'build_mtime_policy clamp_to_source_date_epoch' \
    "$spec"
for package in "$top"/RPMS/noarch/drivedrop-*.noarch.rpm; do
    install -m 0644 "$package" "$dest/"
    printf 'Built %s/%s\n' "$dest" "$(basename -- "$package")"
done
