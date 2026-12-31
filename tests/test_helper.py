# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""No live network, browser, account, or system helper is used."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import os
from pathlib import Path
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

from drivedrop import helper


def archive(extra=None, mode=0o755):
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as tar:
        for name, data, permissions in (
            ("VERSION", helper._VERSION.encode() + b"\n", 0o644),
            ("bin/gcloud", b"#!/bin/sh\nexit 1\n", mode),
        ):
            item = tarfile.TarInfo("google-cloud-sdk/" + name)
            item.mode, item.size = permissions, len(data)
            tar.addfile(item, io.BytesIO(data))
        if extra is not None:
            tar.addfile(extra)
    return payload.getvalue()


class Reply:
    status_code = 200
    headers = {}

    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, chunk_size):
        yield self.data[:len(self.data)//2]
        yield self.data[len(self.data)//2:]


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.directory / "data"
        self.enterContext(patch.dict(os.environ, {"XDG_DATA_HOME": str(self.data)}))
        self.enterContext(patch.object(helper, "_SYSTEM", ()))
        self.get = self.enterContext(patch.object(helper.requests, "get"))
        self.enterContext(patch.object(helper.platform, "machine", return_value="testcpu"))
        self.releases = {}
        self.enterContext(patch.object(helper, "_ARCHIVES", self.releases))
        self.set_data(archive())

    def set_data(self, data):
        self.releases["testcpu"] = ("x86_64", len(data), hashlib.sha256(data).hexdigest())
        self.get.return_value = Reply(data)

    def test_no_opt_in_and_no_writes(self):
        with self.assertRaisesRegex(helper.HelperError, "missing"):
            helper.executable()
        self.assertFalse(self.data.exists())
        self.get.assert_not_called()

    def test_system_executable_preferred(self):
        empty = self.directory / "not-executable"
        empty.touch(mode=0o600)
        installed = self.directory / "gcloud"
        installed.touch(mode=0o700)
        with patch.object(helper, "_SYSTEM", (empty, installed)):
            self.assertEqual(helper.executable(install=True), installed)
        self.assertFalse(self.data.exists())
        self.get.assert_not_called()

    def test_install_and_reuse_private_copy(self):
        messages = []
        command = helper.executable(install=True, progress=messages.append)
        self.assertEqual(command, self.data / "drivedrop" / helper._PACKAGE / "google-cloud-sdk/bin/gcloud")
        self.assertTrue(os.access(command, os.X_OK))
        self.assertEqual(command, helper.executable(install=False))
        self.assertEqual(helper._root().stat().st_mode & 0o777, 0o700)
        self.assertEqual([p.name for p in helper._root().iterdir()], [helper._PACKAGE])
        self.assertTrue(any("100%" in item for item in messages))
        self.get.assert_called_once()
        self.assertEqual(self.get.call_args.args, (
            f"https://storage.googleapis.com/cloud-sdk-release/google-cloud-cli-{helper._VERSION}-linux-x86_64.tar.gz",
        ))
        self.assertFalse(self.get.call_args.kwargs["allow_redirects"])

    def test_concurrent_installers_download_once(self):
        started, resume = threading.Event(), threading.Event()

        def pause_download(*args, **kwargs):
            started.set()
            self.assertTrue(resume.wait(5))
            return self.get.return_value

        self.get.side_effect = pause_download
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(helper.executable, True)
            self.assertTrue(started.wait(5))
            second = pool.submit(helper.executable, True)
            self.assertFalse((helper._root() / helper._PACKAGE).exists())
            resume.set()
            self.assertEqual(first.result(), second.result())
        self.get.assert_called_once()

    def test_unsupported_cpu_and_unsafe_root(self):
        with patch.object(helper.platform, "machine", return_value="unsupported"):
            with self.assertRaises(helper.HelperError):
                helper.executable(install=True)
        helper._root().chmod(0o755)
        with self.assertRaisesRegex(helper.HelperError, "private"):
            helper.executable(install=True)
        self.get.assert_not_called()

    def test_bad_sizes_and_checksum(self):
        data = self.get.return_value.data
        cases = [data[:-1], data + b"x", b"x" + data[1:]]
        for broken in cases:
            with self.subTest(size=len(broken)):
                self.get.return_value = Reply(broken)
                with self.assertRaisesRegex(helper.HelperError, "verification"):
                    helper.executable(install=True)
                self.assertFalse(list(helper._root().iterdir()))
        self.get.return_value.headers = {"Content-Length": "not-an-integer"}
        with self.assertRaisesRegex(helper.HelperError, "verification"):
            helper.executable(install=True)

    def test_cancellation(self):
        for phase in ("Downloading", "%", "Preparing"):
            cancel = threading.Event()

            def progress(text):
                if phase in text:
                    cancel.set()

            with self.assertRaisesRegex(helper.HelperError, "canceled"):
                helper.executable(install=True, cancel=cancel, progress=progress)
            self.assertFalse(list(helper._root().iterdir()))
        self.get.reset_mock()
        with self.assertRaisesRegex(helper.HelperError, "canceled"):
            helper.executable(install=True, cancel=cancel)
        self.get.assert_not_called()

    def test_no_http_details_in_errors(self):
        self.get.return_value.status_code = 302
        with self.assertRaisesRegex(helper.HelperError, "download"):
            helper.executable(install=True)
        self.get.side_effect = helper.requests.Timeout("PRIVATE")
        with self.assertRaises(helper.HelperError) as result:
            helper.executable(install=True)
        self.assertNotIn("PRIVATE", str(result.exception))
        self.assertFalse(list(helper._root().iterdir()))

    def test_malformed_archive_path_traversal_and_symlink(self):
        link = tarfile.TarInfo("google-cloud-sdk/link")
        link.type, link.linkname = tarfile.SYMTYPE, "../../../bad"
        for data in (b"not gzip", archive(tarfile.TarInfo("google-cloud-sdk/../../../bad")),
                     archive(link), archive(mode=0o644)):
            self.set_data(data)
            with self.assertRaises(helper.HelperError):
                helper.executable(install=True)
            self.assertFalse(list(helper._root().iterdir()))

    def test_symlinked_cache_rejected(self):
        self.data.mkdir()
        (self.data / "drivedrop").symlink_to(self.directory, target_is_directory=True)
        with self.assertRaisesRegex(helper.HelperError, "private"):
            helper.executable(install=True)
        self.get.assert_not_called()
