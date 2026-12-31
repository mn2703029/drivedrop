# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline protocol tests. Block requests at the HTTP adapter before any I/O."""

import hashlib
import io
import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests

from drivedrop.drive import Drive, DriveError, FOLDER, ItemError, RevisionConflict
from drivedrop.sync import tree


UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
SESSION = UPLOAD + "?uploadType=resumable&upload_id=PRIVATE"
ROOT = {"id": "r", "name": "DriveDrop", "mimeType": FOLDER,
        "appProperties": {"drivedrop": "root"}, "parents": ["home"]}
SUBFOLDER = {**ROOT, "id": "sub", "name": "Project", "parents": ["r"],
             "appProperties": {"drivedrop": "item"}}
FILE = {**SUBFOLDER, "name": "☀.txt", "mimeType": "text/plain", "id": "file",
        "size": "6", "md5Checksum": "e80b5017098950fc58aad83c8c14978e"}
EDITABLE = {**FILE, "trashed": False, "driveId": "team",
            "capabilities": {"canDownload": True, "canEdit": True, "canModifyContent": True}}
CHANGES = b"changes\n"
SAVED = {**EDITABLE, "size": str(len(CHANGES)),
         "md5Checksum": hashlib.md5(CHANGES, usedforsecurity=False).hexdigest()}
MUTABLE = {**EDITABLE, "version": "11", "capabilities": {
    **EDITABLE["capabilities"], "canMoveItemWithinDrive": True, "canRename": True, "canTrash": True,
}}
PERSONAL = {k: v for k, v in MUTABLE.items() if k != "driveId"}
HOME = {"name": "My Drive", "id": "home", "mimeType": FOLDER, "trashed": False,
        "capabilities": {"canAddChildren": True}}
DESTINATION = {**HOME, "driveId": "team", "id": "archive", "name": "Archive"}
PROJECT = {**SUBFOLDER, "version": "11", "trashed": False, "capabilities": {
    "canMoveItemWithinDrive": True, "canRename": True, "canTrash": True, "canAddChildren": True,
}}
TEAM_ROOT = {**HOME, "driveId": "team", "id": "team", "name": "Team"}
ARCHIVE = {**DESTINATION, "parents": ["team"]}
PERMISSIONS = ("canDownload", "canEdit", "canModifyContent", "canRename", "canTrash",
               "canMoveItemWithinDrive", "canAddChildren", "canListChildren")


def reply(data=b"", code=200, **headers):
    response = requests.Response()
    response.url = "https://www.googleapis.com/drive/v3/files"
    response.request = requests.Request("GET", response.url).prepare()
    response.status_code = code
    response.headers.update(headers)
    response._content = data if isinstance(data, bytes) else json.dumps(data).encode()
    response._content_consumed = True
    return response


def query(request):
    return parse_qs(urlsplit(request.url).query)


class DriveTest(unittest.TestCase):
    def setUp(self):
        self.refresh = Mock(return_value="new")
        self.drive = Drive("old", self.refresh)
        self.addCleanup(self.drive.close)
        self.drive._session.trust_env = False
        adapter = patch("requests.adapters.HTTPAdapter.send")
        self.http = adapter.start()
        self.addCleanup(adapter.stop)

    @property
    def sent(self):
        return [call.args[0] for call in self.http.call_args_list]

    def test_stale_session_stops_before_edit_or_retry(self):
        self.drive.before_write = Mock(side_effect=DriveError("Paused"))
        self.http.side_effect = [reply(EDITABLE), reply(SAVED)]
        with self.assertRaisesRegex(DriveError, "Paused"):
            self.update(expected=EDITABLE)
        self.assertEqual([r.method for r in self.sent], ["GET"])

    def test_upload_rechecks_session_before_each_chunk_and_token_retry(self):
        self.drive.before_write = Mock(side_effect=[None, None, DriveError("Disconnected")])
        self.http.side_effect = [reply(Location=SESSION), reply(code=401), reply(FILE)]
        with self.assertRaisesRegex(DriveError, "Disconnected"):
            self.drive.upload("r", FILE["name"], io.BytesIO(b"abcdef"), 6)
        self.assertEqual([r.method for r in self.sent], ["POST", "PUT"])
        self.refresh.assert_called_once_with()

    def test_upload_stops_between_chunks_if_profile_changes(self):
        self.drive.before_write = Mock(side_effect=[None, None, DriveError("Different account")])
        self.http.side_effect = [reply(Location=SESSION), reply(code=308, Range="bytes=0-2"), reply(FILE)]
        with self.assertRaisesRegex(DriveError, "Different account"):
            self.drive.upload("r", FILE["name"], io.BytesIO(b"abcdef"), 6)
        self.assertEqual([r.method for r in self.sent], ["POST", "PUT"])

    def test_account_refresh(self):
        user = {"permissionId": "123", "emailAddress": "me@example.com"}
        self.http.side_effect = [reply(code=401), reply({"user": user})]
        self.assertEqual(self.drive.account(), ("123", "me@example.com"))
        self.refresh.assert_called_once_with()
        first, second = self.sent
        self.assertEqual(first.headers["Authorization"], "Bearer old")
        self.assertEqual(second.headers["Authorization"], "Bearer new")
        self.assertEqual(query(first)["fields"], ["user(permissionId,emailAddress)"])
        self.assertEqual(urlsplit(first.url).path, "/drive/v3/about")

    def test_errors_and_secrets(self):
        self.http.side_effect = [
            reply(code=401), reply({"details": "PRIVATE"}, code=401),
            requests.Timeout(SESSION), reply(b"PRIVATE", code=502),
            reply({"error": {"errors": [{"reason": "storageQuotaExceeded"}]}}, code=403),
            reply(b"PRIVATE"), reply({"user": {}}),
        ]
        for message in ("expired", "connection", "502", "full", "unreadable", "identify"):
            with self.assertRaisesRegex(DriveError, message) as error:
                self.drive.account()
            self.assertNotIn("PRIVATE", str(error.exception))
        self.refresh.assert_called_once_with()

    def test_create_folders(self):
        self.http.side_effect = [reply({"files": []}), reply(ROOT), reply(SUBFOLDER)]
        self.assertEqual(self.drive.ensure_root(), "r")
        self.assertEqual(self.drive.mkdir("r", "Project"), SUBFOLDER)
        lookup, top, child = self.sent
        self.assertEqual([req.method for req in self.sent], ["GET", "POST", "POST"])
        self.assertIn("value='root'", query(lookup)["q"][0])
        for req, folder, parents in ((top, ROOT, ["root"]), (child, SUBFOLDER, ["r"])):
            self.assertEqual(json.loads(req.body), {
                "name": folder["name"], "parents": parents, "mimeType": FOLDER,
                "appProperties": folder["appProperties"],
            })

    def test_snapshot_pagination(self):
        self.http.side_effect = [
            reply({"files": [ROOT]}),
            reply({"files": [], "nextPageToken": "a"}),
            reply({"files": [FILE], "nextPageToken": "b"}),
            reply({"files": [ROOT, SUBFOLDER]}),
        ]
        self.assertEqual(self.drive.ensure_root(), "r")
        self.assertEqual(self.drive.snapshot("r"), [FILE, ROOT, SUBFOLDER])
        _, start, second, last = self.sent
        q = query(start)["q"][0]
        self.assertIn("trashed = false", q)
        self.assertIn("value='item'", q)
        self.assertIn("value='root'", q)
        for field in ("driveId", "parents", "trashed", "version", *PERMISSIONS):
            self.assertIn(field, query(start)["fields"][0])
        self.assertEqual(query(second)["pageToken"], ["a"])
        self.assertEqual(query(last)["pageToken"], ["b"])

    def test_my_drive_snapshot_needs_no_app_root_and_never_creates_one(self):
        direct = {**FILE, "parents": ["home"]}
        self.http.side_effect = [reply(HOME), reply({"files": []}),
                                 reply(HOME), reply({"files": [direct]})]
        self.assertEqual(self.drive.root_snapshot("home"), [])
        self.assertEqual(self.drive.root_snapshot("home"), [direct])
        self.assertEqual(self.drive.root_id(), "home")
        self.assertEqual([urlsplit(req.url).path for req in self.sent],
                         ["/drive/v3/files/root", "/drive/v3/files"] * 2)
        self.assertTrue(all(req.method == "GET" for req in self.sent))
        for req in self.sent[1::2]:
            q = query(req)["q"][0]
            self.assertIn("trashed = false", q)
            self.assertIn("appProperties has { key='drivedrop' and value='root' } or "
                          "appProperties has { key='drivedrop' and value='item' }", q)
            self.assertNotIn("alt", query(req))

    def test_my_drive_snapshot_retains_legacy_folders_as_normal_tree_members(self):
        second = {**ROOT, "id": "second", "name": "Archives"}
        direct = {**FILE, "id": "top", "parents": ["home"]}
        nested = {**FILE, "parents": ["sub"]}
        self.http.side_effect = [
            reply(HOME), reply({"files": [ROOT, SUBFOLDER], "nextPageToken": "page2"}),
            reply({"files": [nested, second, direct, {**ROOT, "id": "home"},
                             {**ROOT, "id": "old", "trashed": True}, EDITABLE]}),
        ]
        items = self.drive.root_snapshot("home")
        self.assertEqual(items, [ROOT, SUBFOLDER, nested, second, direct])
        dirs, files, blocked = tree("home", items)
        self.assertEqual(dirs, {(): "home", ("DriveDrop",): "r", ("Archives",): "second",
                                ("DriveDrop", "Project"): "sub"})
        self.assertEqual(files, {("DriveDrop", "Project", FILE["name"]): [nested],
                                 (FILE["name"],): [direct]})
        self.assertEqual(blocked, 0)
        self.assertEqual(query(self.sent[-1])["pageToken"], ["page2"])
        self.assertEqual(query(self.sent[-1])["q"], query(self.sent[1])["q"])
        self.assertTrue(all(req.method == "GET" for req in self.sent))

    def test_my_drive_snapshot_verifies_root_again_and_refuses_untagged_results(self):
        for invalid in ["root", "shared", "drives", "../other", ""]:
            with self.subTest(invalid=invalid), self.assertRaises(DriveError):
                self.drive.root_snapshot(invalid)
        self.http.assert_not_called()
        self.http.side_effect = [reply(HOME), reply({**HOME, "id": "another"}),
                                 reply(HOME), reply(HOME), reply({"files": [HOME]})]
        self.assertEqual(self.drive.root_id(), "home")
        with self.assertRaises(DriveError):
            self.drive.root_snapshot("home")
        with self.assertRaises(DriveError):
            self.drive.root_snapshot("r")
        with self.assertRaisesRegex(DriveError, "unexpected file"):
            self.drive.root_snapshot("home")
        self.assertTrue(all(req.method == "GET" for req in self.sent))
        self.assertEqual(sum(urlsplit(req.url).path == "/drive/v3/files" for req in self.sent), 1)

    def test_browse_my_drive_metadata_only(self):
        ordinary = {"id": "f", "name": "Budget.pdf", "mimeType": "application/pdf",
                    "version": "23", "size": "10718", "modifiedTime": "2026-05-01T01:02:03Z",
                    "capabilities": {"canDownload": False}}
        self.http.side_effect = [
            reply({"files": [ordinary], "nextPageToken": "second"}),
            reply({"files": [], "nextPageToken": "last"}),
            reply({"files": [ROOT]}),
            reply({"files": [ROOT, ordinary]}),
        ]
        self.assertEqual(self.drive.browse(), [ordinary, ROOT])
        self.assertEqual(query(self.sent[1])["pageToken"], ["second"])
        self.assertEqual(query(self.sent[2])["pageToken"], ["last"])
        for req in self.sent:
            self.assertEqual(req.method, "GET")
            self.assertEqual(urlsplit(req.url).path, "/drive/v3/files")
            p = query(req)
            self.assertEqual(p["q"], ["'root' in parents and trashed = false"])
            self.assertNotIn("alt", p)
            self.assertIsNone(req.body)
            for field in ("id", "name", "mimeType", "size", "md5Checksum", "version",
                          "modifiedTime", "shortcutDetails", "trashed",
                          *PERMISSIONS,
                          "driveId", "appProperties", "nextPageToken", "incompleteSearch"):
                self.assertIn(field, p["fields"][0])
        # The automatic exchange must still reject untagged files.
        with self.assertRaisesRegex(DriveError, "unexpected file"):
            self.drive.snapshot("r")

    def test_browse_shared_and_folder(self):
        shortcut = {"id": "shortcut", "name": "Link", "mimeType": "application/vnd.google-apps.shortcut",
                    "shortcutDetails": {"targetId": "ab-1_2", "targetMimeType": FOLDER}}
        self.http.side_effect = [
            reply({"files": [shortcut]}), reply(shortcut), reply({"files": []}),
        ]
        self.assertEqual(self.drive.browse("shared"), [shortcut])
        self.assertEqual(self.drive.info("shortcut"), shortcut)
        self.assertEqual(self.drive.browse("ab-1_2"), [])
        shared, info, folder = self.sent
        self.assertEqual(query(shared)["q"], ["sharedWithMe and trashed = false"])
        self.assertEqual(query(folder)["q"], ["'ab-1_2' in parents and trashed = false"])
        self.assertEqual(urlsplit(info.url).path, "/drive/v3/files/shortcut")
        self.assertIn(query(info)["fields"][0], query(folder)["fields"][0])
        for req in self.sent:
            self.assertEqual(req.method, "GET")
            self.assertEqual(query(req)["supportsAllDrives"], ["true"])
            self.assertNotIn("alt", query(req))
        for req in (folder, shared):
            self.assertEqual(query(req)["includeItemsFromAllDrives"], ["true"])

    def test_browse_shared_drive_roots(self):
        drives = [{"id": "d1", "name": "Work"}, {"id": "d2", "name": "Work"}]
        child = {"id": "child", "name": "Plans", "mimeType": FOLDER, "driveId": "d2"}
        self.http.side_effect = [
            reply({"drives": [drives[0]], "nextPageToken": "next"}),
            reply({"drives": [drives[1]]}),
            reply({"files": [child]}),
        ]
        self.assertEqual(self.drive.browse("drives"),
                         [{**d, "driveId": d["id"], "mimeType": FOLDER} for d in drives])
        self.assertEqual(self.drive.browse("d2", drive_id="d2"), [child])
        first, second, listing = self.sent
        self.assertEqual(urlsplit(first.url).path, "/drive/v3/drives")
        self.assertEqual(query(first)["pageSize"], ["100"])
        self.assertIn("canAddChildren", query(first)["fields"][0])
        self.assertEqual(query(second)["pageToken"], ["next"])
        self.assertEqual(query(listing)["corpora"], ["drive"])
        self.assertEqual(query(listing)["driveId"], ["d2"])
        self.assertEqual(query(listing)["q"], ["'d2' in parents and trashed = false"])

    def test_named_children_exact_escaped_name_and_all_matching_siblings(self):
        name = "café\\O'Brien.txt"
        untagged = {"id": "a", "parents": ["home"], "mimeType": "text/plain", "name": name}
        tagged = {**FILE, "id": "b", "name": name, "parents": ["home"]}
        self.http.side_effect = [
            reply({"files": [untagged], "nextPageToken": "second"}),
            reply({"files": [tagged, {**untagged, "name": name.upper()},
                             {**untagged, "trashed": True}]}),
        ]
        self.assertEqual(self.drive.named_children(HOME, name), [untagged, tagged])
        first, second = self.sent
        self.assertEqual(query(second)["pageToken"], ["second"])
        for req in (first, second):
            self.assertEqual(req.method, "GET")
            self.assertEqual(urlsplit(req.url).path, "/drive/v3/files")
            params = query(req)
            self.assertEqual(params["q"], [
                r"'home' in parents and name = 'café\\O\'Brien.txt' and trashed = false"
            ])
            self.assertNotIn("alt", params)
            self.assertNotIn("driveId", params)
            self.assertIn("md5Checksum", params["fields"][0])
            self.assertIn("canModifyContent", params["fields"][0])

    def test_named_children_scopes_shared_drive_and_handles_no_match(self):
        item = {**MUTABLE, "parents": ["archive"]}
        self.http.side_effect = [reply({"files": [item]}), reply({"files": []}),
                                 reply({"files": []})]
        self.assertEqual(self.drive.named_children(ARCHIVE, item["name"]), [item])
        self.assertEqual(self.drive.named_children(ARCHIVE, "missing"), [])
        self.drive.browse("archive", "team")
        first, second, normal = self.sent
        for request in (first, second):
            params = query(request)
            self.assertIn("'archive' in parents and name = ", params["q"][0])
            self.assertEqual(params["driveId"], ["team"])
            self.assertEqual(params["corpora"], ["drive"])
            self.assertEqual(params["supportsAllDrives"], ["true"])
            self.assertEqual(params["includeItemsFromAllDrives"], ["true"])
            self.assertEqual(params["fields"], query(normal)["fields"])

    def test_named_children_rejects_invalid_or_virtual_parents_without_listing(self):
        for parent in [None, {}, {"id": "root"}, {"id": "shared"}, {"id": "drives"},
                       {"id": "x' or 'y"}, {**HOME, "driveId": "../bad"},
                       {**HOME, "trashed": True}, FILE]:
            with self.subTest(parent=parent), self.assertRaises(DriveError):
                self.drive.named_children(parent, "file")
        for name in [None, "", "bad\0name"]:
            with self.subTest(name=name), self.assertRaises(DriveError):
                self.drive.named_children(HOME, name)
        self.http.assert_not_called()

    def test_named_children_rejects_incomplete_and_wrong_folder_results(self):
        self.http.side_effect = [reply({"files": [], "incompleteSearch": True}),
                                 reply({"files": [FILE]}), reply({"files": [EDITABLE]})]
        for parent in (HOME, HOME, ROOT):
            with self.subTest(parent=parent), self.assertRaises(DriveError):
                self.drive.named_children(parent, FILE["name"])

    def test_browse_rejects_invalid_ids_before_requests(self):
        for value in ("", None, "../about", "x' or 'root", "?alt=media", "a\n"):
            with self.subTest(value=value):
                with self.assertRaises(DriveError):
                    self.drive.browse(value)
                with self.assertRaises(DriveError):
                    self.drive.browse("folder", drive_id=value if value is not None else "!")
                with self.assertRaises(DriveError):
                    self.drive.info(value)
                with self.assertRaises(DriveError):
                    self.drive.export(value, "application/pdf", io.BytesIO())
                with self.assertRaises(DriveError):
                    self.drive.download(value, io.BytesIO())
        self.http.assert_not_called()

    def test_browse_rejects_partial_listing(self):
        self.http.side_effect = [
            reply({"files": [ROOT], "incompleteSearch": True}),
            reply({"drives": [{"id": "bad"}]}),
            reply({"files": []}),
            reply({"files": [], "nextPageToken": "repeat"}),
            reply({"files": [], "nextPageToken": "repeat"}),
        ]
        for parent in ("folder", "drives", "drives", "shared"):
            with self.assertRaises(DriveError):
                self.drive.browse(parent)

    def test_root_id_resolves_once_per_session(self):
        self.http.return_value = reply(HOME)
        self.assertEqual(self.drive.root_id(), "home")
        self.assertEqual(self.drive.root_id(), "home")
        self.http.assert_called_once()
        self.assertEqual(urlsplit(self.sent[0].url).path, "/drive/v3/files/root")

    def test_root_id_rejects_wrong_or_trashed_folders(self):
        for root in [FILE, DESTINATION, {**HOME, "id": "root"}, {**HOME, "trashed": True}]:
            self.http.return_value = reply(root)
            with self.subTest(root=root), self.assertRaises(ItemError):
                self.drive.root_id()
        self.assertTrue(all(req.method == "GET" for req in self.sent))

    def test_rename_updates_only_name_and_preserves_existing_parent(self):
        saved = {**MUTABLE, "name": "Renamed ☀.txt", "version": "12"}
        self.http.side_effect = [reply(MUTABLE, ETag='"before"'), reply(saved)]
        self.assertEqual(self.drive.relocate(MUTABLE, saved["name"]), saved)
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH"])
        for req in self.sent:
            self.assertEqual(req.url.split("?")[0], "https://www.googleapis.com/drive/v3/files/file")
            self.assertEqual(query(req)["supportsAllDrives"], ["true"])
            for field in ("version", "trashed", "driveId", "parents", *PERMISSIONS):
                self.assertIn(field, query(req)["fields"][0])
        req = self.sent[-1]
        self.assertEqual(req.headers["If-Match"], '"before"')
        self.assertEqual(json.loads(req.body), {"name": saved["name"]})
        self.assertEqual(set(query(req)), {"fields", "supportsAllDrives"})

    def test_move_and_rename_in_one_shared_drive_patch(self):
        saved = {**MUTABLE, "name": "Old.txt", "parents": ["archive"], "version": "12"}
        self.http.side_effect = [reply(DESTINATION), reply(MUTABLE), reply(saved)]
        self.assertEqual(self.drive.relocate(MUTABLE, saved["name"], "archive"), saved)
        self.assertEqual([r.method for r in self.sent], ["GET", "GET", "PATCH"])
        self.assertEqual([urlsplit(req.url).path.split("/")[-1] for req in self.sent],
                         ["archive", "file", "file"])
        req = self.sent[-1]
        self.assertEqual(query(req)["removeParents"], MUTABLE["parents"])
        self.assertEqual(query(req)["addParents"], ["archive"])
        self.assertEqual(query(req)["supportsAllDrives"], ["true"])
        self.assertEqual(json.loads(req.body), {"name": "Old.txt"})
        self.assertNotIn("If-Match", req.headers)

    def test_move_to_root_uses_canonical_id_and_does_not_require_rename(self):
        item = {**PERSONAL, "capabilities": {"canMoveItemWithinDrive": True}}
        moved = {**item, "version": "12", "parents": ["home"]}
        self.http.side_effect = [reply(HOME), reply(item), reply(moved)]
        self.assertEqual(self.drive.relocate(item, item["name"], "root"), moved)
        self.assertEqual(self.drive.root_id(), "home")
        self.assertEqual(query(self.sent[-1])["addParents"], ["home"])
        self.assertEqual(json.loads(self.sent[-1].body), {})
        self.assertEqual([r.method for r in self.sent], ["GET", "GET", "PATCH"])

    def test_same_parent_noop_checks_revision_without_writing(self):
        self.http.side_effect = [reply(MUTABLE)]
        self.assertEqual(self.drive.relocate(MUTABLE, MUTABLE["name"], "r"), MUTABLE)
        self.assertEqual([r.method for r in self.sent], ["GET"])

    def test_rename_checks_uncertain_result_by_id_without_replaying_patch(self):
        saved = {**MUTABLE, "name": "renamed", "version": "12"}
        partial = {k: v for k, v in saved.items() if k != "md5Checksum"}
        for result in [requests.Timeout(), reply(partial)]:
            self.http.side_effect = [reply(MUTABLE), result, reply(saved)]
            self.assertEqual(self.drive.relocate(MUTABLE, "renamed"), saved)
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH", "GET"] * 2)
        self.assertTrue(all(urlsplit(r.url).path == "/drive/v3/files/file" for r in self.sent))

    def test_rename_readback_rejects_wrong_id_content_or_location(self):
        saved = {**MUTABLE, "name": "renamed", "version": "12"}
        for changes in [dict(id="different"), dict(md5Checksum="b"*32), dict(name="original"),
                        dict(parents=["other"]), dict(trashed=True)]:
            self.http.side_effect = [reply(MUTABLE), requests.Timeout(), reply({**saved, **changes})]
            with self.subTest(changes=changes), self.assertRaises(ItemError):
                self.drive.relocate(MUTABLE, "renamed")
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH", "GET"] * 5)

    def test_rename_reports_only_precondition_and_version_as_retryable(self):
        self.http.side_effect = [reply({**MUTABLE, "version": "12"}), reply(MUTABLE), reply(code=412),
                                 reply(MUTABLE), reply(code=409)]
        for _ in range(2):
            with self.assertRaises(RevisionConflict):
                self.drive.relocate(MUTABLE, "renamed")
        with self.assertRaises(ItemError) as error:
            self.drive.relocate(MUTABLE, "renamed")
        self.assertNotIsInstance(error.exception, RevisionConflict)
        self.assertEqual([r.method for r in self.sent], ["GET", "GET", "PATCH", "GET", "PATCH"])

    def test_trash_is_metadata_patch_including_native_documents(self):
        doc = {"id": "doc", "name": "Notes", "mimeType": "application/vnd.google-apps.document",
               "parents": ["home"], "version": "42", "trashed": False,
               "capabilities": {"canTrash": True}}
        trashed = {**doc, "trashed": True, "version": "43"}
        self.http.side_effect = [reply(doc, ETag='"doc-v42"'), reply(trashed)]
        self.assertEqual(self.drive.trash(doc), trashed)
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH"])
        req = self.sent[-1]
        self.assertEqual(urlsplit(req.url).path, "/drive/v3/files/doc")
        self.assertEqual(req.headers["If-Match"], '"doc-v42"')
        self.assertEqual(query(req)["supportsAllDrives"], ["true"])
        self.assertEqual(json.loads(req.body), {"trashed": True})

    def test_invalid_baselines_and_names_fail_without_requests(self):
        for item in [ROOT, {**MUTABLE, "id": "../other"}, {**MUTABLE, "trashed": True},
                     {**MUTABLE, "version": None, "md5Checksum": None}]:
            with self.subTest(item=item):
                with self.assertRaises(DriveError):
                    self.drive.trash(item)
                with self.assertRaises(DriveError):
                    self.drive.relocate(item, "new name")
        for name in ["", ".", "..", "../test", "bad\0name"]:
            with self.subTest(name=name), self.assertRaises(DriveError):
                self.drive.relocate(MUTABLE, name)
        with self.assertRaises(DriveError):
            self.drive.relocate(MUTABLE, "test", "../bad")
        self.http.assert_not_called()

    def test_changed_baseline_or_revoked_permissions_refuse_trash_and_rename(self):
        for changes in [{"name": "other"}, {"parents": ["changed"]}, {"driveId": "changed"},
                        {"id": "other"}, {"mimeType": FOLDER}, {"trashed": True},
                        {"version": "99"}, {"md5Checksum": "a" * 32},
                        {"capabilities": {"canTrash": False, "canRename": False}}]:
            with self.subTest(changes=changes):
                self.http.return_value = reply({**MUTABLE, **changes})
                with self.assertRaises(ItemError):
                    self.drive.trash(MUTABLE)
                with self.assertRaises(ItemError):
                    self.drive.relocate(MUTABLE, "new name")
        self.assertTrue(all(r.method == "GET" for r in self.sent))

    def test_move_rejects_cross_drive_wrong_folder_and_missing_permissions(self):
        for destination in [HOME, {**DESTINATION, "driveId": "other"},
                            {**DESTINATION, "trashed": True}, {**DESTINATION, "mimeType": "text/plain"},
                            {**DESTINATION, "capabilities": {"canAddChildren": False}}]:
            self.http.return_value = reply(destination)
            with self.subTest(destination=destination), self.assertRaises(ItemError):
                self.drive.relocate(MUTABLE, "new", destination["id"])
        denied = {**MUTABLE, "capabilities": {"canRename": True, "canMoveItemWithinDrive": False}}
        self.http.side_effect = [reply(DESTINATION), reply(denied)]
        with self.assertRaisesRegex(ItemError, "cannot move"):
            self.drive.relocate(MUTABLE, "new", "archive")
        self.assertTrue(all(r.method == "GET" for r in self.sent))

    def test_move_401_rechecks_destination_and_source_before_retry(self):
        moved = {**MUTABLE, "parents": ["archive"], "version": "12"}
        self.http.side_effect = [
            reply(DESTINATION), reply(MUTABLE, ETag='"first"'), reply(code=401),
            reply(DESTINATION), reply(MUTABLE, ETag='"second"'), reply(moved),
        ]
        self.assertEqual(self.drive.relocate(MUTABLE, MUTABLE["name"], "archive"), moved)
        self.refresh.assert_called_once_with()
        self.assertEqual([r.method for r in self.sent], ["GET", "GET", "PATCH"] * 2)
        self.assertEqual(self.sent[2].headers["If-Match"], '"first"')
        self.assertEqual(self.sent[5].headers["If-Match"], '"second"')
        self.assertEqual(self.sent[5].headers["Authorization"], "Bearer new")

    def test_trash_stops_on_changed_checksum_after_auth_refresh(self):
        item = {k: v for k, v in MUTABLE.items() if k != "version"}
        self.http.side_effect = [reply(item), reply(code=401),
                                 reply({**item, "md5Checksum": "a" * 32})]
        with self.assertRaisesRegex(ItemError, "changed"):
            self.drive.trash(item)
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH", "GET"])

    def test_metadata_patch_rejects_unverified_results_and_precondition_failure(self):
        for changes in [{"id": "wrong"}, {"name": "old"}, {"parents": ["other"]},
                        {"trashed": True}, {"md5Checksum": "b" * 32}]:
            self.http.side_effect = [reply(MUTABLE), reply({**MUTABLE, "name": "new", **changes})]
            with self.subTest(changes=changes), self.assertRaisesRegex(ItemError, "verify"):
                self.drive.relocate(MUTABLE, "new")
        self.http.side_effect = [reply(MUTABLE), reply(MUTABLE), reply(MUTABLE), reply(code=412)]
        with self.assertRaisesRegex(ItemError, "verify"):
            self.drive.trash(MUTABLE)
        with self.assertRaisesRegex(ItemError, "changed"):
            self.drive.trash(MUTABLE)
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH"] * 7)

    def test_old_app_folder_only_mutable_when_explicitly_enabled(self):
        old = {**PROJECT, **ROOT}
        renamed = {**old, "name": "Past uploads", "version": "12"}
        trashed = {**renamed, "trashed": True, "version": "13"}
        with self.assertRaises(ItemError):
            self.drive.relocate_folder(old, "Past uploads")
        with self.assertRaises(ItemError):
            self.drive.trash_folder(old)
        self.http.assert_not_called()
        self.http.side_effect = [reply(HOME), reply(old), reply(renamed),
                                 reply(renamed), reply(trashed)]
        self.assertEqual(self.drive.relocate_folder(old, "Past uploads",
                                                   allow_legacy_folder=True), renamed)
        self.assertEqual(self.drive.trash_folder(renamed, allow_legacy_folder=True), trashed)
        writes = [r for r in self.sent if r.method != "GET"]
        self.assertEqual([(r.method, urlsplit(r.url).path) for r in writes],
                         [("PATCH", "/drive/v3/files/r")] * 2)
        self.assertEqual([json.loads(req.body) for req in writes],
                         [{"name": "Past uploads"}, {"trashed": True}])

    def test_legacy_override_does_not_bypass_real_root_or_fresh_identity_checks(self):
        old = {**PROJECT, **ROOT}
        for item in [HOME, TEAM_ROOT, {**old, "id": "root"}, {**old, "parents": []},
                     {**old, "id": "team", "driveId": "team"}]:
            with self.subTest(item=item), self.assertRaises(ItemError):
                self.drive.trash_folder(item, allow_legacy_folder=True)
        self.http.assert_not_called()
        self.http.side_effect = [reply(HOME), reply({**old, "appProperties": {}}),
                                 reply({**old, "capabilities": {"canTrash": False}}),
                                 reply({**old, "parents": ["moved"]}),
                                 reply({**PROJECT, "appProperties": {"drivedrop": "root"}})]
        with self.assertRaises(ItemError):
            self.drive.trash_folder({**old, "id": "home"}, allow_legacy_folder=True)
        for item in [old, old, old, PROJECT]:
            with self.subTest(item=item), self.assertRaises(ItemError):
                self.drive.trash_folder(item, allow_legacy_folder=True)
        self.assertTrue(all(req.method == "GET" for req in self.sent))

    def test_folder_move_checks_ancestors_and_patches_only_the_folder(self):
        source = {**PROJECT, "driveId": "team"}
        moved = {**source, "parents": ["archive"], "version": "12", "name": "Done"}
        self.http.side_effect = [reply(ARCHIVE), reply(TEAM_ROOT),
                                 reply(source, ETag='"before"'), reply(moved)]
        self.assertEqual(self.drive.relocate_folder(source, "Done", "archive"), moved)
        self.assertEqual([r.method for r in self.sent], ["GET", "GET", "GET", "PATCH"])
        self.assertEqual([urlsplit(r.url).path.split("/")[-1] for r in self.sent],
                         ["archive", "team", "sub", "sub"])
        req = self.sent[-1]
        self.assertEqual(req.headers["If-Match"], '"before"')
        self.assertEqual(query(req)["supportsAllDrives"], ["true"])
        self.assertEqual(query(req)["removeParents"], ["r"])
        self.assertEqual(query(req)["addParents"], ["archive"])
        self.assertEqual(json.loads(req.body), {"name": "Done"})

    def test_folder_move_to_my_drive_root_and_trash(self):
        moved = {**PROJECT, "parents": ["home"], "version": "12"}
        trashed = {**moved, "trashed": True, "version": "13"}
        self.http.side_effect = [reply(HOME), reply(PROJECT), reply(moved),
                                 reply(moved), reply(trashed)]
        self.assertEqual(self.drive.relocate_folder(PROJECT, "Project", "root"), moved)
        self.assertEqual(self.drive.trash_folder(moved), trashed)
        self.assertEqual([r.method for r in self.sent], ["GET", "GET", "PATCH", "GET", "PATCH"])
        self.assertEqual(query(self.sent[2])["addParents"], ["home"])
        self.assertEqual(json.loads(self.sent[-1].body), {"trashed": True})
        self.assertNotIn("removeParents", query(self.sent[-1]))

    def test_folder_changes_refuse_roots_files_unknown_revisions_and_self_moves(self):
        for forbidden in [MUTABLE, HOME, TEAM_ROOT, SUBFOLDER, {**ROOT, "version": "1"},
                          {**PROJECT, "id": "root"}, {**PROJECT, "parents": []},
                          {**PROJECT, "parents": ["a", "b"]}, {**PROJECT, "trashed": True}]:
            with self.subTest(item=forbidden):
                with self.assertRaises(ItemError):
                    self.drive.trash_folder(forbidden)
                with self.assertRaises(ItemError):
                    self.drive.relocate_folder(forbidden, "new")
        with self.assertRaises(ItemError):
            self.drive.relocate_folder(PROJECT, "new", "sub")
        self.http.assert_not_called()

    def test_folder_permissions_identity_and_protected_marker_rechecked(self):
        for change in [{"appProperties": {"drivedrop": "root"}}, {"appProperties": None},
                       {"parents": ["different"]},
                       {"id": "other"}, {"name": "changed"}, {"version": "12"},
                       {"capabilities": {"canTrash": False, "canRename": False}}]:
            self.http.return_value = reply({**PROJECT, **change})
            with self.subTest(change=change):
                with self.assertRaises(ItemError):
                    self.drive.trash_folder(PROJECT)
                with self.assertRaises(ItemError):
                    self.drive.relocate_folder(PROJECT, "new")
        self.assertTrue(all(r.method == "GET" for r in self.sent))

    def test_folder_move_rejects_descendants_cycles_and_unverified_roots(self):
        child = {**HOME, "id": "child", "parents": ["sub"]}
        leaf = {**HOME, "id": "leaf", "parents": ["child"]}
        for chain in [[child], [leaf, child], [leaf, {**child, "parents": ["leaf"]}],
                      [leaf, {**child, "parents": []}, HOME], [ARCHIVE],
                      [{**child, "capabilities": {"canAddChildren": False}}]]:
            self.http.side_effect = [reply(item) for item in chain]
            with self.subTest(chain=chain), self.assertRaises(ItemError):
                self.drive.relocate_folder(PROJECT, "Project", chain[0]["id"])
        self.assertTrue(all(r.method == "GET" for r in self.sent))

    def test_folder_move_revalidates_ancestry_after_401(self):
        source = {**PROJECT, "driveId": "team"}
        self.http.side_effect = [reply(ARCHIVE), reply(TEAM_ROOT), reply(source), reply(code=401),
                                 reply({**ARCHIVE, "parents": ["sub"]})]
        with self.assertRaisesRegex(ItemError, "descendants"):
            self.drive.relocate_folder(source, "Project", "archive")
        self.refresh.assert_called_once_with()
        self.assertEqual([r.method for r in self.sent], ["GET", "GET", "GET", "PATCH", "GET"])

    def test_folder_changes_reject_failed_verification(self):
        for incorrect in ({"id": "other"}, {"parents": ["wrong"]}, {"trashed": False},
                          {"appProperties": {}}, {"version": None}):
            self.http.side_effect = [reply(PROJECT), reply({**PROJECT, "trashed": True, **incorrect})]
            with self.subTest(incorrect=incorrect), self.assertRaisesRegex(ItemError, "verify"):
                self.drive.trash_folder(PROJECT)

    def test_new_id_rejects_unusable_or_ambiguous_ids(self):
        for ids in [[], ["root"], ["a", "b"], ["../other"], [""], ["?query"], None]:
            self.http.return_value = reply({"ids": ids})
            with self.subTest(ids=ids), self.assertRaises(DriveError):
                self.drive.new_id()

    def test_create_shared_folder_uses_reserved_id_without_app_marker(self):
        result = {**DESTINATION, "parents": ["team"], "version": "1"}
        self.http.side_effect = [reply(TEAM_ROOT), reply({"ids": ["archive"]}), reply(result)]
        self.assertEqual(self.drive.create_folder("team", "Archive"), result)
        self.assertEqual([r.method for r in self.sent], ["GET", "GET", "POST"])
        parent, reserve, create = self.sent
        self.assertEqual(urlsplit(parent.url).path, "/drive/v3/files/team")
        self.assertEqual(urlsplit(reserve.url).path, "/drive/v3/files/generateIds")
        self.assertEqual(query(reserve)["count"], ["1"])
        self.assertEqual(query(create)["supportsAllDrives"], ["true"])
        self.assertEqual(json.loads(create.body), {"name": "Archive", "id": "archive",
                                                   "parents": ["team"], "mimeType": FOLDER})

    def test_create_tagged_folder_recovers_lost_response_with_exact_id(self):
        parent = {**ROOT, "capabilities": {"canAddChildren": True}, "trashed": False}
        self.http.side_effect = [reply(parent), requests.Timeout("PRIVATE"), reply(PROJECT)]
        self.assertEqual(self.drive.create_folder(parent, "Project", tagged=True, ident="sub"),
                         PROJECT)
        self.assertEqual([r.method for r in self.sent], ["GET", "POST", "GET"])
        self.assertEqual(urlsplit(self.sent[-1].url).path, "/drive/v3/files/sub")
        self.assertEqual(json.loads(self.sent[1].body)["appProperties"], {"drivedrop": "item"})

    def test_create_refuses_moved_parent_unwritable_or_virtual_folder(self):
        for changes in [{"id": "other"}, {"name": "other"}, {"parents": ["other"]},
                        {"driveId": "other"}, {"mimeType": "text/plain"}, {"trashed": True},
                        {"capabilities": {}}, {"capabilities": {"canAddChildren": False}}]:
            self.http.return_value = reply({**ARCHIVE, **changes})
            with self.subTest(changes=changes):
                with self.assertRaises(ItemError):
                    self.drive.create_folder(ARCHIVE, "new")
                with self.assertRaises(ItemError):
                    self.drive.upload_to(ARCHIVE, "new", io.BytesIO(b"data"), 4)
        for parent in ("drives", "shared", "../other"):
            with self.subTest(parent=parent), self.assertRaises(DriveError):
                self.drive.create_folder(parent, "new")
        self.assertTrue(all(req.method == "GET" for req in self.sent))

    def test_create_rechecks_destination_after_token_refresh(self):
        self.http.side_effect = [reply(ARCHIVE), reply(code=401),
                                 reply({**ARCHIVE, "parents": ["elsewhere"]})]
        with self.assertRaisesRegex(ItemError, "changed"):
            self.drive.create_folder("archive", "new", ident="reserved")
        self.assertEqual([r.method for r in self.sent], ["GET", "POST", "GET"])
        self.refresh.assert_called_once_with()

    @patch("drivedrop.drive._CHUNK", 4)
    def test_upload_to_shared_folder_verifies_bytes_across_partial_chunk_replays(self):
        saved = {**MUTABLE, "parents": ["archive"]}
        self.http.side_effect = [reply(ARCHIVE), reply({"ids": ["file"]}), reply(Location=SESSION),
                                 reply(code=308, Range="bytes=0-2"), reply(saved)]
        self.assertEqual(self.drive.upload_to("archive", FILE["name"], io.BytesIO(b"abcdef"),
                                              6, tagged=True), saved)
        self.assertEqual([r.method for r in self.sent], ["GET", "GET", "POST", "PUT", "PUT"])
        start, first, second = self.sent[-3:]
        self.assertEqual(query(start)["supportsAllDrives"], ["true"])
        self.assertEqual(query(start)["uploadType"], ["resumable"])
        self.assertEqual(json.loads(start.body), {
            "name": FILE["name"], "id": "file", "parents": ["archive"],
            "mimeType": "text/plain", "appProperties": {"drivedrop": "item"},
        })
        self.assertEqual(first.body, b"abcd")
        self.assertEqual(second.body, b"def")

    def test_lost_final_reply_and_retry_with_persisted_id_never_adopt_wrong_file(self):
        saved = {**PERSONAL, "parents": ["home"], "appProperties": {}}
        self.http.side_effect = [
            reply(HOME), reply(Location=SESSION), requests.Timeout("PRIVATE"), reply(saved),
            reply(HOME), reply(code=409), reply(saved),
            reply(HOME), reply(code=409), reply({**saved, "id": "other"}),
            reply(HOME), reply(code=409), reply({**saved, "md5Checksum": "a" * 32}),
        ]

        def send():
            return self.drive.upload_to("root", FILE["name"], io.BytesIO(b"abcdef"), 6, ident="file")

        self.assertEqual(send(), saved)
        self.assertEqual(send(), saved)
        with self.assertRaisesRegex(ItemError, "destination"):
            send()
        with self.assertRaisesRegex(ItemError, "contents"):
            send()
        for r in self.sent:
            if r.method == "POST":
                body = json.loads(r.body)
                self.assertEqual(body["id"], "file")
                self.assertNotIn("appProperties", body)
        self.assertEqual([r.method for r in self.sent].count("PUT"), 1)

    def test_creation_does_not_retry_with_another_id_when_outcome_unknown(self):
        self.http.side_effect = [reply(HOME), reply(code=503), reply(code=404)]
        with self.assertRaisesRegex(DriveError, "503"):
            self.drive.create_folder("root", "Photos", ident="reserved")
        self.assertEqual([r.method for r in self.sent], ["GET", "POST", "GET"])

    def test_upload_to_zero_bytes_unmarked_parent(self):
        empty = {**PERSONAL, "parents": ["home"], "size": "0", "appProperties": {},
                 "md5Checksum": "d41d8cd98f00b204e9800998ecf8427e"}
        self.http.side_effect = [reply(HOME), reply(Location=SESSION), reply(empty)]
        self.assertEqual(self.drive.upload_to("root", FILE["name"], io.BytesIO(), 0,
                                              ident="file"), empty)
        start, put = self.sent[-2:]
        self.assertEqual(start.headers["X-Upload-Content-Length"], "0")
        self.assertNotIn("Content-Range", put.headers)
        self.assertEqual(put.headers["Content-Length"], "0")

    def test_upload_to_rejects_unverified_result(self):
        for wrong in [{"parents": ["other"]}, {"id": "other"}, {"name": "other"},
                      {"trashed": True}, {"appProperties": {}}, {"driveId": "team"},
                      {"size": "0"}, {"md5Checksum": "a" * 32}]:
            saved = {**PERSONAL, "parents": ["home"], **wrong}
            self.http.side_effect = [reply(HOME), reply(Location=SESSION), reply(saved)]
            with self.subTest(wrong=wrong), self.assertRaises(ItemError):
                self.drive.upload_to("root", FILE["name"], io.BytesIO(b"abcdef"), 6,
                                     tagged=True, ident="file")

    def update(self, **kwargs):
        options = dict(ident=FILE["id"], stream=io.BytesIO(CHANGES), size=len(CHANGES),
                       mime=FILE["mimeType"], baseline=FILE["md5Checksum"],
                       digest=SAVED["md5Checksum"])
        return self.drive.update(**{**options, **kwargs})

    def test_update_streams_media_to_existing_shared_file_with_precondition(self):
        stream = io.BytesIO(CHANGES)
        stream.seek(4)
        self.http.side_effect = [reply(EDITABLE, ETag='"revision-1"'), reply(SAVED)]
        self.assertEqual(self.update(stream=stream), SAVED)
        check, update = self.sent
        self.assertEqual(check.method, "GET")
        self.assertEqual(urlsplit(check.url).path, "/drive/v3/files/file")
        self.assertEqual(update.method, "PATCH")
        self.assertEqual(update.url.split("?")[0], UPLOAD + "/file")
        self.assertEqual(query(update)["uploadType"], ["media"])
        self.assertEqual(update.headers["If-Match"], '"revision-1"')
        self.assertEqual(update.headers["Content-Type"], "text/plain")
        self.assertEqual(update.headers["Content-Length"], str(len(CHANGES)))
        self.assertIs(update.body, stream)
        self.assertEqual(update.body.read(), CHANGES)
        for request in (check, update):
            self.assertEqual(query(request)["supportsAllDrives"], ["true"])
            for field in ("trashed", "md5Checksum", "canEdit", "canModifyContent"):
                self.assertIn(field, query(request)["fields"][0])

    def test_update_401_rechecks_drive_and_rewinds_complete_body(self):
        bodies = []
        replies = iter([reply(EDITABLE, ETag='"before"'), reply(code=401),
                        reply(EDITABLE, ETag='"after"'), reply(SAVED)])

        def consume(request, **kwargs):
            if request.method == "PATCH":
                bodies.append(request.body.read(2 if not bodies else -1))
            return next(replies)

        self.http.side_effect = consume
        self.assertEqual(self.update(), SAVED)
        self.assertEqual(bodies, [CHANGES[:2], CHANGES])
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH", "GET", "PATCH"])
        self.refresh.assert_called_once_with()
        self.assertEqual(self.sent[1].headers["If-Match"], '"before"')
        self.assertEqual(self.sent[3].headers["If-Match"], '"after"')
        self.assertEqual(self.sent[3].headers["Authorization"], "Bearer new")

    def test_update_preserves_workers_original_destination_before_first_patch(self):
        for changed in ({"name": "other"}, {"parents": ["shared-folder"]}, {"parents": []},
                        {"driveId": "other-drive"}, {"appProperties": {}}, {"trashed": None}):
            with self.subTest(change=changed):
                self.http.return_value = reply({**EDITABLE, **changed})
                with self.assertRaises(ItemError):
                    self.update(expected=EDITABLE)
        self.assertTrue(all(r.method == "GET" for r in self.sent))

    def test_update_stops_if_access_is_revoked_during_token_renewal(self):
        for permission in ("canEdit", "canModifyContent", "canDownload"):
            with self.subTest(permission=permission):
                caps = {**EDITABLE["capabilities"], permission: False}
                self.http.side_effect = [reply(EDITABLE), reply(code=401),
                                         reply({**EDITABLE, "capabilities": caps})]
                with self.assertRaises(ItemError):
                    self.update(expected=EDITABLE)
                self.assertEqual([r.method for r in self.sent[-3:]], ["GET", "PATCH", "GET"])

    def test_update_stops_if_file_moves_during_token_renewal(self):
        moved = {**EDITABLE, "parents": ["moved"]}
        self.http.side_effect = [reply(EDITABLE), reply(code=401), reply(moved),
                                 reply({**SAVED, "parents": ["moved"]})]
        with self.assertRaisesRegex(ItemError, "changed"):
            self.update()
        self.refresh.assert_called_once_with()
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH", "GET"])

    def test_update_does_not_confirm_an_unexpected_location_in_response(self):
        self.http.side_effect = [reply(EDITABLE), reply({**SAVED, "parents": ["moved"]})]
        with self.assertRaisesRegex(ItemError, "verify"):
            self.update()
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH"])

    def test_update_stops_if_remote_changed_while_refreshing(self):
        changed = {**EDITABLE, "md5Checksum": "a" * 32}
        self.http.side_effect = [reply(EDITABLE), reply(code=401), reply(changed)]
        with self.assertRaisesRegex(ItemError, "changed"):
            self.update()
        self.refresh.assert_called_once_with()
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH", "GET"])

    def test_update_lost_response_retry_only_reads_verified_remote_copy(self):
        self.http.side_effect = [reply(EDITABLE), requests.Timeout("PRIVATE"), reply(SAVED)]
        with self.assertRaisesRegex(DriveError, "connection") as err:
            self.update()
        self.assertNotIn("PRIVATE", str(err.exception))
        self.assertEqual(self.update(), SAVED)
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH", "GET"])
        self.assertNotIn("If-Match", self.sent[1].headers)

    def test_update_idempotent_after_edit_permission_removed(self):
        current = {**SAVED, "capabilities": {"canEdit": False, "canModifyContent": False}}
        self.http.return_value = reply(current)
        self.assertEqual(self.update(), current)
        self.assertEqual([r.method for r in self.sent], ["GET"])

    def test_update_denied_or_changed_files_never_receive_content(self):
        for changed, reason in [
            ({"trashed": True}, "trash"),
            ({"id": "another"}, "changed"),
            ({"md5Checksum": "b" * 32}, "changed"),
            ({"md5Checksum": None}, "changed"),
            ({"mimeType": FOLDER}, "changed"),
            ({"capabilities": {"canEdit": True, "canModifyContent": False}}, "edit"),
            ({"capabilities": {"canEdit": False, "canModifyContent": True}}, "edit"),
            ({"capabilities": {**EDITABLE["capabilities"], "canDownload": False}}, "edit"),
            ({"capabilities": {}}, "edit"),
            ({"capabilities": None}, "edit"),
        ]:
            with self.subTest(changed=changed):
                self.http.return_value = reply({**EDITABLE, **changed})
                with self.assertRaisesRegex(DriveError, reason):
                    self.update()
        self.assertTrue(all(r.method == "GET" for r in self.sent))

    def test_update_invalid_inputs_rejected_before_any_request(self):
        for kwargs in [{"size": -1}, {"ident": "../another"}, {"digest": "xyz"},
                       {"baseline": None}, {"baseline": ""}, {"mime": "text/plain\r\nFoo: bar"},
                       {"mime": "application/vnd.google-apps.document"}, {"mime": FOLDER}]:
            with self.subTest(kwargs=kwargs), self.assertRaises(DriveError):
                self.update(**kwargs)
        self.http.assert_not_called()

    def test_update_invalid_revision_and_incomplete_staging_abort_before_patch(self):
        self.http.side_effect = [reply(EDITABLE, ETag="*"), reply(EDITABLE)]
        with self.assertRaisesRegex(ItemError, "revision"):
            self.update()
        with self.assertRaisesRegex(ItemError, "size"):
            self.update(stream=io.BytesIO(CHANGES[:-1]))
        self.assertEqual([r.method for r in self.sent], ["GET", "GET"])

    def test_update_zero_bytes_has_no_chunked_encoding(self):
        empty = {**EDITABLE, "size": "0", "md5Checksum": "d41d8cd98f00b204e9800998ecf8427e"}
        self.http.side_effect = [reply(EDITABLE), reply(empty)]
        self.assertEqual(self.update(stream=io.BytesIO(), size=0, digest=empty["md5Checksum"]), empty)
        patch_req = self.sent[1]
        self.assertEqual(patch_req.headers["Content-Length"], "0")
        self.assertNotIn("Transfer-Encoding", patch_req.headers)
        self.assertFalse(patch_req.body)

    def test_update_never_retries_precondition_failure_or_follows_redirect(self):
        for code in (409, 412, 302):
            with self.subTest(code=code):
                self.http.side_effect = [reply(EDITABLE, ETag='"old"'),
                                         reply(b"PRIVATE", code=code, Location="https://invalid/")]
                with self.assertRaisesRegex(DriveError, "changed" if code != 302 else "302") as err:
                    self.update()
                self.assertNotIn("PRIVATE", str(err.exception))
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH"] * 3)
        self.assertTrue(all(urlsplit(r.url).hostname == "www.googleapis.com" for r in self.sent))

    def test_update_checks_returned_file_id_digest_size_and_trash_state(self):
        for wrong in [{"md5Checksum": "b" * 32}, {"size": "1"}, {"id": "other"},
                      {"trashed": True}]:
            with self.subTest(wrong=wrong):
                self.http.side_effect = [reply(EDITABLE), reply({**SAVED, **wrong})]
                with self.assertRaisesRegex(ItemError, "verify"):
                    self.update()

    def test_update_bounds_auth_refresh(self):
        self.http.side_effect = [reply(EDITABLE), reply(code=401), reply(EDITABLE), reply(code=401)]
        with self.assertRaisesRegex(DriveError, "expired"):
            self.update()
        self.refresh.assert_called_once_with()
        self.assertEqual([r.method for r in self.sent], ["GET", "PATCH"] * 2)

    def test_reject_ambiguous_or_partial_results(self):
        self.http.side_effect = [
            reply({"files": [ROOT, {**ROOT, "id": "another"}]}),
            reply({"files": [], "incompleteSearch": True}),
            reply({"files": [FILE]}), reply({"files": [ROOT]}),
            reply({"files": [ROOT, {"id": "x"}]}),
            reply({"files": [], "nextPageToken": "a"}),
            reply({"files": [], "nextPageToken": "a"}),
        ]
        for _ in range(2):
            with self.assertRaises(DriveError):
                self.drive.ensure_root()
        for root in ("r", "wrong", "r", "r"):
            with self.assertRaises(DriveError):
                self.drive.snapshot(root)
        self.assertTrue(all(req.method == "GET" for req in self.sent))

    @patch("drivedrop.drive._CHUNK", 4)
    def test_resumable_upload(self):
        self.http.side_effect = [
            reply(Location=SESSION), reply(code=308, Range="bytes=0-2"),
            reply(code=401), reply(FILE, code=201),
        ]
        result = self.drive.upload("r", FILE["name"], io.BytesIO(b"abcdef"), 6)
        self.assertEqual(result, FILE)
        init, first, second, retry = self.sent
        self.assertEqual(init.url.split("?")[0], UPLOAD)
        self.assertEqual(query(init)["uploadType"], ["resumable"])
        self.assertEqual(json.loads(init.body), {
            "name": FILE["name"], "mimeType": "text/plain", "parents": ["r"],
            "appProperties": {"drivedrop": "item"},
        })
        self.assertEqual(init.headers["X-Upload-Content-Length"], "6")
        self.assertEqual(first.body, b"abcd")
        self.assertEqual(first.headers["Content-Range"], "bytes 0-3/6")
        for part in (second, retry):
            self.assertEqual(part.method, "PUT")
            self.assertEqual(part.url, SESSION)
            self.assertEqual(part.headers["Content-Range"], "bytes 3-5/6")
            self.assertEqual(part.body, b"def")
        self.assertEqual(retry.headers["Authorization"], "Bearer new")

    def test_zero_bytes(self):
        empty = {**FILE, "size": "0", "md5Checksum": "d41d8cd98f00b204e9800998ecf8427e"}
        self.http.side_effect = [reply(Location=SESSION), reply(empty)]
        self.assertEqual(self.drive.upload("r", FILE["name"], io.BytesIO(), 0), empty)
        start, put = self.sent
        self.assertEqual(start.headers["X-Upload-Content-Length"], "0")
        self.assertEqual(put.headers["Content-Length"], "0")
        self.assertNotIn("Content-Range", put.headers)

    def test_bad_uploads(self):
        self.http.side_effect = [
            reply(Location=SESSION), reply(Location=SESSION), reply(code=308),
            reply(Location=SESSION), reply(code=308, Range="bytes=0-12345"),
        ]
        for data in (b"abc", b"abcdef", b"abcdef"):
            with self.assertRaises(DriveError):
                self.drive.upload("r", FILE["name"], io.BytesIO(data), 6)

    def test_untrusted_urls(self):
        self.http.side_effect = [
            reply(Location="https://www.googleapis.com.example.com/?upload_id=x"),
            reply(code=302, Location="https://example.com/"),
        ]
        with self.assertRaises(DriveError):
            self.drive.upload("r", "private", io.BytesIO(b"x"), 1)
        with self.assertRaises(DriveError):
            self.drive.download("file", io.BytesIO())
        with self.assertRaises(DriveError):
            self.drive.download("../about?invalid", io.BytesIO())
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(all(urlsplit(req.url).hostname == "www.googleapis.com" for req in self.sent))

    def test_download(self):
        payload = b"abcdef" * 200000
        self.http.return_value = reply(payload)
        stream = io.BytesIO()
        self.drive.download("A_1-b", stream)
        self.assertEqual(stream.getvalue(), payload)
        self.assertEqual(self.sent[0].url.split("?")[0], "https://www.googleapis.com/drive/v3/files/A_1-b")
        self.assertEqual(query(self.sent[0]), {"alt": ["media"], "supportsAllDrives": ["true"]})
        self.assertTrue(self.http.call_args.kwargs["stream"])

    def test_export(self):
        payload = b"%PDF-1.4\n" + b"data" * 300000
        self.http.side_effect = [
            reply(code=401), reply(payload),
            reply({"error": {"errors": [{"reason": "exportSizeLimitExceeded"}]}}, code=403),
        ]
        stream = io.BytesIO()
        self.drive.export("doc-ID", "application/pdf", stream)
        self.assertEqual(stream.getvalue(), payload)
        self.assertTrue(self.http.call_args.kwargs["stream"])
        self.refresh.assert_called_once_with()
        for req in self.sent:
            self.assertEqual(req.method, "GET")
            self.assertEqual(urlsplit(req.url).path, "/drive/v3/files/doc-ID/export")
            self.assertEqual(query(req), {"mimeType": ["application/pdf"]})
        with self.assertRaisesRegex(ItemError, "10 MB"):
            self.drive.export("doc-ID", "application/pdf", stream)
        self.assertEqual(stream.getvalue(), payload)
