"""Synthetic routing tests. No network, database or credentials required."""

import hashlib
import io
import json
import os
import runpy
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

STORAGE = Path(__file__).resolve().parents[1] / "ops" / "recovery" / "storage.py"
Dropbox = runpy.run_path(str(STORAGE))["Dropbox"]

PAIR = json.dumps({"key": "app", "account": "owner", "refresh": "archive"})
READER = {"DBX_KEY": "old", "DBX_SECRET": "demo", "DBX_REFRESH": "reader", "DBX_ACCOUNT": "owner"}
ENV = {"RECOVERY_DBX_PAIR": PAIR, "SOURCE_WORKSPACE": "test", **READER}


class Endpoint:
    def __init__(self):
        self.calls = []
        self.shared = False
        self.reader = "owner"

    def open(self, request, timeout):
        path = request.full_url.split(".com/")[-1]
        auth = request.get_header("Authorization")
        self.calls.append((path, auth, request.data))
        if path == "oauth2/token":
            token = parse_qs(request.data.decode())["refresh_token"][0]
            result = {"access_token": token}
        elif path == "2/users/get_current_account":
            result = {"account_id": self.reader if auth == "Bearer reader" else "owner"}
        elif path == "2/files/get_metadata":
            result = {".tag": "folder"}
        elif path == "2/sharing/list_shared_links":
            result = {"links": [], "has_more": self.shared}
        elif path == "2/files/upload_session/start":
            result = {"session_id": "ok"}
        elif path == "2/files/download":
            stream = io.BytesIO(b"data")
            stream.headers = {"Dropbox-API-Result": '{"id":"id:file","rev":"r","size":4}'}
            return stream
        else:
            raise AssertionError(path)
        return io.BytesIO(json.dumps(result).encode())


class TestAppFolder(unittest.TestCase):
    def setUp(self):
        self.service = Endpoint()
        self.enterContext(patch("urllib.request.build_opener", return_value=self.service))
        self.enterContext(patch.dict(os.environ, ENV, clear=True))

    def test_separate_main_reads(self):
        store = Dropbox("main", originals=True)
        self.assertEqual(store.root, "/main")
        store.verify_original("id:file", "r", 4, hashlib.sha256(b"data").hexdigest())
        self.assertEqual(self.service.calls[-1][1], "Bearer reader")
        self.assertEqual(store.start(), "ok")
        self.assertEqual(self.service.calls[-1][1], "Bearer archive")
        with store.request("download", {"path": "/main/data"}):
            self.assertEqual(self.service.calls[-1][1], "Bearer archive")
        refresh = [parse_qs(b.decode()) for p, _, b in self.service.calls if p == "oauth2/token"]
        self.assertNotIn("scope", refresh[0])
        self.assertNotIn("write", refresh[1]["scope"][0])

    def test_ru_no_originals(self):
        with patch.dict(os.environ, {"RECOVERY_DBX_PAIR": PAIR}, clear=True):
            store = Dropbox("ru")
            self.assertEqual(store.root, "/ru")
            self.assertIsNone(store.workspace)
            with self.assertRaises(ValueError):
                store.request("download", {"path": "id:file"})
            with self.assertRaises(ValueError):
                Dropbox("ru", originals=True)
            self.assertEqual(store.start(), "ok")

    def test_cannot_fall_back_to_original_access(self):
        del os.environ["RECOVERY_DBX_PAIR"]
        with self.assertRaises(KeyError):
            Dropbox("main", originals=True)
        self.assertFalse(self.service.calls)

    def test_wrong_reader(self):
        self.service.reader = "other"
        with self.assertRaises(ValueError):
            Dropbox("main", originals=True)

    def test_incomplete_privacy_check(self):
        self.service.shared = True
        with self.assertRaises(ValueError):
            Dropbox("ru")

    def test_history_is_read_only(self):
        del os.environ["RECOVERY_DBX_PAIR"]
        store = Dropbox("main", legacy=True)
        self.assertEqual(store.root, "/Gate-Recovery-v1/main")
        with self.assertRaises(ValueError):
            store.start()
        self.assertFalse(any("upload" in path for path, _, _ in self.service.calls))
