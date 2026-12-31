# Changes

## 1.8.4-1 · release candidate

- Include file and folder types in mounted directory listings so GNOME can process nonempty folders when moving them to Trash.
- Install the SVG bindings needed to launch the desktop app on Ubuntu and Debian. Test the actual folder icon renderer from a clean profile.
- Recheck the original folder, filename and file identity before sending edits and after renewing access. Pause for review if the location changed.
- Stop a pending write or upload chunk if DriveDrop detects a pause or a change of account, grant or sync root.
- Ignore unrelated login entries in .netrc during Google sign-in and renewal. Restrict the default permissions of new local state files.

## 1.8.3-1 · release candidate

- Connect a new account from the welcome screen in the preconfigured Fedora, Ubuntu, Debian and Arch packages. Sign in through your browser without importing a Google setup file.
- Preserve existing sign-in methods on upgrade. Switching to a new connection requires disconnecting the current one.
- Supply the Desktop app registration at package build time. Keep the source archive and PKGBUILD free of registration files.

## 1.8.2 · private demo candidate

- Build 3 fixes first-attempt renames after upload when only file metadata changes. Verify an uncertain rename by checking the same Google Drive file, and preserve both local and remote edits on conflict.
- Build 2 allows files to stay in the demo folder between takes. Reconnecting the same account resumes the existing history without an extra dialog.

- Upload visible .bak files and six-character extensions such as .sqlite in online folders. Keep atomic saves linked to the existing file.
- Recover earlier stranded uploads locally when the original Drive folder ID is unavailable.
- Use the DriveDrop Desktop OAuth client for fresh connections. Keep the registration out of builds. Preserve existing connections.
- Run a separate recording profile with its own mount, state, downloads, application ID and temporary service.

## 1.8.1 · test candidate

- Remember the Drive ID of a new upload across interrupted replies and subsequent edits. Preserve the local copy if a remote change makes retrying unsafe.
- Keep tracked items linked to their original destinations during layout upgrades. Honor remote renames and Trash actions. Pause when a replacement has different contents.
- Explain file access, background sync, local storage and Trash before continuing to publisher sign-in. Include only the public Desktop client ID in configured RPMs.
- Add 19 regression tests. Publisher sign-in and renewal still need real Google testing.

## 1.8.0

- Show My Drive at the root of the full-access folder. Preserve earlier uploads in their original online folder during upgrade.
