# Install DriveDrop 1.8.4 on Linux

DriveDrop integrates Google Drive with GNOME Files. These instructions cover configured review packages. Public downloads are on hold while Google reviews Drive access. Install only a package from a trusted source. Use an account with sample files while testing. Google may restrict sign-in until the app is approved.

**Moving, renaming or trashing files and folders changes the originals online and can affect other people.** Keep an independent backup. Before an upgrade, save your work, wait for transfers to finish, and read [Before upgrading](README.md#before-upgrading).

## Choose your installer

Open a terminal in the folder containing your installer. If you received a trusted checksum list, run `sha256sum --check --ignore-missing SHA256SUMS` and look for **OK** next to your package. Checksums detect corruption. They cannot establish the origin of an unsigned package.

### Fedora Workstation

```sh
sudo dnf install ./drivedrop-1.8.4-1.noarch.rpm
```

### Ubuntu and Debian with GNOME

The DEB targets Ubuntu 24.04 LTS and Debian 13.

**Ubuntu 26.04 is on hold.** In tests with GLib 2.88.0, moving a nonempty folder to Trash could cause the file operation to fail. Avoid this release on Ubuntu 26.04 until a fix is confirmed. Do not use permanent deletion as a workaround.

```sh
sudo apt update
sudo apt install ./drivedrop_1.8.4-1_all.deb
```

On Ubuntu, enable the Universe repository if needed. The package uses `libfuse2t64` alongside `fuse3`. Cancel if APT proposes removing desktop packages.

### Arch Linux with GNOME

On an up-to-date Arch desktop, run the following command. Choose GNOME Keyring if prompted for a Secret Service provider.

```sh
sudo pacman -U ./drivedrop-1.8.4-1-any.pkg.tar.zst
```

## Connect your account

Start DriveDrop as your regular desktop user. The following commands also refresh a running service after an upgrade.

```sh
systemctl --user daemon-reload
systemctl --user try-restart drivedrop.service
drivedrop
```

Choose **Connect Google Drive**. Read the permissions, choose **Continue to Google**, and sign in through your browser. The preconfigured packages already include the app registration. If you have files in `~/DriveDrop`, review them before allowing uploads. Existing connections keep their original sign-in method until you disconnect.

Click **Open in Files** to see My Drive in **Home → DriveDrop**. If icons are missing, finish any file transfers and sign out of your desktop session and back in to reload the Files extension.

## Check your installation with sample files

1. Wait for **Up to date**. Check that `systemctl --user is-active drivedrop.service` prints `active` and `findmnt -n -o FSTYPE -M "$HOME/DriveDrop"` prints `fuse.drivedrop`. If the mount is missing, stop the test. The folder may only show local uploads.
2. Make a disposable folder and text file on Google Drive. Open the file through Files. Save an edit, wait for the green check and verify the updated contents on the web.
3. Copy a second sample file into the folder in Files. Check that it appears online. Rename the sample and confirm the new name appears only once.
4. Restart the computer and check that DriveDrop reconnects. If you use another computer, connect it to the same account and check that the changes appear there.
5. Move and trash only the sample folder. Verify the changes online. Restore the sample from Google Drive Trash.

When reporting issues, include your distribution, desktop version and the steps that produced the problem. Keep account details, sign-in files, private links and filenames out of reports.

## Remove DriveDrop

Save open files and wait for uploads to finish. Choose **Disconnect**, close DriveDrop and confirm that the online view is gone. Then use the removal command for your distribution.

| Distribution | Command |
| --- | --- |
| Fedora | `sudo dnf remove drivedrop` |
| Ubuntu or Debian | `sudo apt remove drivedrop` |
| Arch | `sudo pacman -R drivedrop` |

Your local files and cache remain. Never clear out the folder while it is mounted. See [Privacy](PRIVACY.md) for local data and Google authorization removal.

For developer builds, see [Maintainers](MAINTAINERS.md). The source archive and PKGBUILD omit the Google Desktop app registration.
