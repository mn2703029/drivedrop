#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Stage only the reviewed application files. Stage the Desktop app identity separately.
set -euo pipefail
umask 022
root=$(cd -- "$(dirname -- "$0")/../.." && pwd -P)
dest=$(realpath -e -- "${1:?Supply a new staging directory}")
[[ -d "$dest" && "$dest" != / && ! -e "$dest/usr" && ! -L "$dest/usr" ]] || exit 1
cd "$root"
lib="$dest/usr/share/drivedrop"
docs="$dest/usr/share/doc/drivedrop"
license="$dest/usr/share/licenses/drivedrop"
icons="$dest/usr/share/icons/hicolor/scalable"
install -d "$dest/usr/bin" "$lib/drivedrop" "$docs" "$license" "$icons"/{apps,emblems}
install -m 644 drivedrop/{__init__,auth,cloud,drive,helper,personal,profile,provision,runtime,sync,ui}.py \
    drivedrop/{backing,browser,changes,edits,filesystem,folder,folders,layout,marker,native,staging}.py "$lib/drivedrop/"
/usr/bin/python3 -IB packaging/prepare-client.py "$lib"
install -m 644 __main__.py packaging/linux/vendor/fuse.py "$lib/"
install -Dm 644 drivedrop.service "$dest/usr/lib/systemd/user/drivedrop.service"
install -Dm 644 org.drivedrop.DriveDrop.desktop "$dest/usr/share/applications/org.drivedrop.DriveDrop.desktop"
install -Dm 644 nautilus/DriveDrop.py "$dest/usr/share/nautilus-python/extensions/DriveDrop.py"
install -m 644 nautilus/emblem-drivedrop-{cloud,downloaded,synced}.svg "$icons/emblems/"
install -m 644 org.drivedrop.DriveDrop.svg "$icons/apps/"
install -m 644 LICENSE NOTICE packaging/linux/vendor/LICENSE.fusepy "$license/"
install -m 644 README.md MAINTAINERS.md PRIVACY.md LINUX.md "$docs/"
cat > "$dest/usr/bin/drivedrop" <<'LAUNCHER'
#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
exec /usr/bin/python3 -B -Es /usr/share/drivedrop "$@"
LAUNCHER
chmod 0755 "$dest/usr/bin/drivedrop"
desktop-file-validate "$dest/usr/share/applications/org.drivedrop.DriveDrop.desktop"
