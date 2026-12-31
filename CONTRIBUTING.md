# Contributing to DriveDrop

Use made-up files and a disposable account for manual sync tests. Report ordinary issues with your distribution, desktop, DriveDrop version and a small example. For account access, privacy or data loss concerns, read [Security](SECURITY.md) first.

## Run the tests

Use a regular Linux desktop account. Install Python 3.12 or later, Make, Python GObject bindings, Requests, libsecret, GTK 4, libadwaita, librsvg introspection, the FUSE 2 library and desktop-file-utils. The source includes fusepy. On Ubuntu 24.04 and Debian 13, the packages for the offline tests are available with this command.

```sh
sudo apt install make python3 python3-gi python3-gi-cairo python3-requests gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-secret-1 gir1.2-rsvg-2.0 libfuse2t64 desktop-file-utils
```

From the repository root, run the following commands.

```sh
make test
make source
```

Tests use synthetic accounts, temporary folders and local browser callbacks. They require no Google credentials. Use a Linux environment that permits connections to localhost.

## Propose a change

1. Start a topic branch from main and add a regression test. If you add a file needed at runtime, for packaging or for tests, update the manifest in `packaging/source.sh`.
2. Check a fresh extraction of the source archive. For sync changes, include interruption, restart, duplicate prevention and lost replies. Confirm that an idle sync changes nothing.
3. Describe the intended result, tests and remaining risks in the pull request. Do not attach credentials, private screenshots, app registration files, packages or user data.

See the [maintainer guide](MAINTAINERS.md) before building installers. Contributions are accepted under [GNU GPL v3 or later](LICENSE). Preserve the [third-party notices](NOTICE).
