# How DriveDrop 1.8.4 handles your data

DriveDrop runs on your computer. It has no developer-operated account server, analytics or telemetry. Your browser handles sign-in. Enter your Google password only on Google’s own site.

DriveDrop uses Google Workspace data only for the file access and sync features described here. Its use and transfer of that information will follow the [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy), including its Limited Use requirements. DriveDrop does not sell this data, use it for advertising or train AI models on it.

## What DriveDrop reads and transfers

DriveDrop checks your email and Drive account identifier. It sends files and metadata directly to Google over HTTPS.

With **full Drive access**, `~/DriveDrop` opens My Drive directly. Files and folders created at the top level upload to the top of My Drive. Items added inside a writable online folder go there, including empty folders. Connecting creates no separate DriveDrop folder online.

The upgrade groups earlier local uploads under `~/DriveDrop/DriveDrop` to match **My Drive → DriveDrop**. It preserves the original Drive IDs without moving, duplicating or deleting cloud items. Queued changes keep their original destination when DriveDrop can verify it. DriveDrop never redirects them to the top of My Drive. If you have earlier local uploads and the old folder moved or went to Trash, [restore the original before retrying](README.md#where-to-find-earlier-uploads).

After every computer upgrades and finishes syncing, the old DriveDrop folder behaves like any other online folder. Check sharing settings before moving items out of it. Trashing the folder also affects all its contents.

Opening an editable file in Files or the built-in viewer links its local copy to the original on Drive. This includes documents shared with you. **Saving a linked copy updates the original for everyone who has access.** Local uploads are linked too. DriveDrop refreshes unchanged local copies when the original changes. See [how to handle conflicting edits](README.md#if-both-copies-changed).

**Moving, renaming or trashing a file or folder in the active DriveDrop view affects the original online, including a folder’s contents.** DriveDrop verifies the original Drive ID and checks Google’s permissions. Moves stay within one drive. Check the destination before creating or moving items. People with access to a shared folder may gain access to the items inside it through [Google’s inherited permissions](https://developers.google.com/workspace/drive/api/guides/manage-sharing).

**Move to Trash** in Files normally sends a folder to Google Drive Trash as one item. Recursive deletion can trash the contents separately. DriveDrop never requests permanent deletion. Google normally removes trashed items after 30 days. [Google’s recovery instructions](https://support.google.com/drive/answer/1716222?hl=en)

Work inside the active DriveDrop view. Removing local copies in `~/Downloads/DriveDrop` or while sharing is paused or unmounted never triggers an online deletion.

With **limited access**, DriveDrop still uses an app-specific folder in My Drive. Only marked files and their containing folders transfer. Empty folders do not transfer, edits upload as separate copies and deletions stay local.

## What other apps can access

For browsing connections, DriveDrop mounts a filesystem at `~/DriveDrop` for your desktop user. It shows My Drive, Shared with me and Shared drives alongside local files. Listing a folder requests names, identifiers, types, sizes, revisions and permissions. The Files extension reads a local status attribute to show icons. Neither operation needs file contents or thumbnails.

**Other apps running as you can read and change mounted files.** Preview, search and backup tools can trigger downloads or exports. DriveDrop tries to skip known thumbnailers and indexers. Apps that edit, move or remove files in the active mount can also change or trash the originals on Drive. Check which folders other apps scan or clean up. Pause sharing or disconnect to remove the online view.

Google’s [privacy policy](https://policies.google.com/privacy), storage limits and sharing settings apply. DriveDrop adds no end-to-end encryption. The local copies and history use your system’s storage protection. Use encrypted storage to keep them private at rest.

## Sign-in choices

New connections in the preconfigured packages use DriveDrop’s Desktop app registration and request full Google Drive access. DriveDrop opens your browser and receives the result through a temporary connection on this computer. Existing accounts keep their original sign-in method until you disconnect.

The installer includes the Desktop app registration at `/usr/share/drivedrop/desktop-client`. Anyone with the package can read its app credentials. These identify DriveDrop to Google. They contain no personal login or user tokens. Each person authorizes access to their own files in the browser.

- **Google Cloud CLI** asks for identity, full Drive access and broad Cloud permissions, including Cloud Platform, Compute, App Engine and Cloud SQL. These exceed DriveDrop’s needs. DriveDrop isolates its profile from your usual CLI configuration and disables usage reporting and update checks. See [Google’s Drive access instructions](https://docs.cloud.google.com/sdk/docs/authenticate#add_google_drive_to_your_scope).
- **DriveDrop’s Google sign-in** requests full Drive access (`drive`) to browse, create, edit, move, rename and trash files and folders. Older connections with `drive.readonly` and `drive.file` keep their permissions until you sign in again. [Google’s Drive permissions](https://developers.google.com/workspace/drive/api/guides/api-specific-auth)
- **Limited Personal setup** uses your Desktop client with `drive.file` only. Both Desktop sign-in methods use a temporary callback on this computer.
- **rclone** uses its shared Google application with `drive.file`. That grant can cover files created through other uses of rclone. DriveDrop selects only its own marked files.

With consent, DriveDrop can download and verify the Google CLI archive. The helper follows Google’s terms. After disconnecting, you can remove the app-installed helper at `$XDG_DATA_HOME/drivedrop/google-cloud-cli-596.0.2/`, normally under `~/.local/share/`. DriveDrop leaves system installations alone.

## What remains on this computer

- Only the optional maintainer setup writes a private copy of the Desktop app registration under `$XDG_CONFIG_HOME/drivedrop/google-desktop.json` (normally `~/.config/drivedrop/`). Disconnecting the account leaves this registration in place. Remove it separately if you no longer need it.
- Files rescued from older incomplete uploads are stored under the per-account `Recovered` folder in Downloads. They are not automatically sent to Google.
- The optional rehearsal uses `~/DriveDrop Demo`, `~/Downloads/DriveDrop Demo` and `drivedrop-rehearsal` under both the state and configuration directories. Its service stops on logout. The demo keeps the last sync journal filename in its state directory after disconnecting so that existing files stay associated with the same account. Its changes to Google Drive are real.

- Your desktop keyring stores sign-in details, including the credentials needed to renew access. Older Google Cloud CLI connections keep a private CLI profile in the keyring. DriveDrop removes temporary helper configurations from your private session directory after use. A crash may leave them there until logout.
- `~/DriveDrop` holds local uploads and automatic copies for limited connections. Online items appear alongside these files without a full local mirror.
- `~/Downloads/DriveDrop/Account …/` holds downloads and exports. Edits to copies linked through DriveDrop 1.5 or later sync back to Drive. Google document exports stay separate.
- `~/Downloads/DriveDrop/Account …/Folders/` stores local copies of folders moved from the local upload area to online folders. Leave this cache in place.
- `~/Downloads/DriveDrop/Account …/Removed/` keeps verified local copies of files and folders trashed here or on another computer. These copies can remain after Google empties its Trash. DriveDrop never clears this folder automatically.
- `$XDG_STATE_HOME/drivedrop/`, usually `~/.local/state/drivedrop/`, holds settings, account details, file names and paths, Drive file and folder IDs, pending changes, checksums, revisions and transfer history. Transfers can use temporary local copies.

**Disconnect** stops sharing and clears the current keyring entry, active settings and recent status. Local files, downloads and transfer history remain. To erase the history, remove the state directory after disconnecting. Doing so loses links to original files and can cause repeat transfers.

To withdraw Google authorization, review your [Google account connections](https://myaccount.google.com/connections). Revoking access for rclone or Google Cloud CLI may affect other computers or tools.
