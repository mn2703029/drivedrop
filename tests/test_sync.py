# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline, end-to-end tests for file exchange across separate desktop journals."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from drivedrop import sync
from drivedrop.drive import DriveError, FOLDER


class MemoryDrive:
    """Model Drive's IDs and duplicate names independently of the local filesystem."""

    def __init__(self):
        self.data = {}
        self.meta = {}
        self.sequence = 0
        self.root = self.mkdir("root", "DriveDrop")["id"]

    def snapshot(self, root_id):
        if root_id != self.root or self.root not in self.meta:
            raise DriveError("Missing root")
        return [item.copy() for item in self.meta.values()]

    def mkdir(self, parent_id, name):
        self.sequence += 1
        key = str(self.sequence)
        self.meta[key] = dict(id=key, name=name, parents=[parent_id], mimeType=FOLDER)
        return self.meta[key].copy()

    def put(self, name, data, parent=None):
        key = self.mkdir(parent or self.root, name)["id"]
        self.edit(key, data)
        return key

    def edit(self, key, data):
        self.data[key] = data
        self.meta[key].update(
            mimeType="application/octet-stream", size=str(len(data)),
            md5Checksum=hashlib.md5(data, usedforsecurity=False).hexdigest(),
        )

    def upload(self, parent_id, name, stream, size):
        content = stream.read()
        if len(content) != size:
            raise AssertionError("Upload length differs from declared size")
        key = self.put(name, content, parent_id)
        return self.meta[key].copy()

    def download(self, file_id, stream):
        stream.write(self.data[file_id])


class ExchangeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.a, self.b, self.c = (self.home / name for name in ("laptop", "pc", "office"))
        for machine in (self.a, self.b, self.c):
            machine.mkdir()
        self.drive = MemoryDrive()
        self.enterContext(patch.object(sync, "SETTLE", 0))

    def cycle(self, machine):
        # Reopen the database every pass, as separate systemd invocations do.
        journal = sync.Journal(self.home / (machine.name + ".sqlite"))
        try:
            return sync.Exchange(self.drive, machine, self.drive.root, journal).run()
        finally:
            journal.close()

    def assert_idle(self, *machines):
        for machine in machines:
            with self.subTest(machine=machine.name):
                self.assertEqual(self.cycle(machine), (0, 0, 0))

    def test_three_desktops_exchange_only_finished_visible_files(self):
        subdir = self.a / "Café & tea" / "照片"
        subdir.mkdir(parents=True)
        (subdir / "🌲.bin").write_bytes(b"\x00\xff")
        (self.a / "empty").touch()
        for name in (".private", "cache.PART", "item.crdownload", "x.swp", "edit~", "write.tmp"):
            (subdir / name).write_bytes(b"secret")
        (self.a / ".ssh").mkdir()
        (self.a / ".ssh" / "config").write_bytes(b"private")
        (self.b / "other.txt").write_bytes(b"hello")
        self.assertEqual(self.cycle(self.a), (2, 0, 0))
        self.assertEqual(self.cycle(self.b), (1, 2, 0))
        self.assertEqual(self.cycle(self.c), (0, 3, 0))
        self.assertEqual(self.cycle(self.a), (0, 1, 0))
        for machine in (self.b, self.c):
            self.assertEqual((machine / subdir.relative_to(self.a) / "🌲.bin").read_bytes(), b"\x00\xff")
            self.assertEqual((machine / "empty").read_bytes(), b"")
        self.assertEqual((self.a / "other.txt").read_bytes(), b"hello")
        self.assertCountEqual(self.drive.data.values(), [b"\x00\xff", b"", b"hello"])
        self.assert_idle(self.a, self.b, self.c)

    def test_same_name_different_content_preserves_both_without_echo_uploads(self):
        (self.a / "notes.txt").write_bytes(b"one")
        (self.b / "notes.txt").write_bytes(b"two")
        self.cycle(self.a)
        self.cycle(self.b)
        self.cycle(self.a)
        self.cycle(self.c)
        self.assertEqual((self.a / "notes.txt").read_bytes(), b"one")
        self.assertEqual((self.b / "notes.txt").read_bytes(), b"two")
        for machine in (self.a, self.b, self.c):
            self.assertCountEqual([p.read_bytes() for p in machine.iterdir()], [b"one", b"two"])
        self.assert_idle(self.b, self.c, self.a, self.b)
        self.assertCountEqual(self.drive.data.values(), [b"one", b"two"])

    def test_edit_keeps_old_version_and_shares_new_version_once(self):
        file = self.a / "draft"
        file.write_bytes(b"v1")
        self.cycle(self.a)
        self.cycle(self.b)
        file.write_bytes(b"v2")
        self.assertEqual(self.cycle(self.a), (1, 0, 0))
        self.assertEqual(self.cycle(self.b), (0, 1, 0))
        self.assertEqual((self.b / "draft").read_bytes(), b"v1")
        self.assertCountEqual([p.read_bytes() for p in self.b.iterdir()], [b"v1", b"v2"])
        file.touch()
        self.assert_idle(self.a, self.b)
        self.assertCountEqual(self.drive.data.values(), [b"v1", b"v2"])

    def test_edit_of_an_existing_drive_id_does_not_overwrite_local_original(self):
        key = self.drive.put("drawing.svg", b"before")
        self.cycle(self.a)
        self.drive.edit(key, b"after")
        self.assertEqual(self.cycle(self.a), (0, 1, 0))
        self.assertEqual((self.a / "drawing.svg").read_bytes(), b"before")
        self.assertCountEqual([p.read_bytes() for p in self.a.iterdir()], [b"before", b"after"])
        self.assert_idle(self.a)
        self.assertEqual(self.drive.data, {key: b"after"})

    def test_deleting_a_local_copy_is_neither_propagated_nor_undone(self):
        (self.a / "letter").write_bytes(b"hello")
        self.cycle(self.a)
        self.cycle(self.b)
        (self.b / "letter").unlink()
        self.assert_idle(self.b, self.a, self.b)
        self.assertFalse((self.b / "letter").exists())
        self.assertEqual((self.a / "letter").read_bytes(), b"hello")
        self.assertEqual(list(self.drive.data.values()), [b"hello"])

    def test_deleting_on_drive_immediately_after_download_keeps_copies_local(self):
        (self.a / "letter").write_bytes(b"hello")
        self.cycle(self.a)
        self.cycle(self.b)
        key, = self.drive.data
        del self.drive.data[key], self.drive.meta[key]
        self.assert_idle(self.b, self.a, self.c)
        self.assertFalse(self.drive.data)
        self.assertFalse((self.c / "letter").exists())
        self.assertEqual((self.b / "letter").read_bytes(), b"hello")

    def test_identical_existing_files_and_duplicate_drive_names(self):
        for _ in range(2):
            folder = self.drive.mkdir(self.drive.root, "shared")
            self.drive.put("photo", b"identical", folder["id"])
        (self.a / "shared").mkdir()
        (self.a / "shared/photo").write_bytes(b"identical")
        self.assert_idle(self.a)
        self.assertEqual(self.cycle(self.b), (0, 1, 0))
        self.assert_idle(self.a, self.b)
        self.assertEqual(len(self.drive.data), 2)
        self.assertEqual(list((self.b / "shared").iterdir()), [self.b / "shared/photo"])

    def test_offline_then_lost_acknowledgement_retries_without_duplicates(self):
        (self.a / "file").write_bytes(b"keep me")
        with patch.object(self.drive, "snapshot", side_effect=DriveError("offline")):
            with self.assertRaises(DriveError):
                self.cycle(self.a)
        self.assertFalse(self.drive.data)
        real_upload = self.drive.upload

        def lost_ack(*args, **kwargs):
            real_upload(*args, **kwargs)
            raise DriveError("lost response")

        with patch.object(self.drive, "upload", side_effect=lost_ack):
            with self.assertRaises(DriveError):
                self.cycle(self.a)
        self.assert_idle(self.a)
        self.assertEqual(list(self.drive.data.values()), [b"keep me"])

    def test_recent_or_changing_files_wait_for_a_stable_copy(self):
        src = self.a / "still-writing"
        src.write_bytes(b"first")
        with patch.object(sync, "SETTLE", 3600):
            self.assertEqual(self.cycle(self.a), (0, 0, 1))
        copy = sync.shutil.copyfileobj

        def write_during_copy(*args, **kwargs):
            copy(*args, **kwargs)
            src.write_bytes(b"finished")

        with patch.object(sync.shutil, "copyfileobj", side_effect=write_during_copy):
            self.assertEqual(self.cycle(self.a), (0, 0, 1))
        self.assertFalse(self.drive.data)
        self.assertEqual(self.cycle(self.a), (1, 0, 0))
        self.assertEqual(list(self.drive.data.values()), [b"finished"])

    def test_remote_path_traversal_and_unrelated_items_never_written(self):
        evil = self.drive.mkdir(self.drive.root, "..")
        self.drive.put("escaped", b"escape", evil["id"])
        for name in ("../outside", "sub/file", ".hidden", "x\ny", "ü" * 150):
            self.drive.put(name, b"unsafe")
        self.drive.put("unrelated", b"out of scope", "other-root")
        self.drive.put("normal", b"safe")
        with self.assertRaises(sync.SyncError):
            self.cycle(self.a)
        self.assertFalse((self.home / "escaped").exists())
        self.assertFalse((self.home / "outside").exists())
        self.assertEqual(list(self.a.iterdir()), [self.a / "normal"])

    def test_symlinks_and_special_files_never_followed(self):
        (self.b / "private").write_bytes(b"local only")
        (self.a / "link").symlink_to(self.b / "private")
        (self.a / "folder").symlink_to(self.b, target_is_directory=True)
        os.mkfifo(self.a / "pipe")
        self.assert_idle(self.a)
        self.assertFalse(self.drive.data)
        folder = self.drive.mkdir(self.drive.root, "folder")
        self.drive.put("incoming", b"do not write through symlink", folder["id"])
        with self.assertRaises(sync.SyncError):
            self.cycle(self.a)
        self.assertFalse((self.b / "incoming").exists())
        self.assertEqual((self.b / "private").read_bytes(), b"local only")
        link = self.home / "root-link"
        link.symlink_to(self.a, target_is_directory=True)
        with self.assertRaises(sync.SyncError):
            self.cycle(link)

    def test_corrupt_or_interrupted_download_never_publishes_partial_file(self):
        self.drive.put("binary", b"complete")
        for error in (None, DriveError("offline")):
            def broken_download(key, stream):
                stream.write(b"partial")
                if error:
                    raise error

            with patch.object(self.drive, "download", side_effect=broken_download):
                with self.assertRaises((DriveError, sync.SyncError)):
                    self.cycle(self.a)
            self.assertFalse(list(self.a.iterdir()))
        self.assertEqual(self.cycle(self.a), (0, 1, 0))
        self.assertEqual((self.a / "binary").read_bytes(), b"complete")
        self.assert_idle(self.a)

    def test_upload_cannot_be_recorded_until_drive_confirms_the_checksum(self):
        (self.a / "binary").write_bytes(b"real contents")
        with patch.object(self.drive, "upload", return_value={"md5Checksum": "0" * 32}):
            with self.assertRaises(DriveError):
                self.cycle(self.a)
        self.assertEqual(self.cycle(self.a), (1, 0, 0))
        self.assertEqual(list(self.drive.data.values()), [b"real contents"])
        self.assert_idle(self.a)

    def test_new_local_file_appearing_mid_download_is_never_replaced(self):
        name = "界" * 83 + ".txt"
        self.drive.put(name, b"new remote file")
        download = self.drive.download

        def race(key, stream):
            if not (self.a / name).exists():
                (self.a / name).write_bytes(b"new local file")
            download(key, stream)

        with patch.object(self.drive, "download", side_effect=race):
            self.assertEqual(self.cycle(self.a), (0, 1, 0))
        self.assertEqual((self.a / name).read_bytes(), b"new local file")
        self.assertCountEqual(
            [p.read_bytes() for p in self.a.iterdir()], [b"new local file", b"new remote file"]
        )
        self.assertEqual(self.cycle(self.a), (1, 0, 0))
        self.assertCountEqual(self.drive.data.values(), [b"new local file", b"new remote file"])
        self.assert_idle(self.a)

    def test_drop_window_copies_without_overwriting_or_duplicating(self):
        original = self.a / "local"
        source = self.b / "local"
        original.write_bytes(b"old")
        source.write_bytes(b"new")
        self.assertEqual(sync.import_files(self.a, [source]), 1)
        self.assertEqual(sync.import_files(self.a, [source]), 0)
        self.assertEqual(original.read_bytes(), b"old")
        self.assertEqual(source.read_bytes(), b"new")
        self.assertCountEqual([p.read_bytes() for p in self.a.iterdir()], [b"old", b"new"])
        with self.assertRaises(sync.SyncError):
            sync.import_files(self.a, [self.b])

    def test_one_unavailable_download_does_not_stall_the_folder(self):
        key = self.drive.put("missing", b"test")
        self.drive.put("available", b"next")
        download = self.drive.download

        def denied(file_id, stream):
            if file_id == key:
                raise sync.ItemError("denied")
            download(file_id, stream)

        with patch.object(self.drive, "download", side_effect=denied):
            with self.assertRaisesRegex(sync.SyncError, "denied"):
                self.cycle(self.a)
        self.assertEqual((self.a / "available").read_bytes(), b"next")
        self.assertFalse((self.a / "missing").exists())
        self.assertEqual(self.cycle(self.a), (0, 1, 0))

    def test_malformed_checksum_and_google_setup_file(self):
        key = self.drive.put("notes", b"private")
        self.drive.meta[key]["md5Checksum"] = "a/b/c"
        (self.a / "client_secret_test.apps.googleusercontent.com.json").write_text("private")
        with self.assertRaises(sync.SyncError):
            self.cycle(self.a)
        self.assertEqual(len(self.drive.data), 1)
        self.assertFalse((self.a / "notes").exists())
