#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
set -euo pipefail
umask 022
export LC_ALL=C TZ=UTC SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-1798588800}"
root=$(cd -- "$(dirname -- "$0")/../.." && pwd -P)
out=$(realpath -m -- "${1:-$root/dist}")
mkdir -p "$out"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
dir="$tmp/drivedrop"
install -d "$dir/DEBIAN"
"$root/packaging/linux/stage.sh" "$dir"
cd "$dir"
cat usr/share/licenses/drivedrop/{NOTICE,LICENSE.fusepy,LICENSE} > usr/share/doc/drivedrop/copyright
find usr -type f -print0 | sort -z | xargs -0 md5sum > DEBIAN/md5sums
version='1.8.4-1'
cat > DEBIAN/control <<EOF
Package: drivedrop
Version: $version
Section: net
Priority: optional
Architecture: all
Maintainer: DriveDrop contributors <mn2703029@users.noreply.github.com>
Homepage: https://drivedropforlinux.com/
Installed-Size: $(du -sk --apparent-size usr | cut -f1)
Depends: python3 (>= 3.12), python3-gi, python3-requests, gir1.2-adw-1 (>= 1.5),
 gir1.2-gtk-4.0 (>= 4.12), gir1.2-rsvg-2.0, gir1.2-secret-1, python3-nautilus, nautilus,
 libfuse2t64, fuse3, systemd, libglib2.0-bin, xdg-utils, shared-mime-info,
 desktop-file-utils, hicolor-icon-theme, librsvg2-common, gnome-keyring
Description: Browse and sync Google Drive in GNOME Files
 Open files on demand and sync edits using the GNOME desktop session.
 Requires a Secret Service keyring, a systemd user session and FUSE.
 Connect your Google account in your default browser.
EOF
dpkg-deb --root-owner-group -Zxz -z6 --build "$dir" "$out/drivedrop_${version}_all.deb"
