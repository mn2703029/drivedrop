# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Google Drive v3 metadata, file transfers and checked updates to known file IDs."""

import hashlib
import mimetypes
import re
from collections.abc import Callable, Iterator
from typing import BinaryIO

import requests


FOLDER = "application/vnd.google-apps.folder"
_API = "https://www.googleapis.com/drive/v3"
_FILES = _API + "/files"
_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
_FIELDS = ("id,name,parents,mimeType,md5Checksum,size,appProperties,trashed,version,driveId,"
           "capabilities(canDownload,canEdit,canModifyContent,canRename,canTrash,"
           "canMoveItemWithinDrive,canAddChildren,canListChildren)")
_BROWSE_FIELDS = _FIELDS + ",modifiedTime,shortcutDetails"
_ROOT = "appProperties has { key='drivedrop' and value='root' }"
_ITEM = "appProperties has { key='drivedrop' and value='item' }"
_CHUNK = 8 * 1024 * 1024  # Non-final chunks must be multiples of 256 KiB.
_CONFLICT = "This file changed on Google Drive. Review the latest version before trying again."


class DriveError(RuntimeError):
    """Safe to display. Never forward response bodies or upload URLs."""


class ItemError(DriveError):
    """An unavailable item should not prevent transfers of unrelated files."""


class RevisionConflict(ItemError):
    """A precondition failed without applying the requested change."""


class _ExpiredToken(DriveError):
    """An update must check its preconditions again after refreshing."""


class _Unconfirmed(DriveError):
    """A write may have succeeded despite the missing response."""


class _IdConflict(ItemError):
    """A previous create with a pre-generated ID may have completed."""


def _json(response: requests.Response) -> dict:
    try:
        value = response.json()
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise DriveError("Google Drive returned an unreadable response.")
    return value


def _http_error(response: requests.Response) -> DriveError:
    code = response.status_code
    if code == 401:
        return _ExpiredToken("Google sign-in expired. Reconnect your account.")
    if code == 403:
        try:
            reason = response.json()["error"]["errors"][0]["reason"]
        except (ValueError, KeyError, IndexError, TypeError):
            reason = None
        if reason in ("accessNotConfigured", "serviceDisabled"):
            return DriveError("Drive access is disabled for this sign-in method. "
                              "For a personal app, enable Google Drive API for its project.")
        if reason in ("insufficientPermissions", "insufficientAuthenticationScopes"):
            return DriveError("Google did not grant Drive access. Review permissions when you sign in.")
        if reason == "storageQuotaExceeded":
            return ItemError("Google Drive is full. Free up storage and try again.")
        if reason == "exportSizeLimitExceeded":
            return ItemError("This export exceeds Google Drive’s 10 MB limit. Open it in your browser.")
        if reason in ("fileNotDownloadable", "cannotDownloadFile"):
            return ItemError("Google Drive does not allow this file to be downloaded.")
        if reason in ("rateLimitExceeded", "userRateLimitExceeded"):
            return DriveError("Google Drive is limiting requests. Try again later.")
        return ItemError("Google Drive denied access. Check the app's permissions.")
    if code == 404:
        return ItemError("The Google Drive item or upload session is unavailable.")
    if code == 409:
        return _IdConflict("Google Drive already has an item with that ID.")
    if code == 429 or code >= 500:
        error = _Unconfirmed if code >= 500 else DriveError
        return error(f"Google Drive is temporarily unavailable (HTTP {code}).")
    return ItemError(f"Google Drive refused the request (HTTP {code}).")


def _file_id(value: str) -> str:
    # IDs are used in both URL paths and the Drive query language.
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
        raise DriveError("Invalid Google Drive file ID.")
    return value


def _metadata(item: dict) -> dict:
    if not isinstance(item, dict) or not all(
        isinstance(item.get(key), str) and item[key] for key in ("id", "name", "mimeType")
    ):
        raise DriveError("Google Drive returned incomplete file details.")
    return item


def _if_match(item: dict) -> dict:
    if "etag" not in item:
        return {}
    tag = item["etag"]
    if not isinstance(tag, str) or not re.fullmatch(r'(?:W/)?"[!\x23-\x7e\x80-\xff]*"', tag):
        raise ItemError("Google Drive returned an invalid file revision.")
    return {"If-Match": tag}


def _parents(item: dict) -> tuple[str, ...]:
    parents = item.get("parents", [])
    if not isinstance(parents, list):
        raise ItemError("Could not verify the file's parent folder.")
    return tuple(sorted(_file_id(parent) for parent in parents))


def _can(item: dict, action: str) -> bool:
    caps = item.get("capabilities")
    return isinstance(caps, dict) and caps.get(action) is True


def _tag(item: dict) -> str | None:
    props = item.get("appProperties", {})
    if not isinstance(props, dict):
        raise ItemError("Could not verify this item's DriveDrop properties.")
    return props.get("drivedrop")


def _check_name(name: str) -> None:
    if (not isinstance(name, str) or not name.strip() or name in (".", "..")
            or "\0" in name or "/" in name):
        raise ItemError("Choose a valid file or folder name.")


def _media_type(name: str) -> str:
    guess = getattr(mimetypes, "guess_file_type", mimetypes.guess_type)  # Python < 3.13
    mime = guess(name)[0] or "application/octet-stream"
    if mime.startswith("application/vnd.google-apps."):
        return "application/octet-stream"  # Preserve the original file as bytes.
    return mime


def _root_id(items: list[dict]) -> str | None:
    roots = [item for item in items if _tag(item) == "root"]
    if len(roots) > 1:
        raise DriveError("Multiple DriveDrop folders found. Check Google Drive before continuing.")
    if not roots:
        return None
    if roots[0]["mimeType"] != FOLDER:
        raise DriveError("The DriveDrop folder on Google Drive is invalid.")
    return roots[0]["id"]


class Drive:
    def __init__(self, token: str, refresh: Callable[[], str]):
        self._token = token
        self._refresh = refresh
        self._my_root_id = None
        self.before_write: Callable[[], None] | None = None
        self._session = requests.Session()
        # Explicit OAuth headers take priority over any unrelated ~/.netrc credentials.
        self._session.auth = lambda prepared: prepared

    def close(self) -> None:
        self._session.close()

    def _request(self, method: str, url: str, *, headers=None, refresh=True,
                 **options) -> requests.Response:
        for attempt in range(2):
            # A session can outlive its profile, including between chunks or
            # across a token refresh. Check before each outgoing mutation.
            if method != "GET" and self.before_write is not None:
                self.before_write()
            try:
                response = self._session.request(
                    method, url, **options, allow_redirects=False, timeout=(10, 120),
                    headers={**(headers or {}), "Authorization": f"Bearer {self._token}"},
                )
            except requests.RequestException:
                raise _Unconfirmed("Could not reach Google Drive. Check your connection.") from None
            if response.status_code in (200, 201) or (
                method == "PUT" and response.status_code == 308
            ):
                return response
            with response:
                if method == "PATCH" and response.status_code == 412:
                    raise RevisionConflict(_CONFLICT)
                if method == "PATCH" and response.status_code == 409:
                    raise ItemError(_CONFLICT)
                if response.status_code != 401 or attempt or not refresh:
                    raise _http_error(response)
            self._token = self._refresh()

    def account(self) -> tuple[str, str]:
        data = _json(self._request(
            "GET", _API + "/about", params={"fields": "user(permissionId,emailAddress)"}
        ))
        user = data.get("user")
        if not isinstance(user, dict) or not user.get("permissionId") or not user.get("emailAddress"):
            raise DriveError("Google Drive did not identify the signed-in account.")
        return user["permissionId"], user["emailAddress"]

    def _pages(self, resource: str, params: dict) -> Iterator[dict]:
        """Read every page of a files.list or drives.list metadata query."""
        seen = set()
        while True:
            page = _json(self._request("GET", f"{_API}/{resource}", params=params))
            if page.get("incompleteSearch") or not isinstance(page.get(resource), list):
                raise DriveError("Google Drive returned an incomplete file list.")
            for item in page[resource]:
                if not isinstance(item, dict):
                    raise DriveError("Google Drive returned incomplete file details.")
                yield item
            token = page.get("nextPageToken")
            if not token:
                return
            if not isinstance(token, str) or token in seen:
                raise DriveError("Google Drive could not finish listing files.")
            seen.add(token)
            params = {**params, "pageToken": token}

    def browse(self, parent: str = "root", drive_id: str | None = None) -> list[dict]:
        """List immediate children, Shared with me, or shared drives. No file data."""
        if parent == "drives":
            entries = self._pages("drives", {
                "fields": "nextPageToken,drives(id,name,capabilities(canAddChildren,canListChildren))",
                "pageSize": 100,
            })
            return [_metadata({**entry, "mimeType": FOLDER, "driveId": entry.get("id")})
                    for entry in entries]

        location = "sharedWithMe" if parent == "shared" else f"'{_file_id(parent)}' in parents"
        return self._browse_files(location, drive_id)

    def named_children(self, parent: dict, name: str) -> list[dict]:
        """Find all exact-name siblings in one real folder, including untagged files."""
        if (not isinstance(parent, dict) or parent.get("mimeType", FOLDER) != FOLDER
                or parent.get("trashed")):
            raise ItemError("Choose an available Google Drive folder.")
        ident = _file_id(parent.get("id"))
        if ident in ("root", "shared", "drives"):
            raise ItemError("Use the actual Google Drive folder ID.")
        if not isinstance(name, str) or not name or "\0" in name:
            raise ItemError("Choose a valid file or folder name.")
        # Escape for Drive's query language. Requests handles URL encoding.
        quoted = name.replace("\\", "\\\\").replace("'", "\\'")
        location = f"'{ident}' in parents and name = '{quoted}'"
        drive_id = parent.get("driveId")
        matches = []
        for item in self._browse_files(location, drive_id):
            if item.get("trashed") or item["name"] != name:
                continue
            if ident not in _parents(item) or item.get("driveId") != drive_id:
                raise ItemError("Could not verify the destination folder's contents.")
            matches.append(item)
        return matches

    def _browse_files(self, location: str, drive_id: str | None) -> list[dict]:
        params = {
            "spaces": "drive", "q": f"{location} and trashed = false",
            "fields": f"nextPageToken,incompleteSearch,files({_BROWSE_FIELDS})",
            "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
            "pageSize": 1000,
        }
        if drive_id is not None:
            params.update(corpora="drive", driveId=_file_id(drive_id))
        return [_metadata(item) for item in self._pages("files", params)]

    def info(self, file_id: str) -> dict:
        """Fetch current metadata, including shortcut target and file permissions."""
        response = self._request(
            "GET", f"{_FILES}/{_file_id(file_id)}",
            params={"fields": _BROWSE_FIELDS, "supportsAllDrives": "true"},
        )
        item = _metadata(_json(response))
        if response.headers.get("ETag"):
            item["etag"] = response.headers["ETag"]
        return item

    def _my_root(self) -> dict:
        folder = self.info("root")
        ident = _file_id(folder["id"])
        if (folder["mimeType"] != FOLDER or folder.get("driveId") or folder.get("trashed")
                or _parents(folder) or ident in ("root", "shared", "drives")
                or self._my_root_id not in (None, ident)):
            raise ItemError("Could not verify the root of My Drive.")
        self._my_root_id = ident
        return folder

    def root_id(self) -> str:
        """The canonical ID of My Drive, distinct from the tagged DriveDrop folder."""
        return self._my_root_id or self._my_root()["id"]

    def _destination(self, parent: str | dict) -> dict:
        """Resolve a real folder without following a shortcut or a virtual view."""
        expected = _metadata(parent) if isinstance(parent, dict) else None
        ident = _file_id(expected["id"] if expected else parent)
        if ident in ("shared", "drives"):
            raise ItemError("Choose a destination folder on Google Drive.")
        folder = self._my_root() if ident == "root" else self.info(ident)
        if ((ident != "root" and folder["id"] != ident)
                or folder["mimeType"] != FOLDER or folder.get("trashed")):
            raise ItemError("The destination folder is unavailable.")
        if expected and (expected["mimeType"] != FOLDER or expected.get("trashed")
                         or expected["name"] != folder["name"]
                         or expected.get("driveId") != folder.get("driveId")
                         or _parents(expected) != _parents(folder)):
            raise ItemError("The destination folder changed. Refresh it before trying again.")
        return folder

    def _check_ancestry(self, source: str, folder: dict) -> None:
        """Require one unbroken chain to the root, excluding the source folder."""
        drive = folder.get("driveId")
        seen = {source}
        for _ in range(128):  # Drive permits up to 100 nested folders.
            ident = folder["id"]
            if ident in seen:
                raise ItemError("A folder cannot be moved into itself or its descendants.")
            seen.add(ident)
            parents = _parents(folder)
            if not parents:
                if ident == (drive or self.root_id()):
                    return
                break
            if len(parents) != 1:
                break
            if parents[0] in seen:
                raise ItemError("A folder cannot be moved into itself or its descendants.")
            folder = self._destination(parents[0])
            if folder.get("driveId") != drive:
                break
        raise ItemError("Could not verify the full destination folder path.")

    def relocate(self, item: dict, name: str, parent: str | None = None) -> dict:
        """Rename or move one file within its drive, preserving its identity and contents."""
        return self._change_item(item, name, parent, trash=False, directory=False)

    def trash(self, item: dict) -> dict:
        """Move one file to Google Drive trash. Never permanently delete it."""
        return self._change_item(item, _metadata(item)["name"], None, trash=True, directory=False)

    def relocate_folder(self, item: dict, name: str, parent: str | None = None, *,
                        allow_legacy_folder: bool = False) -> dict:
        """Move one folder. Only My Drive mode may move the former app folder."""
        return self._change_item(item, name, parent, trash=False, directory=True,
                                 allow_legacy_folder=allow_legacy_folder)

    def trash_folder(self, item: dict, *, allow_legacy_folder: bool = False) -> dict:
        """Trash one folder. Only My Drive mode may trash the former app folder."""
        return self._change_item(item, _metadata(item)["name"], None, trash=True, directory=True,
                                 allow_legacy_folder=allow_legacy_folder)

    def _change_item(self, item: dict, name: str, parent: str | None, *,
                     trash: bool, directory: bool, allow_legacy_folder: bool = False) -> dict:
        if not trash:
            _check_name(name)
        if parent is not None:
            _file_id(parent)
        ident = _file_id(_metadata(item)["id"])
        if (item["mimeType"] == FOLDER) != directory:
            raise ItemError("This item has the wrong file type.")
        if ident in ("root", "shared", "drives", self._my_root_id, item.get("driveId")):
            raise ItemError("A drive root cannot be moved or trashed.")
        kind = "folder" if directory else "file"
        if item.get("trashed"):
            raise ItemError(f"This {kind} is already in Google Drive trash.")
        original = _parents(item)
        version, digest = item.get("version"), item.get("md5Checksum")
        legacy = directory and _tag(item) == "root"
        if directory:
            if (len(original) != 1 or not version
                    or (legacy and (allow_legacy_folder is not True or ident == self.root_id()))):
                raise ItemError("Choose a folder other than a drive root or the DriveDrop root.")
            if parent == ident:
                raise ItemError("A folder cannot be moved into itself.")
        if not version and not (isinstance(digest, str) and re.fullmatch("[a-f0-9]{32}", digest)):
            raise ItemError("Could not verify the original file revision.")
        for attempt in range(2):
            params = {"fields": _BROWSE_FIELDS, "supportsAllDrives": "true"}
            body = {}
            expected = original
            # Check destination access afresh, even if the My Drive ID was cached.
            # Fetch the source last to minimize the time before the conditional PATCH.
            if parent is not None and original != (parent,):
                folder = self._destination(parent)
                if folder.get("driveId") != item.get("driveId"):
                    raise ItemError("Choose a folder in the same drive. Moving between drives can change ownership.")
                expected = (folder["id"],)
                if expected != original:
                    if len(original) != 1:
                        raise ItemError("Could not verify the file's original folder.")
                    if not _can(folder, "canAddChildren"):
                        raise ItemError("You cannot add files to this folder.")
                    if directory:
                        self._check_ancestry(ident, folder)
                    params.update(addParents=folder["id"], removeParents=original[0])
            current = self.info(ident)
            if directory and (_tag(current) == "root") != legacy:
                raise ItemError("The DriveDrop folder changed. Refresh before trying again.")
            if (any(current.get(k) != item.get(k) for k in ("id", "name", "mimeType", "driveId"))
                    or current.get("trashed") or _parents(current) != original
                    or (digest and current.get("md5Checksum") != digest)):
                raise ItemError(_CONFLICT)
            if version and current.get("version") != version:
                raise RevisionConflict(_CONFLICT)
            if expected != original and not _can(current, "canMoveItemWithinDrive"):
                raise ItemError(f"You cannot move this {kind} on Google Drive.")
            if name != current["name"]:
                if not _can(current, "canRename"):
                    raise ItemError(f"You cannot rename this {kind} on Google Drive.")
                body["name"] = name
            if trash:
                if not _can(current, "canTrash"):
                    raise ItemError(f"You cannot move this {kind} to Google Drive trash.")
                body["trashed"] = True
            if not body and expected == original:
                return current
            rename = not directory and not trash and parent is None and bool(digest)
            try:
                result = self._request(
                    "PATCH", f"{_FILES}/{ident}", refresh=False, params=params, json=body,
                    headers=_if_match(current) or _if_match(item),
                )
            except _ExpiredToken:
                if attempt:
                    raise
                self._token = self._refresh()
                continue
            except _Unconfirmed:
                if not rename:
                    raise
                # The reply can be lost after Google has renamed the file.
                # Check that exact ID once. Never replay an ambiguous write.
                saved = self.info(ident)
            else:
                saved = _metadata(_json(result))
                if rename and saved["id"] == ident and "md5Checksum" not in saved:
                    saved = self.info(ident)
            if (saved["id"] != ident or saved["name"] != name or _parents(saved) != expected
                    or saved.get("trashed") is not trash or saved["mimeType"] != item["mimeType"]
                    or saved.get("driveId") != item.get("driveId")
                    or (directory and _tag(saved) != _tag(current))
                    or (digest and saved.get("md5Checksum") != digest)
                    or (version and not saved.get("version"))):
                raise ItemError(f"Could not verify the change. Check the {kind} on Google Drive.")
            return saved

    def update(self, ident: str, stream: BinaryIO, size: int, mime: str,
               baseline: str, digest: str, expected: dict | None = None) -> dict:
        """Replace only an existing binary file's bytes from an immutable staged copy.

        Each attempt, including a later retry after a lost response, first checks
        the current file. Never replay a partially consumed request body.
        """
        ident = _file_id(ident)
        if (not isinstance(size, int) or size < 0 or
                not all(isinstance(value, str) and re.fullmatch("[a-fA-F0-9]{32}", value)
                        for value in (baseline, digest))):
            raise ItemError("Cannot verify this edit's size or checksum.")
        if (not isinstance(mime, str) or not re.fullmatch(r"[!-~]+/[!-~][ -~]*", mime)
                or mime.lower().startswith("application/vnd.google-apps.")):
            raise ItemError("Only ordinary files can be updated on Google Drive.")
        baseline, digest = baseline.lower(), digest.lower()

        def location(item):
            # The same ID and bytes can now belong to another (possibly shared)
            # parent. Preserve the worker's location across every token refresh.
            return (item["id"], item["mimeType"], item["name"], _parents(item),
                    item.get("driveId"), _tag(item))

        original = location(_metadata(expected)) if expected is not None else None
        for attempt in range(2):
            current = self.info(ident)
            if original is None:
                original = location(current)
            if current["id"] != ident or current["mimeType"] != mime or location(current) != original:
                raise ItemError(_CONFLICT)
            if current.get("trashed"):
                raise ItemError("This file is in Google Drive trash. Restore it before saving.")
            if current.get("trashed") is not False:
                raise ItemError("Cannot verify whether this file is in Google Drive trash.")
            if current.get("md5Checksum") == digest:
                if str(current.get("size")) != str(size):
                    raise ItemError("Could not verify the edited file's size on Google Drive.")
                return current
            if current.get("md5Checksum") != baseline:
                raise ItemError(_CONFLICT)
            caps = current.get("capabilities")
            if (not isinstance(caps, dict) or caps.get("canDownload") is False
                    or caps.get("canEdit") is not True
                    or caps.get("canModifyContent") is not True):
                raise ItemError("Google Drive does not allow you to edit this file.")
            headers = {"Content-Type": mime, "Content-Length": str(size), **_if_match(current)}
            try:
                if stream.seek(0, 2) != size:
                    raise ItemError("The staged edit changed size before upload.")
                stream.seek(0)
            except (AttributeError, OSError, ValueError):
                raise ItemError("Could not read the staged edit for upload.") from None
            try:
                result = self._request(
                    "PATCH", f"{_UPLOAD}/{ident}", refresh=False, headers=headers,
                    params={"uploadType": "media", "supportsAllDrives": "true",
                            "fields": _BROWSE_FIELDS},
                    data=stream if size else b"",
                )
            except _ExpiredToken:
                if attempt:
                    raise
                self._token = self._refresh()
                continue
            saved = _metadata(_json(result))
            if (location(saved) != original or saved.get("trashed") is not False or
                    saved.get("md5Checksum") != digest or str(saved.get("size")) != str(size)):
                raise ItemError("Could not verify the edited file on Google Drive.")
            return saved

    def _list(self, query: str) -> list[dict]:
        params = {
            "spaces": "drive", "q": f"trashed = false and ({query})",
            "fields": f"nextPageToken,incompleteSearch,files({_FIELDS})",
            "pageSize": 1000,
        }
        items = []
        for item in self._pages("files", params):
            tag = _metadata(item).get("appProperties")
            if not isinstance(tag, dict) or tag.get("drivedrop") not in ("root", "item"):
                raise DriveError("Google Drive returned an unexpected file.")
            items.append(item)
        return items

    def ensure_root(self) -> str:
        root = _root_id(self._list(_ROOT))
        if root:
            return root
        return self._folder("root", "DriveDrop", "root")["id"]

    def snapshot(self, root_id: str) -> list[dict]:
        items = self._list(f"{_ROOT} or {_ITEM}")
        if not root_id or _root_id(items) != root_id:
            raise DriveError("DriveDrop folder not found. Check the account and Google Drive trash.")
        return items

    def root_snapshot(self, root_id: str) -> list[dict]:
        """Check the active My Drive root, then fetch only app-tagged metadata.

        The root itself is implicit in sync.tree. Old DriveDrop folders are
        ordinary descendants, so neither their presence nor uniqueness matters.
        """
        if _file_id(root_id) in ("root", "shared", "drives") or self._my_root()["id"] != root_id:
            raise ItemError("Could not verify the connected My Drive root.")
        return [item for item in self._list(f"{_ROOT} or {_ITEM}")
                if item["id"] != root_id and not item.get("driveId") and not item.get("trashed")]

    def _folder(self, parent_id: str, name: str, marker: str) -> dict:
        data = {
            "name": name, "parents": [parent_id], "mimeType": FOLDER,
            "appProperties": {"drivedrop": marker},
        }
        return _metadata(_json(self._request("POST", _FILES, params={"fields": _FIELDS}, json=data)))

    def mkdir(self, parent_id: str, name: str) -> dict:
        return self._folder(parent_id, name, "item")

    def new_id(self) -> str:
        """Reserve an ID a caller can persist before creating a file or folder."""
        result = _json(self._request(
            "GET", f"{_FILES}/generateIds", params={"count": 1, "space": "drive", "type": "files"},
        ))
        ids = result.get("ids")
        if not isinstance(ids, list) or len(ids) != 1 or ids[0] in ("root", "shared", "drives"):
            raise DriveError("Google Drive could not reserve a new file ID.")
        return _file_id(ids[0])

    def create_folder(self, parent: str | dict, name: str, *, tagged: bool = False,
                      ident: str | None = None) -> dict:
        """Create one empty folder under a verified, writable parent."""
        return self._create(parent, name, None, 0, tagged, ident)

    def upload_to(self, parent: str | dict, name: str, stream: BinaryIO, size: int, *,
                  tagged: bool = False, ident: str | None = None) -> dict:
        """Create and verify one ordinary file under a writable Drive folder."""
        if not callable(getattr(stream, "read", None)) or not isinstance(size, int) or size < 0:
            raise ItemError("Choose a readable file with a known size.")
        return self._create(parent, name, stream, size, tagged, ident)

    def _create(self, parent, name, stream, size, tagged, ident):
        _check_name(name)
        if ident is not None:
            _file_id(ident)
            if ident in ("root", "shared", "drives"):
                raise ItemError("Use a reserved Google Drive file ID.")
        folder = self._destination(parent)
        if not _can(folder, "canAddChildren"):
            raise ItemError("You cannot add files to this folder.")
        ident = ident or self.new_id()
        if ident == folder["id"]:
            raise ItemError("The new file and its folder cannot have the same ID.")
        mime = FOLDER if stream is None else _media_type(name)
        body = {"id": ident, "name": name, "parents": [folder["id"]], "mimeType": mime}
        if tagged:
            body["appProperties"] = {"drivedrop": "item"}
        params = {"supportsAllDrives": "true", "fields": _BROWSE_FIELDS}
        headers = {}
        if stream is not None:
            params["uploadType"] = "resumable"
            headers = {"X-Upload-Content-Length": str(size), "X-Upload-Content-Type": mime}
        # Hash only bytes read from the stream, never replayed or pending chunks.
        digest = hashlib.md5(usedforsecurity=False)
        consumed = 0

        def read(count):
            nonlocal consumed
            data = stream.read(count)
            digest.update(data)
            consumed += len(data)
            return data

        try:
            for attempt in range(2):
                try:
                    start = self._request("POST", _FILES if stream is None else _UPLOAD,
                                          refresh=False, headers=headers, params=params, json=body)
                    break
                except _ExpiredToken:
                    if attempt:
                        raise
                    self._token = self._refresh()
                    if not _can(self._destination(folder), "canAddChildren"):
                        raise ItemError("You cannot add files to this folder.")
            if stream is None:
                saved = _metadata(_json(start))
            else:
                saved = self._upload_chunks(start, mime, read, size)
        except (_Unconfirmed, _IdConflict) as failure:
            # The server may have committed the create before losing its reply.
            # Never adopt a same-name sibling or issue another create with a new ID.
            try:
                saved = self.info(ident)
            except DriveError:
                raise failure from None
            # A retry with a previously committed ID can get 409 before byte one.
            while consumed < size:
                if not read(min(_CHUNK, size - consumed)):
                    raise ItemError("Could not verify the entire local file.")
        if (saved["id"] != ident or saved["name"] != name or saved["mimeType"] != mime
                or _parents(saved) != (folder["id"],) or saved.get("trashed") is not False
                or saved.get("driveId") != folder.get("driveId") or not saved.get("version")
                or _tag(saved) != ("item" if tagged else None)):
            raise ItemError("Could not verify the new item in its destination folder.")
        if stream is not None and (consumed != size or str(saved.get("size")) != str(size)
                                   or saved.get("md5Checksum") != digest.hexdigest()):
            raise ItemError("Could not verify the uploaded file's contents.")
        return saved

    def upload(self, parent_id: str, name: str, stream: BinaryIO, size: int) -> dict:
        """Create a file. Retain unacknowledged bytes if a chunk was only partly received."""
        if size < 0:
            raise DriveError("Cannot upload a file of unknown size.")
        mime = _media_type(name)
        start = self._request(
            "POST", _UPLOAD, params={"uploadType": "resumable", "fields": _FIELDS},
            headers={"X-Upload-Content-Length": str(size), "X-Upload-Content-Type": mime},
            json={"name": name, "parents": [parent_id], "mimeType": mime,
                  "appProperties": {"drivedrop": "item"}},
        )
        return self._upload_chunks(start, mime, stream.read, size)

    def _upload_chunks(self, start, mime: str, read: Callable[[int], bytes], size: int) -> dict:
        # Never forward an access token or file to a different origin or path.
        url = start.headers.get("Location", "")
        if not url.startswith(_UPLOAD + "?"):
            raise DriveError("Google Drive returned an invalid upload session.")

        offset = 0
        pending = b""
        while True:
            length = min(_CHUNK, size - offset)
            block = pending + read(length - len(pending))
            if len(block) != length:
                raise DriveError("The file changed during upload. Try again when it is ready.")
            end = offset + length
            headers = {"Content-Type": mime, "Content-Length": str(length)}
            if size:  # A zero-byte upload is one empty PUT without an invalid byte range.
                headers["Content-Range"] = f"bytes {offset}-{end - 1}/{size}"
            result = self._request("PUT", url, headers=headers, data=block)
            if result.status_code != 308:
                if end != size:
                    raise DriveError("Google Drive ended the upload early.")
                return _metadata(_json(result))
            match = re.fullmatch(r"bytes=0-([0-9]{1,20})", result.headers.get("Range", ""))
            received = int(match[1]) + 1 if match else 0
            if not offset < received <= end or received >= size:
                raise DriveError("Google Drive did not confirm upload progress. Try again.")
            pending = block[received - offset:]
            offset = received

    def _stream(self, url: str, params: dict, stream: BinaryIO) -> None:
        try:
            with self._request("GET", url, params=params, stream=True) as response:
                for block in response.iter_content(chunk_size=1024 * 1024):
                    stream.write(block)
        except requests.RequestException:
            raise DriveError("Download interrupted. Check your connection.") from None

    def download(self, file_id: str, stream: BinaryIO) -> None:
        self._stream(f"{_FILES}/{_file_id(file_id)}",
                     {"alt": "media", "supportsAllDrives": "true"}, stream)

    def export(self, file_id: str, mime: str, stream: BinaryIO) -> None:
        """Export a native Workspace document without changing its Drive representation."""
        self._stream(f"{_FILES}/{_file_id(file_id)}/export", {"mimeType": mime}, stream)
