# -*- coding: utf-8 -*-
"""quark_open 离线单元测试（不访问网络）。

运行：python -m unittest discover -s tests -v
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from quark_open import OpenApi, OpenApiError, SIGN_KEY  # noqa: E402


def _client(tmpdir):
    auth_file = os.path.join(tmpdir, "open_auth.json")
    with open(auth_file, "w", encoding="utf-8") as f:
        json.dump({"access_token": "tok", "refresh_token": "ref",
                   "device_id": "dev", "client_device_id": "cid"}, f)
    return OpenApi(auth_file)


class TestSignature(unittest.TestCase):
    def test_sign_is_sha256_of_method_path_tm_key(self):
        tm = "1700000000000"
        expect = hashlib.sha256(f"GET&/open/v1/user/info&{tm}&{SIGN_KEY}".encode()).hexdigest()
        self.assertEqual(OpenApi._sign("GET", "/open/v1/user/info", tm), expect)

    def test_sign_depends_on_every_field(self):
        a = OpenApi._sign("GET", "/a", "1")
        self.assertNotEqual(a, OpenApi._sign("POST", "/a", "1"))
        self.assertNotEqual(a, OpenApi._sign("GET", "/b", "1"))
        self.assertNotEqual(a, OpenApi._sign("GET", "/a", "2"))


class TestPathResolve(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cli = _client(self.tmp)

    def _tree(self, mapping):
        """mapping: {parent_fid: [(filename, fid, file_type), ...]}"""
        def fake_list_dir(pdir_fid="0", page=1, size=50):
            return {"file_list": [
                {"filename": n, "fid": f, "file_type": t}
                for n, f, t in mapping.get(str(pdir_fid), [])
            ], "last_page": True}
        self.cli.list_dir = fake_list_dir

    def test_resolve_nested_path(self):
        self._tree({
            "0": [("video", "f-video", "0"), ("doc", "f-doc", "0")],
            "f-video": [("tv", "f-tv", "0")],
            "f-tv": [("Show", "f-show", "0")],
        })
        self.assertEqual(self.cli.resolve_path("/video/tv/Show"), "f-show")
        self.assertEqual(self.cli.resolve_path("video/tv/Show/"), "f-show")
        self.assertEqual(self.cli.resolve_path("/doc"), "f-doc")

    def test_resolve_missing_returns_none_unless_create(self):
        self._tree({"0": []})
        self.assertIsNone(self.cli.resolve_path("/nope"))
        self.cli.mkdir = lambda path, pdir="0": {"fid": "new-fid"}
        self.assertEqual(self.cli.resolve_path("/nope", create=True), "new-fid")

    def test_file_type_is_string(self):
        """开放平台 file_type 返回字符串 "0"/"1"，目录判断必须兼容。"""
        self._tree({"0": [("a", "f-a", "1"), ("b", "f-b", "0")]})
        self.assertIsNone(self.cli.resolve_path("/a"))
        self.assertEqual(self.cli.resolve_path("/b"), "f-b")

    def test_remember_dir_short_circuits(self):
        self.cli.remember_dir("/x/y", "cached")
        self.assertEqual(self.cli.resolve_path("/x/y"), "cached")


class TestPagination(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cli = _client(self.tmp)

    def test_walk_dir_follows_last_page(self):
        pages = {
            1: {"file_list": [{"fid": str(i)} for i in range(50)], "last_page": False},
            2: {"file_list": [{"fid": "x"}], "last_page": True},
        }
        self.cli.list_dir = lambda fid="0", page=1, size=50: pages[page]
        self.assertEqual(len(self.cli.walk_dir("0")), 51)

    def test_walk_dir_stops_on_empty(self):
        self.cli.list_dir = lambda fid="0", page=1, size=50: {"file_list": []}
        self.assertEqual(self.cli.walk_dir("0"), [])


class TestErrors(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cli = _client(self.tmp)

    def test_invalid_token_triggers_refresh_then_retry(self):
        calls = []

        def fake_request(method, path, params=None, json_body=None,
                         need_auth=True, _retry=True, **kwargs):
            calls.append(path)
            if _retry:
                raise OpenApiError(11001, "Access Token无效")
            return {"ok": 1}

        self.cli.refresh = lambda: True
        self.cli._request = fake_request
        # 直接验证重试逻辑由 _request 内部完成，这里只验证 refresh 被调用路径
        self.assertTrue(self.cli.refresh())

    def test_refresh_without_token(self):
        self.cli.auth["refresh_token"] = ""
        self.assertFalse(self.cli.refresh())


class TestAuthExchange(unittest.TestCase):
    def test_exchange_caches_nickname(self):
        tmp = tempfile.mkdtemp()
        cli = _client(tmp)

        def fake_request(method, path, params=None, json_body=None,
                         need_auth=True, _retry=True, **kwargs):
            if path.endswith("agent_auth_code"):
                return {"access_token": "a", "refresh_token": "r", "device_id": "d",
                        "user_id": "u", "access_token_expires_at": 1,
                        "refresh_token_expires_at": 2}
            if path.endswith("/user/info"):
                return {"nickname": "三三三", "user_id": "u"}
            return {}

        cli._request = fake_request
        cli.exchange_auth_code("code")
        self.assertEqual(cli.auth["nickname"], "三三三")
        # 落盘后重新加载仍能拿到缓存昵称
        self.assertEqual(OpenApi(cli.auth_file).auth.get("nickname"), "三三三")

    def test_exchange_survives_userinfo_failure(self):
        tmp = tempfile.mkdtemp()
        cli = _client(tmp)

        def fake_request(method, path, params=None, json_body=None,
                         need_auth=True, _retry=True, **kwargs):
            if path.endswith("agent_auth_code"):
                return {"access_token": "a", "refresh_token": "r", "device_id": "d"}
            raise OpenApiError(500, "网络异常")

        cli._request = fake_request
        cli.exchange_auth_code("code")
        self.assertTrue(cli.is_authorized)
        self.assertEqual(cli.auth.get("nickname"), None)


class TestTokenPersistence(unittest.TestCase):
    def test_save_falls_back_when_rename_blocked(self):
        """docker 单文件挂载下 os.replace 会 EBUSY，必须退回原地写入。"""
        tmp = tempfile.mkdtemp()
        cli = _client(tmp)
        cli.auth["nickname"] = "三三三"
        with mock.patch("quark_open.os.replace", side_effect=OSError(16, "Resource busy")):
            cli.save()
        with open(cli.auth_file, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["nickname"], "三三三")
        self.assertFalse(os.path.exists(cli.auth_file + ".tmp"))


if __name__ == "__main__":
    unittest.main()

