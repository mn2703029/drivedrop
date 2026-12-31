<p align="center"><img src="../org.drivedrop.DriveDrop.svg" width="104" alt=""></p>
<h1 align="center">DriveDrop for Linux</h1>
<p align="center">Open Google Drive files in GNOME Files. Download on demand, edit in your favorite app and save back to the original.</p>
<p align="center"><a href="https://drivedropforlinux.com/">Website</a> · <a href="../README.md">User guide</a> · <a href="../PRIVACY.md">Privacy</a> · <a href="../CONTRIBUTING.md">Contribute</a> · <a href="../SECURITY.md">Security</a></p>

**1.8.4 release candidate** · Fedora, Ubuntu 24.04, Debian 13 and Arch Linux with GNOME · GPL v3 or later

Google is reviewing the app’s access to Drive. Public installers are on hold. This repository contains the source code and tests. You can run the tests without a Google account.

<p align="center"><img src="../docs/dashboard.png" width="378" alt="DriveDrop shows an up-to-date folder and recent transfers for a sample account"></p>

**Ubuntu 26.04** is on hold while we investigate a failure when moving a nonempty folder to Trash. See [compatibility notes](../LINUX.md#ubuntu-and-debian-with-gnome).

## One folder for My Drive

After signing in, open **Home → DriveDrop** to see your existing files. Opening an ordinary file downloads it. Saving edits updates the same file on Google Drive. Copy a new file into the folder to upload it. Wait for the green check before working on another computer.

Moves, renames and Trash affect the originals in Drive, including the contents of a folder. Use **Copy** to keep a cloud original when taking a file out of DriveDrop. Keep an independent backup. Google documents open as read-only exports. Edit those originals in your browser.

## Why full Drive access?

DriveDrop needs access to existing files you created elsewhere, including files you have never opened in the app. The desktop client talks directly to Google. There is no DriveDrop sync server. The desktop keyring stores sign-in information. Downloaded contents and local history can remain on your computer after disconnecting. See [permissions, storage and removal](../PRIVACY.md).

## Try the source

The [contributor guide](../CONTRIBUTING.md) lists dependencies and test commands. Run `make test` for the offline suite and `make source` for the source archive. Google app credentials and preconfigured installers are excluded. See the [packaging guide](../MAINTAINERS.md) for independent builds.

[Changes](../CHANGELOG.md) · [License](../LICENSE) · [Third-party notices](../NOTICE)

DriveDrop is an independent project. All features are free. If you find it useful, you can [support development on Ko-fi](https://ko-fi.com/drivedropforlinux).
