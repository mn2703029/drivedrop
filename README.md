# DriveDrop 1.8.4 for Linux

Open **Home → DriveDrop** in GNOME Files to browse My Drive. Open a file to download it. Save your edits to sync them back to Google Drive. Copy a file into `~/DriveDrop` and it appears at the top of My Drive on the web.

**Moving, renaming or trashing a synced folder affects the original on Google Drive and everything inside it.** Use **Copy** to take files out of DriveDrop and keep the originals.

## Get DriveDrop

The [project website](https://drivedropforlinux.com/) explains file status icons and account permissions. Public installers are on hold during Google's review of Drive access. The instructions below apply to a configured package. If you are reviewing source, you can run the [offline tests](MAINTAINERS.md#source-archive-and-offline-tests) without connecting an account.

### Fedora Workstation

Use sample files while testing. For Ubuntu, Debian or Arch, see [Linux installation](LINUX.md).

If you already use DriveDrop, read [Before upgrading](#before-upgrading) first. Open a terminal in the folder containing the RPM and run the following commands.

```sh
sudo dnf install ./drivedrop-1.8.4-1.noarch.rpm
systemctl --user daemon-reload
systemctl --user try-restart drivedrop.service
drivedrop
```

## Connect Google Drive

The preconfigured installers include DriveDrop’s Google sign-in. You only need your Google account.

1. Open DriveDrop from the applications menu if it isn’t already running. Choose **Connect Google Drive**.
2. Review how DriveDrop uses your files. Choose **Continue to Google** and sign in through your browser.
3. Return to DriveDrop. If `~/DriveDrop` already has files, check that you want them uploaded to the selected account before you confirm.
4. Choose **Open in Files**. The background service keeps syncing when you close the window.

## Before upgrading

Save and close open Drive files on each computer. Choose **Sync Now**, wait for uploads to finish and check the latest files on Google Drive. Keep a separate backup of anything still pending. Leave the original **My Drive → DriveDrop** folder in place until every computer is upgraded. Close the DriveDrop window before installing the new package.

- **Existing connection** — Your sign-in method stays the same until you disconnect. To test the new connection separately, follow the [rehearsal instructions](MAINTAINERS.md#separate-rehearsal).
- **Recovered files** — If an older version kept a visible file such as `notes.bak` or `report.sqlite` in a temporary area, look for **Recovered locally** in recent activity. Check `~/Downloads/DriveDrop/Account …/Recovered/` before copying files back into the correct destination. DriveDrop avoids guessing which folder should receive them.

## If your files or status icons are missing

Choose **Resume Sharing** if paused. If Files still shows only local uploads, wait for transfers to finish and run these commands. The last command should print `active`.

```sh
systemctl --user enable drivedrop.service
systemctl --user restart drivedrop.service
systemctl --user is-active drivedrop.service
```

Once transfers finish, restart Files to load the status icons. This closes all Files windows.

```sh
nautilus -q
gio open "$HOME/DriveDrop"
```

## Where to find earlier uploads

With full access, the upgrade groups earlier local uploads under `~/DriveDrop/DriveDrop` to match **My Drive → DriveDrop**. They stay linked to the same originals. The upgrade does not move, duplicate or delete cloud items.

| In Files with full access | On Google Drive |
| --- | --- |
| `~/DriveDrop/Projects` | My Drive → Projects |
| `~/DriveDrop/DriveDrop/Projects` | My Drive → DriveDrop → Projects |

**Pending uploads** keep their earlier destination when DriveDrop can verify it. DriveDrop never redirects them to the top of My Drive.

**If the upgrade stops**, check the original folder on the Drive website. If you have earlier local uploads and that folder moved, return it to the top of My Drive. If it’s in [Google Drive Trash](https://drive.google.com/drive/trash), restore it first. A new folder with the same name has a different ID. Choose **Sync Now** to retry.

Once **all computers have upgraded and finished syncing**, you can reorganize the inner DriveDrop folder like any other folder. Move selected items to **Home → DriveDrop** to put them at the top of My Drive. **Move to Trash** on the inner folder also trashes everything still inside it.

## Share a folder across computers

1. Connect each computer to the **same Google account with full access**.
2. Choose **Open in Files**. Inside **Home → DriveDrop**, create a folder and copy a test file into it. Check **Recent transfers**.
3. Open the same folder on the other computer. Edit the file and save in place.
4. Wait for the green check before switching computers. DriveDrop checks files in batches about every 30 seconds, even with the window closed. **Sync Now** starts a check sooner.

**Limited access** still uses a separate DriveDrop folder on Google Drive. Use the same limited sign-in method on each computer. Files and their containing folders transfer automatically. Edits create separate copies and deletions stay local.

## Create, move and rename folders

Use **Files → Home → DriveDrop** with full access, an internet connection and the online folders visible. Alongside My Drive contents, you’ll see **Shared with me** and **Shared drives**.

- **At the top level**, new files and folders go directly into **My Drive**. Empty folders sync too.
- **Inside a writable online folder**, create subfolders and add ordinary files directly. Check who has access before adding or moving anything into a [shared folder](https://developers.google.com/workspace/drive/api/guides/manage-sharing).
- **Before moving, renaming or trashing**, close open files and wait for uploads to finish. Move within the same drive, where Google allows it. Renaming or moving a folder keeps its Drive ID and all its contents.
- **Keep `~/DriveDrop` in place.** The top-level Drive views and shortcuts are protected. Work inside writable folders.
- Make changes in **Home → DriveDrop** while sharing is active. Avoid reorganizing local files while paused or working directly in the download cache. Later scans do not treat missing local files as requests to trash Drive items.

Other computers running 1.8 follow changes to verified copies without pending edits. To refresh a listing, wait about 20 seconds, then press **F5** or reopen the folder.

## Trash and restore

**Move to Trash** in GNOME Files normally sends the parent folder to Google Drive Trash in one step. A recursive deletion, including a permanent-delete prompt or `rm -r`, can trash each item separately. Moving items outside DriveDrop can also copy them and then trash the originals. DriveDrop never requests permanent deletion from Google.

To restore an item, open [Google Drive Trash](https://drive.google.com/drive/trash), right-click it and select **Restore**. If the contents went to Trash separately, restore those too. Google normally clears trashed items after 30 days. [Google’s recovery instructions](https://support.google.com/drive/answer/1716222?hl=en)

DriveDrop keeps verified local copies of trashed files and folders in `~/Downloads/DriveDrop/Account …/Removed/`, including changes received from another computer. This folder never empties automatically. Online-only items may have no local copy.

## Browse and edit files

Open a file in Files or choose **☰ → Use built-in viewer**. Listing folders loads names and details. Opening, previewing or copying a file may download it. Search and backup tools can trigger downloads too.

| Icon in Files | Meaning |
| --- | --- |
| Cloud | Online only |
| Blue down arrow | A downloaded copy exists |
| Green check | The local copy matches the last known Drive version |

Files controls icon placement. Online names may have a suffix to avoid collisions.

- **Ordinary files** such as text files and Office documents sync back to the original if you have edit access. Reopen a file through DriveDrop to refresh an unchanged local copy.
- **Downloaded copies** linked through DriveDrop 1.5 or later also sync saved edits. Removing a copy in `~/Downloads/DriveDrop` does not trash the original. DriveDrop uses `~/Downloads/DriveDrop/Account …/Folders/` for local folders moved into online folders. Leave that cache in place.
- **Google Docs, Sheets, Slides and Drawings** open as read-only DOCX, XLSX, PPTX and PDF exports. Edit Google documents in your browser. Use the website for unsupported items and exports above [Google’s 10 MB limit](https://developers.google.com/workspace/drive/api/reference/rest/v3/files/export).

## If both copies changed

DriveDrop keeps your local edits and shows **Needs attention** when it detects a conflict. It cannot merge changes. Nearly simultaneous saves may overwrite one another during an upload. Avoid editing a file on two computers at once.

1. Close the editor. Copy your local version outside `~/DriveDrop` and `~/Downloads/DriveDrop`, for example to Documents.
2. Compare it with the copy on the Drive website. Combine the changes manually and update the original online.
3. After checking your backup, remove the stale local download if necessary and reopen the file through DriveDrop. For a local upload, put an exact copy of the reconciled file back at its original path.

## Sign-in and permissions

| Connection | Google permissions | File behavior |
| --- | --- | --- |
| DriveDrop’s Google sign-in | Full Drive access on new sign-in | Browse and organize files and folders |
| Google Cloud CLI | Full Drive and broad Google Cloud access | Browse and organize files and folders |
| Limited Personal setup or rclone | Files authorized for that app | Automatic copies of DriveDrop files only |

The new Desktop connection uses only full Drive access. DriveDrop needs this permission to open and update items already on Drive. Other methods in this table apply to existing accounts.

## File safety and controls

- Keep separate backups. Any app that changes or removes items in the active folder can affect Google Drive.
- New uploads skip hidden files and folders, symbolic links, common temporary files and recognized Google setup filenames. Allow space for temporary copies.
- Close open Drive files before **Pause sharing** or **Disconnect**. Both remove the online view and keep local files. Resume sharing after a pause.
- Disconnect before removing the app with `sudo dnf remove drivedrop`. See [Privacy](PRIVACY.md) for sign-in details, downloads, history and helper removal.

If transfers stall, check the account, available space and desktop keyring. Check the worker with `systemctl --user status drivedrop.service`.

See [Maintainers](MAINTAINERS.md) for builds and publisher setup. DriveDrop is distributed under [GPL version 3 or later](LICENSE) without warranty. See [NOTICE](NOTICE).
