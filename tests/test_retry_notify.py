# -*- coding: utf-8 -*-
"""失败先重试一次、还失败才推送的回归测试（离线）。

背景：服务器到夸克偶发网络抖动，账号校验一次失败就推「cookie无效」
属于误报。现在：校验失败先重试一次（官方模式顺带刷一次令牌），
仍失败才发通知；取分享令牌同理。
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import quark_auto_save as qas  # noqa: E402
from quark_auto_save import Quark, QuarkOpen, verify_account  # noqa: E402


class FakeAccount:
    index = 1
    cookie = "__uid=fake"

    def __init__(self, results):
        self._results = list(results)
        self.calls = 0

    def init(self):
        self.calls += 1
        return self._results.pop(0) if self._results else False


class StubQuark(Quark):
    def __init__(self, stoken_results):
        super().__init__("__uid=fake")
        self._stoken_results = list(stoken_results)
        self.stoken_calls = 0

    def get_stoken(self, pwd_id, passcode=""):
        self.stoken_calls += 1
        return self._stoken_results.pop(0)

    def dir_check_and_save(self, task, pwd_id, stoken, pdir_fid="", subdir_path=""):
        from treelib import Tree
        return Tree()


TASK = {
    "taskname": "测试剧",
    "shareurl": "https://pan.quark.cn/s/abc123",
    "savepath": "/来自：分享/测试剧",
}


class TestVerifyRetry(unittest.TestCase):
    def setUp(self):
        qas.NOTIFYS.clear()
        self.sleep = mock.patch("quark_auto_save.time.sleep")
        self.sleep.start()

    def tearDown(self):
        self.sleep.stop()
        qas.NOTIFYS.clear()

    def test_retry_succeeds_no_notify(self):
        acc = FakeAccount([False, {"nickname": "三三三"}])
        self.assertTrue(verify_account(acc))
        self.assertEqual(acc.calls, 2)
        self.assertEqual(qas.NOTIFYS, [])

    def test_retry_still_fails_notifies_once_cookie_wording(self):
        acc = FakeAccount([False, False])
        self.assertFalse(verify_account(acc))
        self.assertEqual(acc.calls, 2)
        self.assertEqual(len(qas.NOTIFYS), 1)
        self.assertIn("已重试1次", qas.NOTIFYS[0])
        self.assertIn("cookie无效", qas.NOTIFYS[0])

    def test_openapi_wording_no_cookie(self):
        tmp = tempfile.mkdtemp()
        acc = QuarkOpen(os.path.join(tmp, "open_auth.json"))
        calls = {"n": 0}

        def fake_init():
            calls["n"] += 1
            return False

        acc.init = fake_init
        acc.api.refresh = lambda: True
        self.assertFalse(verify_account(acc))
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(qas.NOTIFYS), 1)
        self.assertIn("授权校验失败", qas.NOTIFYS[0])
        self.assertNotIn("cookie无效", qas.NOTIFYS[0])


class TestStokenRetry(unittest.TestCase):
    def setUp(self):
        qas.NOTIFYS.clear()
        self.sleep = mock.patch("quark_auto_save.time.sleep")
        self.sleep.start()

    def tearDown(self):
        self.sleep.stop()
        qas.NOTIFYS.clear()

    def test_stoken_retry_succeeds_no_ban_no_notify(self):
        acc = StubQuark([
            {"status": 400, "message": "网络抖动"},
            {"status": 200, "data": {"stoken": "s"}},
        ])
        task = dict(TASK)
        result = acc.do_save_task(task)
        self.assertFalse(result)
        self.assertEqual(acc.stoken_calls, 2)
        self.assertNotIn("shareurl_ban", task)
        self.assertEqual([n for n in qas.NOTIFYS if "❌" in n], [])

    def test_stoken_retry_still_fails_bans_and_notifies_once(self):
        acc = StubQuark([
            {"status": 400, "message": "分享不存在"},
            {"status": 400, "message": "分享不存在"},
        ])
        task = dict(TASK)
        acc.do_save_task(task)
        self.assertEqual(acc.stoken_calls, 2)
        self.assertEqual(task.get("shareurl_ban"), "分享不存在")
        self.assertEqual(len([n for n in qas.NOTIFYS if "❌" in n]), 1)


if __name__ == "__main__":
    unittest.main()
