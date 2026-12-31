# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
Name:           drivedrop
Version:        1.8.4
Release:        1
Summary:        Share a local folder between computers through Google Drive
License:        GPL-3.0-or-later
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch
BuildRequires:  desktop-file-utils
BuildRequires:  tar
BuildRequires:  gzip
BuildRequires:  python3
Requires:       python3 >= 3.11
Requires:       python3-gobject
Requires:       python3-requests
Requires:       gtk4
Requires:       libadwaita >= 1.5
Requires:       libsecret
Requires:       (oo7-daemon or gnome-keyring)
Requires:       systemd
Requires:       xdg-utils
Requires:       shared-mime-info
Requires:       desktop-file-utils
Requires:       librsvg2
Requires:       fuse
Requires:       python3-fusepy
Requires:       nautilus-python

%description
DriveDrop shows Google Drive files in GNOME Files, downloads on demand
and synchronizes edits to the same cloud file. It runs as your regular desktop user and saves your
Google credentials in the desktop keyring.

%prep
%setup -q -c -T
tar -xzf "%{SOURCE0}" --strip-components=1

%install
install -d "%{buildroot}%{_datadir}/drivedrop/drivedrop" "%{buildroot}%{_bindir}"
install -pm 0644 drivedrop/*.py "%{buildroot}%{_datadir}/drivedrop/drivedrop/"
/usr/bin/python3 -IB packaging/prepare-client.py "%{buildroot}%{_datadir}/drivedrop"
install -pm 0644 __main__.py "%{buildroot}%{_datadir}/drivedrop/"
install -Dpm 0644 org.drivedrop.DriveDrop.desktop \
    "%{buildroot}%{_datadir}/applications/org.drivedrop.DriveDrop.desktop"
install -Dpm 0644 nautilus/DriveDrop.py "%{buildroot}%{_datadir}/nautilus-python/extensions/DriveDrop.py"
install -d "%{buildroot}%{_datadir}/icons/hicolor/scalable/emblems"
install -pm 0644 nautilus/emblem-drivedrop-*.svg "%{buildroot}%{_datadir}/icons/hicolor/scalable/emblems/"
install -Dpm 0644 org.drivedrop.DriveDrop.svg \
    "%{buildroot}%{_datadir}/icons/hicolor/scalable/apps/org.drivedrop.DriveDrop.svg"
install -Dpm 0644 drivedrop.service "%{buildroot}%{_prefix}/lib/systemd/user/drivedrop.service"
install -d "%{buildroot}%{_datadir}/licenses/drivedrop" "%{buildroot}%{_datadir}/doc/drivedrop"
install -pm 0644 LICENSE NOTICE "%{buildroot}%{_datadir}/licenses/drivedrop/"
install -pm 0644 README.md MAINTAINERS.md PRIVACY.md LINUX.md "%{buildroot}%{_datadir}/doc/drivedrop/"
cat > "%{buildroot}%{_bindir}/drivedrop" <<'LAUNCHER'
#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
exec /usr/bin/python3 -B -Es /usr/share/drivedrop "$@"
LAUNCHER
chmod 0755 "%{buildroot}%{_bindir}/drivedrop"

%check
desktop-file-validate "%{buildroot}%{_datadir}/applications/"*.desktop

%files
%license %{_datadir}/licenses/drivedrop
%doc %{_datadir}/doc/drivedrop
%{_bindir}/drivedrop
%{_prefix}/lib/systemd/user/drivedrop.service
%{_datadir}/drivedrop
%{_datadir}/applications/org.drivedrop.DriveDrop.desktop
%{_datadir}/nautilus-python/extensions/DriveDrop.py
%{_datadir}/icons/hicolor/scalable/emblems/emblem-drivedrop-*.svg
%{_datadir}/icons/hicolor/scalable/apps/org.drivedrop.DriveDrop.svg

%changelog
* Thu Dec 31 2026 DriveDrop contributors - 1.8.4-1
- Recheck the original path and identity on edits and authorization retries
- Isolate OAuth exchanges from unrelated login settings

* Thu Dec 31 2026 DriveDrop contributors - 1.8.3-1
- Connect directly with Google from a new desktop installation

* Thu Dec 31 2026 DriveDrop contributors - 1.8.2-3
- Verify unchanged files during renames and reconcile lost rename replies

* Thu Dec 31 2026 DriveDrop contributors - 1.8.2-2
- Reuse an existing demo folder on reconnect to the same Google Drive

* Wed Dec 30 2026 DriveDrop contributors - 1.8.2-1
- Queue visible drops in online folders and recover earlier stranded files locally
- Connect through the DriveDrop Desktop app with private maintainer setup
- Support an isolated rehearsal session without switching an existing account

* Tue Dec 29 2026 DriveDrop contributors - 1.8.1-1
- Protect uploads after a lost response and earlier files during upgrades
- Show account and file access information before publisher authorization
- Include only the public desktop client ID in configured packages

* Tue Dec 29 2026 DriveDrop contributors - 1.8.0-1
- Map full-access accounts directly to My Drive and retain earlier upload links
- Verify the Files mount before reporting readiness

* Tue Dec 29 2026 DriveDrop contributors - 1.7.0-1
- Create empty or nested folders and sync folder moves, renames and trash by ID
- Upload new files directly into writable online folders

* Tue Dec 29 2026 DriveDrop contributors - 1.6.0-1
- Sync file moves, renames and recoverable trash by Drive ID in GNOME Files
- Follow remote location changes and protect unsaved edits and local copies

* Tue Dec 29 2026 DriveDrop contributors - 1.5.0-1
- Edit ordinary files in Files and sync content to the same Google Drive ID
- Refresh tracked files and stop when both copies have changed

* Tue Dec 29 2026 DriveDrop contributors - 1.4.0-1
- Show Google Drive files in the home directory through an on-demand FUSE mount
- Add GNOME Files emblems for online, downloaded and verified files

* Tue Dec 29 2026 DriveDrop contributors - 1.3.0-1
- Browse Google Drive folders and download on double-click
- Show verified and downloaded badges and add a shortcut in the local folder

* Tue Dec 29 2026 DriveDrop contributors - 1.2.0-1
- Release under GPL-3.0-or-later and retain prior MIT notice
- Include privacy and maintainer guides and make rclone optional

* Tue Dec 29 2026 DriveDrop contributors - 1.1.0-1
- Use Fedora rclone for browser sign-in and automatic account setup

* Tue Dec 29 2026 DriveDrop contributors - 1.0.0-1
- Initial release
