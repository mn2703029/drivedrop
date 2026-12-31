# DriveDrop 1.8.4 for maintainers

The preconfigured RPM, DEB and Arch packages open Google sign-in without a setup file from the user. See [Install DriveDrop](LINUX.md) for end-user instructions. This release candidate is for local review. Keep the packages private until the registration, distribution and Google review requirements are settled.

## What goes into a package

At build time the packager reads the Google Desktop app registration from the absolute path in `DRIVEDROP_DESKTOP_FILE`. It puts only the app registration fields in `/usr/share/drivedrop/desktop-client`, a read-only file in the installed package. Anyone who receives a package can read its Desktop client ID and the field Google calls the client secret. Treat that information as recoverable. These fields identify the desktop application. Users grant access to their own Drive separately in Google's browser flow.

Keep the original Desktop registration outside the checkout, synced folders, logs and screenshots. Never include web app secrets, service account keys, personal sign-ins or user tokens. Keep generated packages out of source control. The source archive and PKGBUILD contain no registration. Only build a configured package if you are authorized to distribute the app identity.

The build checks the expected DriveDrop project and pins the exact public Desktop client ID. If the client ID changes, verify the new ID in Google Cloud and update `RELEASE_CLIENT_SHA256` in `packaging/prepare-client.py` to the SHA-256 digest of the ID without a trailing newline. Check the review video and reconnect behavior after changes. A different client ID may require users to authorize again.

## Source archive and offline tests

Run these commands as a regular user from the source checkout. Neither requires a Google registration. The tests use fake Drive accounts and local callback requests. Install the Python and desktop dependencies for the target system first.

```sh
out="$PWD/dist"
packaging/linux/build-source.sh "$out"
PYTHONPATH="$PWD/packaging/linux/vendor" python3 -B -s -m unittest discover
```

The build writes `drivedrop-1.8.4.tar.gz` and its matching `PKGBUILD`. The source includes the tests, the GPL license, the earlier MIT notice and the ISC notice for fusepy. DEB and Arch packages install a private copy of fusepy under `/usr/share/drivedrop`. Fedora uses the system package.

## Independent builds

You can review, test and redistribute the source without a Google registration. To build your own Google-connected fork, register your own Desktop app. Search for `drivedrop-519314` and `218985830250` in `drivedrop/personal.py`, `drivedrop/provision.py`, `packaging/prepare-client.py` and the test fixtures. Replace the project ID, project number and the pinned client ID digest with the values for your registration. Use synthetic client fields for tests. Keep the registration outside the checkout. The hash pin is checked when packaging, so running an independent build never requires the original publisher to share the registration file.

For a fork, also choose a distinct application identity, desktop integration and test profile so you cannot overwrite an existing installation. Review your privacy disclosures and Google's requirements before distributing a configured build.

## Build configured installers

In a trusted build environment, set `DRIVEDROP_DESKTOP_FILE` to the absolute path to the original Google **Desktop app** registration. Set it in your private build shell before running the commands below, for example `export DRIVEDROP_DESKTOP_FILE="$HOME/.config/your-app/desktop.json"`. The example path must point to your own registration. The file path is the only build input you should supply through this variable. Never paste the file contents into the shell. Run just the commands for your target platform from the checkout.

**Fedora** needs rpm-build, desktop-file-utils and the package's build dependencies.

```sh
packaging/build-rpm.sh "$PWD/dist"
```

**Debian and Ubuntu** need dpkg, Bash, standard GNU tools and desktop-file-utils. See `packaging/linux/build-deb.sh` for runtime dependencies.

```sh
packaging/linux/build-deb.sh "$PWD/dist"
```

**Arch** needs base-devel. Review the PKGBUILD and keep it with the source archive created above. Run makepkg as a regular user. Review any request to install dependencies.

```sh
cd dist
makepkg --syncdeps
```

Inspect the resulting packages and their checksums before use. Keep a matching copy of the source available for recipients. Build tools do not grant Google verification or publish the packages.

## Check a clean installation

Use a fresh Linux desktop account with an unlocked keyring. Install one configured package. Start DriveDrop without running any setup command. Choose **Connect Google Drive**, review the disclosure and choose **Continue to Google**. Check that the browser shows the intended app and client ID. Use a Google account containing only sample data. Verify the steps in [Check your installation](LINUX.md#check-your-installation-with-sample-files), then disconnect and reconnect. Repeat on each target desktop before claiming support.

New connections request only `https://www.googleapis.com/auth/drive`. Browser sign-in uses a temporary IPv4 loopback listener, a random state value and S256 PKCE. Token exchange and renewal use fixed Google endpoints. The desktop keyring stores refresh credentials. Local account settings contain no user access or refresh token. Existing accounts retain their sign-in method until disconnect.

## Separate rehearsal

Run `drivedrop --rehearsal` to use a separate application ID, settings, keyring entry, downloads and temporary service. It uses `~/DriveDrop Demo`. The normal Files extension watches only `~/DriveDrop`. Changes to Google Drive are real. Use an account with sample data and review existing demo files before connecting. Reconnecting with the same account resumes sync history and can upload files added while disconnected.

The rehearsal service is `drivedrop-rehearsal.service`. After logout use **Sync Now** to start sharing again. Choose **Disconnect** to stop sharing and remove the demo keyring entry. See [Privacy](PRIVACY.md) for local copies.

## Private development setup

Maintainers running unconfigured source can use the private setup fallback. Run `/usr/bin/python3 -B -Es . --setup-google` and select the authorized Desktop registration. For the isolated profile put `--rehearsal` before `--setup-google`. This creates a private, per-user registration file. Disconnecting leaves that file in place. This step is unnecessary for preconfigured installations.
