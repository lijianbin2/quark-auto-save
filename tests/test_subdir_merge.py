# -*- coding: utf-8 -*-
"""子目录增量转存回归测试（离线，不访问网络）。

场景：分享的根目录下只有一个文件夹，真正的剧集在 文件夹/S01 里。
目标目录里已经有同名文件夹（上一次转存留下的），第二次运行时
必须进入子目录比对文件名，只补新文件 —— 以前会直接跳过整包。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from quark_auto_save import Quark  # noqa: E402


def f(name, fid, is_dir=False):
    return {"file_name": name, "fid": fid, "dir": is_dir,
            "obj_category": "" if is_dir else "video",
            "share_fid_token": "tok-" + fid}


class FakeQuark(Quark):
    """把网络请求换成本地数据，其余逻辑复用真代码。"""

    def __init__(self, share_tree, dir_tree):
        super().__init__("__uid=fake; kps=x; sign=y; vcode=z")
        self.share_tree = share_tree
        self.dir_tree = dir_tree
        self.saved = []
        self.savepath_fid = {"/": "0"}

    def get_detail(self, pwd_id, stoken, pdir_fid, _fetch_share=0, fetch_share_full_path=0):
        return {"code": 0, "data": {"list": self.share_tree.get(str(pdir_fid), [])}}

    def get_fids(self, paths):
        return [{"file_path": p, "fid": "fid:" + p} for p in paths]

    def ls_dir(self, pdir_fid, **kwargs):
        items = self.dir_tree.get(str(pdir_fid), [])
        return {"code": 0, "data": {"list": items}, "metadata": {"_total": len(items)}}

    def save_file(self, fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken):
        self.saved.append({"fids": list(fid_list), "to": to_pdir_fid})
        return {"code": 0, "data": {"task_id": "t%d" % len(self.saved)}}

    def query_task(self, task_id):
        n = len(self.saved)
        return {"code": 0, "data": {"status": 2,
                                    "save_as": {"save_as_top_fids": ["new%d" % i for i in range(n)]}}}


class TestSubdirMerge(unittest.TestCase):
    def setUp(self):
        self.share = {
            "0": [f("测试剧", "s:剧", is_dir=True)],
            "s:剧": [f("S01", "s:S01", is_dir=True)],
            "s:S01": [f("E01.mkv", "s:E01"), f("E02.mkv", "s:E02")],
        }
        self.task = {
            "taskname": "测试剧",
            "savepath": "/来自：分享",
            "pattern": "",
            "replace": "",
            "update_subdir": "",
        }

    def test_existing_folder_merges_new_files(self):
        """第二次运行：目标里已有 S01（只有 E01）→ 只补 E02。

        分享根目录只有一个文件夹时，QAS 会自动往下展一层，所以文件落在
        savepath/S01 下（不再多套一层分享文件夹名）。
        """
        dirs = {
            "fid:/来自：分享": [f("S01", "d:S01", is_dir=True)],
            "fid:/来自：分享/S01": [f("E01.mkv", "d:E01")],
        }
        acc = FakeQuark(self.share, dirs)
        tree = acc.dir_check_and_save(self.task, "pwd", "stoken", 0)
        self.assertEqual(len(acc.saved), 1, "应该只发起一次转存")
        self.assertEqual(acc.saved[0]["fids"], ["s:E02"])
        self.assertEqual(acc.saved[0]["to"], "fid:/来自：分享/S01")
        self.assertGreater(tree.size(1), 0)

    def test_nothing_new_does_not_transfer(self):
        """目标里已经齐了 → 不发起任何转存。"""
        dirs = {
            "fid:/来自：分享": [f("S01", "d:S01", is_dir=True)],
            "fid:/来自：分享/S01": [f("E01.mkv", "d:E01"), f("E02.mkv", "d:E02")],
        }
        acc = FakeQuark(self.share, dirs)
        acc.dir_check_and_save(self.task, "pwd", "stoken", 0)
        self.assertEqual(acc.saved, [])

    def test_first_run_transfers_folder(self):
        """第一次运行：目标里没有 S01 → 整包转存文件夹。"""
        acc = FakeQuark(self.share, {"fid:/来自：分享": []})
        acc.dir_check_and_save(self.task, "pwd", "stoken", 0)
        self.assertEqual(len(acc.saved), 1)
        self.assertEqual(acc.saved[0]["fids"], ["s:S01"])
        self.assertEqual(acc.saved[0]["to"], "fid:/来自：分享")


if __name__ == "__main__":
    unittest.main()
