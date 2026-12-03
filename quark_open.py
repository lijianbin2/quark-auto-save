# -*- coding: utf-8 -*-
"""
夸克网盘开放平台接入层（与「夸克网盘 Skill」官方 CLI 同源）

原项目 quark-auto-save 通过浏览器 Cookie 访问 pan.quark.cn 的私有接口；
本模块改为走夸克开放平台网关 https://open-api-drive.quark.cn：

  1. OAuth 授权码换取 access_token / refresh_token（对应 Skill 的 login）
  2. 每个请求携带 x-pan-client-id / x-pan-tm / x-pan-token 签名头
  3. access_token 过期时用 refresh_token 自动续期

对外只暴露 OpenAI 语义清晰的方法，Cookie 相关逻辑一律不再需要。
"""

import hashlib
import json
import os
import socket
import time
import uuid

import requests

BASE_URL = "https://open-api-drive.quark.cn"

CLIENT_ID = "third_party_agent"
SIGN_KEY = "cf134812e2de4032bd1cb7c3727e84b3"
AGENT_ID = "quark-auto-save"
DEFAULT_DEVICE_ID = "wild_claw"

ANON_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 "
    "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
)

# 业务错误码
ERR_TOKEN_INVALID = (11001, 31001)

TIMEOUT = 30
RETRY_TIMES = 3
# 客态接口用「短连接超时 + 长读取超时」：连接偶发失败时快速切换重试
ANON_TIMEOUT = (4, 20)
SHARE_CACHE_TTL = 600
ANON_HOSTS = ("drive-pc.quark.cn", "drive-m.quark.cn")
_share_cache = {}

# 容器里通常没有 IPv6 出口，而夸克域名同时有 AAAA 记录，
# 走 IPv6 会先卡住十几秒才回落。这里只对夸克域名强制 IPv4。
_IPV4_ONLY_SUFFIX = ("quark.cn",)
_orig_getaddrinfo = socket.getaddrinfo


def _getaddrinfo_ipv4_first(host, port, family=0, type=0, proto=0, flags=0):
    if isinstance(host, str) and any(host.endswith(s) for s in _IPV4_ONLY_SUFFIX):
        family = socket.AF_INET
    return _orig_getaddrinfo(host, port, family, type, proto, flags)


socket.getaddrinfo = _getaddrinfo_ipv4_first


class OpenApiError(Exception):
    def __init__(self, errno, message):
        self.errno = errno
        self.message = message or "未知错误"
        super().__init__(f"[{errno}] {self.message}")


class OpenApi:
    """夸克开放平台客户端：签名、令牌、文件/分享/转存操作。"""
    def __init__(self, auth_file="open_auth.json", device_name="quark-auto-save"):
        self.auth_file = auth_file
        self.device_name = device_name
        self.auth = {}
        self.session = requests.Session()
        self._dir_cache = {"/": "0"}
        self.load()

    # ------------------------------------------------------------------ 令牌
    def load(self):
        try:
            with open(self.auth_file, "r", encoding="utf-8") as f:
                self.auth = json.load(f) or {}
        except Exception:
            self.auth = {}
        self.auth.setdefault("client_device_id", self._gen_device_id())
        return self.auth

    def _gen_device_id(self):
        return "qas-" + uuid.uuid4().hex[:16]

    def save(self):
        path = os.path.abspath(self.auth_file)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        data = json.dumps(self.auth, ensure_ascii=False, indent=2)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(tmp, path)
            return
        except OSError:
            # 单文件绑定挂载（docker -v file:file）不支持 rename 覆盖，会报 EBUSY，
            # 这时退回原地写入
            try:
                os.remove(tmp)
            except OSError:
                pass
        with open(path, "w", encoding="utf-8") as f:
            f.write(data)

    @property
    def access_token(self):
        return self.auth.get("access_token", "")

    @property
    def device_id(self):
        return self.auth.get("device_id") or DEFAULT_DEVICE_ID

    @property
    def is_authorized(self):
        return bool(self.auth.get("access_token"))

    def expires_in(self):
        exp = self.auth.get("access_token_expires_at") or 0
        return max(0, int(exp / 1000 - time.time())) if exp else 0

    # ------------------------------------------------------------------ 签名
    @staticmethod
    def _sign(method, path, tm):
        raw = f"{method}&{path}&{tm}&{SIGN_KEY}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _request(self, method, path, params=None, json_body=None,
                 need_auth=True, _retry=True, timeout=None):
        method = method.upper()
        tm = str(int(time.time() * 1000))
        query = {"req_id": str(uuid.uuid4())}
        if need_auth:
            query["access_token"] = self.access_token
            query["device_id"] = self.device_id
        if params:
            query.update(params)
        headers = {
            "x-pan-client-id": CLIENT_ID,
            "x-pan-tm": tm,
            "x-pan-token": self._sign(method, path, tm),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "quark-auto-save/openapi",
        }
        resp = None
        last_err = None
        for attempt in range(RETRY_TIMES):
            try:
                resp = self.session.request(
                    method, BASE_URL + path, params=query, json=json_body,
                    headers=headers, timeout=timeout or TIMEOUT,
                )
                break
            except (requests.Timeout, requests.ConnectionError) as e:
                # 服务器到夸克偶尔抖动（实测有 30s 读超时），退避重试
                last_err = e
                time.sleep(1 + attempt)
            except Exception as e:
                raise OpenApiError(500, f"网络异常: {e}")
        if resp is None:
            raise OpenApiError(500, f"网络异常: {last_err}")
        try:
            payload = resp.json()
        except Exception:
            raise OpenApiError(resp.status_code, f"响应解析失败: {resp.text[:200]}")

        errno = payload.get("errno", 0)
        if payload.get("status") == 0 and errno == 0:
            return payload.get("data") or {}

        # access_token 失效 → 刷新后重试一次
        if need_auth and _retry and errno in ERR_TOKEN_INVALID:
            if self.refresh():
                return self._request(method, path, params, json_body, need_auth, False)

        msg = payload.get("error_info") or payload.get("agent_msg") or payload.get("msg") or ""
        raise OpenApiError(errno or payload.get("status"), msg)

    # ------------------------------------------------------------------ 授权
    def begin_auth(self):
        """生成授权页地址，返回 {authorize_page_url, page_code, device_id}"""
        body = {
            "client_device_id": self.auth.get("client_device_id"),
            "device_name": self.device_name,
            "agent_id": AGENT_ID,
            "client_id": CLIENT_ID,
            "work_dir": os.getcwd(),
        }
        data = self._request(
            "POST", "/agent/v1/get_authorize_page_url", json_body=body, need_auth=False
        )
        if data.get("device_id"):
            self.auth["device_id"] = data["device_id"]
            self.save()
        return data

    def poll_auth(self, page_code):
        """轮询授权结果，返回 agent_auth_code（未完成时为空）"""
        data = self._request(
            "GET", "/agent/v1/oauth/get_aac_by_pagecode",
            params={"page_code": page_code}, need_auth=False,
        )
        return data.get("agent_auth_code") or ""

    def exchange_auth_code(self, auth_code):
        """用授权码换取令牌对并落盘"""
        data = self._request(
            "GET", "/agent/v1/oauth/agent_auth_code",
            params={"agent_auth_code": auth_code}, need_auth=False,
        )
        if not data.get("access_token"):
            raise OpenApiError(-1, "授权码换取令牌失败")
        self.auth.update({
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token", ""),
            "access_token_expires_at": data.get("access_token_expires_at", 0),
            "refresh_token_expires_at": data.get("refresh_token_expires_at", 0),
            "device_id": data.get("device_id") or self.auth.get("device_id"),
            "user_id": data.get("user_id", ""),
            "authorized_at": int(time.time()),
        })
        self.save()
        # 顺手把昵称缓存进令牌文件，界面展示时无需每次都请求网络
        try:
            info = self.user_info()
            self.auth["nickname"] = info.get("nickname", "")
            self.auth["avatar_url"] = info.get("avatar_url", "")
            self.save()
        except OpenApiError:
            pass
        return self.auth

    def refresh(self):
        refresh_token = self.auth.get("refresh_token")
        if not refresh_token:
            return False
        try:
            data = self._request(
                "POST", "/agent/v1/oauth/access_token/rotate",
                json_body={"refresh_token": refresh_token, "device_id": self.device_id},
                need_auth=False,
            )
        except OpenApiError:
            return False
        token = data.get("access_token")
        if not token:
            return False
        self.auth.update({
            "access_token": token,
            "refresh_token": data.get("refresh_token") or refresh_token,
            "access_token_expires_at": data.get("access_token_expires_at", 0),
            "refresh_token_expires_at": data.get("refresh_token_expires_at",
                                                  self.auth.get("refresh_token_expires_at", 0)),
        })
        self.save()
        return True

    def revoke(self):
        try:
            self._request("POST", "/api/v3/oauth_access_token/revoke_auth", json_body={})
        except OpenApiError:
            pass
        self.auth = {"client_device_id": self.auth.get("client_device_id") or self._gen_device_id()}
        self.save()

    # ------------------------------------------------------------------ 账号
    def user_info(self, timeout=None):
        return self._request("GET", "/open/v1/user/info", timeout=timeout)

    def vip_info(self, timeout=None):
        return self._request("GET", "/open/v1/user/get_vip_info", timeout=timeout)

    def probe_user(self, timeout=12):
        """轻量取账号信息：user/info 偶发很慢，失败退回 vip_info（同样带昵称）"""
        last = None
        for fn in (self.user_info, self.vip_info):
            try:
                data = fn(timeout)
                if data.get("nickname"):
                    return data
            except OpenApiError as e:
                last = e
        raise last or OpenApiError(-1, "账号信息读取失败")

    # ------------------------------------------------------- 分享（客态接口）
    # 开放平台没有暴露分享详情接口，但分享的读取本身是免登录的，
    # 这里直接走夸克网盘的客态接口（不携带任何登录态 / Cookie）。
    def _anon_request(self, method, url, **kwargs):
        """客态接口：主机热备 + 退避重试。

        drive-pc 与 drive-m 是同一套接口的不同入口；实测这台服务器对
        drive-pc 的首个连接经常超时，而对 drive-m 一次就通，所以失败就切。
        """
        kwargs.setdefault("timeout", ANON_TIMEOUT)
        candidates = [url]
        for host in ANON_HOSTS[1:]:
            if ANON_HOSTS[0] in url:
                candidates.append(url.replace(ANON_HOSTS[0], host))
        last = None
        for candidate in candidates:
            for attempt in range(2):
                try:
                    return self.session.request(method, candidate, **kwargs).json()
                except (requests.Timeout, requests.ConnectionError) as e:
                    last = e
                    time.sleep(0.3 * (attempt + 1))
                except Exception as e:
                    raise OpenApiError(500, f"网络异常: {e}")
        raise OpenApiError(500, f"网络异常: {last}")

    def anon_share_meta(self, pwd_id, passcode=""):
        """客态分享元信息：{stoken, title}（带缓存）"""
        cache_key = f"{pwd_id}|{passcode or ''}"
        cached = _share_cache.get(cache_key)
        if cached and time.time() - cached[0] < SHARE_CACHE_TTL:
            return cached[1]
        url = "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token"
        body = {"pwd_id": pwd_id, "passcode": passcode or ""}
        resp = self._anon_request(
            "POST", url, params={"pr": "ucpro", "fr": "pc"}, json=body,
            headers={"content-type": "application/json", "user-agent": ANON_UA},
        )
        if resp.get("code") != 0:
            raise OpenApiError(resp.get("code", -1), resp.get("message") or "分享不可用")
        data = resp["data"]
        meta = {"stoken": data["stoken"], "title": data.get("title", "")}
        _share_cache[cache_key] = (time.time(), meta)
        return meta

    def anon_share_token(self, pwd_id, passcode=""):
        return self.anon_share_meta(pwd_id, passcode)["stoken"]

    def anon_share_page(self, pwd_id, stoken, pdir_fid="0", page=1, size=50):
        url = "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail"
        params = {
            "pr": "ucpro", "fr": "pc", "pwd_id": pwd_id, "stoken": stoken,
            "pdir_fid": str(pdir_fid or "0"), "force": "0",
            "_page": page, "_size": size, "_fetch_banner": 0, "_fetch_share": 1,
            "_fetch_total": 1, "_sort": "file_type:asc,updated_at:desc", "ver": 2,
        }
        cache_key = f"page|{pwd_id}|{pdir_fid}|{page}|{size}|{stoken[:12]}"
        cached = _share_cache.get(cache_key)
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        resp = self._anon_request(
            "GET", url, params=params, headers={"user-agent": ANON_UA}
        )
        if resp.get("code") != 0:
            raise OpenApiError(resp.get("code", -1), resp.get("message") or "分享读取失败")
        _share_cache[cache_key] = (time.time(), resp)
        return resp

    def share_saveas(self, pwd_id, stoken, fid_list=None, fid_token_list=None,
                     to_pdir_fid=None, to_pdir_path=None, save_all=False):
        body = {"pwd_id": pwd_id, "stoken": stoken}
        if save_all:
            body["save_all"] = True
        else:
            body["fid_list"] = fid_list or []
            body["fid_token_list"] = fid_token_list or []
        if to_pdir_fid:
            body["to_pdir_fid"] = str(to_pdir_fid)
        elif to_pdir_path:
            body["to_pdir_path"] = to_pdir_path
        return self._request("POST", "/open/v1/share/saveas", json_body=body)

    def archive_unarchive(self, fid, to_pdir_fid):
        return self._request("POST", "/open/v1/archive/unarchive", json_body={
            "fid": fid, "to_pdir_fid": str(to_pdir_fid),
        })

    # ------------------------------------------------------------------ 文件
    def list_dir(self, pdir_fid="0", page=1, size=50):
        body = {
            "parent_fid": str(pdir_fid or "0"),
            "page": page,
            "size": size,
        }
        return self._request("POST", "/open/v1/file/list", json_body=body)

    def walk_dir(self, pdir_fid="0"):
        """翻页取完整目录列表"""
        items, page = [], 1
        while True:
            data = self.list_dir(pdir_fid, page=page)
            batch = data.get("file_list") or data.get("list") or []
            items += batch
            if not batch or data.get("last_page") or len(batch) < 50:
                break
            page += 1
        return items

    def remember_dir(self, path, fid):
        """登记路径 → fid 映射，避免重复逐级查找"""
        if fid:
            self._dir_cache["/" + str(path).strip("/")] = fid

    def mkdir(self, dir_path, pdir_fid="0"):
        body = {"dir_path": dir_path, "pdir_fid": str(pdir_fid or "0")}
        return self._request("POST", "/open/v1/dir", json_body=body)

    def resolve_path(self, path, create=False):
        """网盘路径 → 目录 fid（逐级查找，可选自动创建）"""
        path = "/" + (path or "").strip("/")
        path = "/" + "/".join([p for p in path.split("/") if p])
        if path in self._dir_cache:
            return self._dir_cache[path]
        cur_fid, cur_path = "0", ""
        for seg in [p for p in path.split("/") if p]:
            cur_path = f"{cur_path}/{seg}"
            if cur_path in self._dir_cache:
                cur_fid = self._dir_cache[cur_path]
                continue
            found = None
            for item in self.walk_dir(cur_fid):
                name = item.get("filename") or item.get("file_name") or ""
                is_dir = str(item.get("file_type")) == "0" or item.get("dir") is True
                if is_dir and name == seg:
                    found = item.get("fid")
                    break
            if not found:
                if not create:
                    return None
                found = self.mkdir(seg, cur_fid).get("fid")
                if not found:
                    return None
            self._dir_cache[cur_path] = found
            cur_fid = found
        self._dir_cache[path] = cur_fid
        return cur_fid

    def rename(self, fid, file_name):
        return self._request("POST", "/open/v1/file/rename",
                             json_body={"fid": fid, "file_name": file_name})

    def remove(self, fid_list):
        return self._request("POST", "/open/v1/file/delete",
                             json_body={"fid_list": fid_list, "action_type": 2})

    def move(self, fid_list, to_pdir_fid):
        return self._request("POST", "/open/v1/file/move", json_body={
            "fid_list": fid_list,
            "to_pdir_fid": str(to_pdir_fid),
            "action_type": 1,
        })

    def copy(self, fid_list, to_pdir_fid):
        return self._request("POST", "/open/v1/file/copy", json_body={
            "fid_list": fid_list,
            "to_pdir_fid": str(to_pdir_fid),
        })

    def download_urls(self, fids):
        return self._request("POST", "/open/v1/file/multi_get_download_url",
                             json_body={"fids": fids})

    def file_info(self, fid):
        return self._request("GET", "/open/v1/file/info",
                             params={"fid": fid, "fetch_full_path": 1})

    # ------------------------------------------------------- 上传 / 下载（备份用）
    def upload_file(self, file_path, pdir_fid="0", file_name=None):
        """上传单个文件（秒传优先，其次分片直传），返回 fid"""
        name = file_name or os.path.basename(str(file_path))
        size = os.path.getsize(file_path)
        sha1 = hashlib.sha1()
        md5 = hashlib.md5()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                sha1.update(chunk)
                md5.update(chunk)

        pre = self._request("POST", "/open/v1/file/upload_pre", json_body={
            "file_name": name,
            "size": size,
            "sha1": sha1.hexdigest(),
            "md5": md5.hexdigest(),
            "pdir_fid": str(pdir_fid),
            "format_type": name.rsplit(".", 1)[-1] if "." in name else "",
            "same_path_file_reuse": True,
            "parallel_upload": True,
            "hash_update": False,
            "device_id": self.device_id,
        })
        if pre.get("finish") == 1 and pre.get("fid"):
            return pre["fid"]          # 秒传命中

        task_id = pre.get("task_id")
        part_size = int(pre.get("part_size") or 0) or max(size, 1)
        count = max(1, (size + part_size - 1) // part_size)
        parts = [
            {"part_number": i + 1,
             "part_size": (min(part_size, size - i * part_size) if size else 0)}
            for i in range(count)
        ]
        urls = pre.get("upload_urls") or self._request(
            "POST", "/open/v1/file/get_upload_urls",
            json_body={"task_id": task_id, "part_info_list": parts},
        ).get("upload_urls") or []

        etags = {}
        common = dict(pre.get("common_headers") or {})
        with open(file_path, "rb") as f:
            for u in urls:
                pn = int(u.get("part_number", 1))
                f.seek((pn - 1) * part_size)
                chunk = f.read(part_size)
                headers = dict(common)
                headers["Authorization"] = (u.get("signature_info") or {}).get("signature", "")
                resp = self.session.put(u["upload_url"], data=chunk, timeout=180,
                                        headers=headers)
                if not resp.ok:
                    raise OpenApiError(resp.status_code, f"分片 {pn} 上传失败: {resp.text[:160]}")
                etags[pn] = resp.headers.get("ETag") or ""   # 必须保留引号，否则 finish 报 43001
        fin = self._request("POST", "/open/v1/file/upload_finish", json_body={
            "task_id": task_id,
            "part_info_list": [{"part_number": k, "etag": v} for k, v in sorted(etags.items())],
        })
        if not fin.get("fid"):
            raise OpenApiError(-1, "上传未完成")
        return fin["fid"]

    def download_file(self, fid, save_path):
        data = self.download_urls([fid])
        items = data if isinstance(data, list) else (data.get("list") or [])
        if not items:
            raise OpenApiError(-1, "取下载地址失败")
        url = items[0].get("download_url")
        resp = self.session.get(
            url, timeout=180, stream=True,
            cookies={"x_pan_client_id": CLIENT_ID,
                     "x_pan_access_token": self.access_token},
        )
        if not resp.ok:
            raise OpenApiError(resp.status_code, "下载失败")
        with open(save_path, "wb") as f:
            for chunk in resp.iter_content(1 << 20):
                f.write(chunk)
        return save_path

    # ------------------------------------------------------------------ 任务
    def task_query(self, task_id):
        return self._request("POST", "/open/v1/task/query", json_body={"task_id": task_id})

    def task_wait(self, task_id, timeout=900, interval=1.0):
        start = time.time()
        while time.time() - start < timeout:
            data = self.task_query(task_id)
            status = data.get("status")
            if status == 2:
                return data
            if status == 3:
                raise OpenApiError(-1, data.get("message") or "任务失败")
            time.sleep(interval)
        raise OpenApiError(-1, "任务超时")


# ---------------------------------------------------------------------- CLI
def _login_cli(auth_file):
    cli = OpenApi(auth_file)
    if cli.is_authorized:
        try:
            info = cli.user_info()
            print(f"✅ 已有授权：{info.get('nickname')} (user_id={info.get('user_id')})")
            if not input("要重新授权吗？[y/N] ").lower().startswith("y"):
                return 0
        except OpenApiError:
            pass
    page = cli.begin_auth()
    print("\n请在浏览器中打开以下链接，用夸克账号完成授权：\n")
    print(page.get("authorize_page_url"))
    print("\n等待授权中……（Ctrl+C 取消）")
    code = ""
    deadline = time.time() + 600
    while time.time() < deadline:
        try:
            code = cli.poll_auth(page.get("page_code"))
        except OpenApiError as e:
            print(f"  轮询出错: {e}")
        if code:
            break
        time.sleep(2)
    if not code:
        print("❌ 授权超时")
        return 1
    cli.exchange_auth_code(code)
    info = cli.user_info()
    print(f"✅ 授权成功：{info.get('nickname')}  令牌已保存到 {auth_file}")
    return 0


def _status_cli(auth_file):
    cli = OpenApi(auth_file)
    if not cli.is_authorized:
        print("❌ 未授权")
        return 1
    info = cli.user_info()
    vip = cli.vip_info()
    print(f"昵称: {info.get('nickname')}")
    print(f"user_id: {info.get('user_id')}")
    print(f"会员: {vip.get('vip_type')}  容量: {vip.get('used')}/{vip.get('capacity')}")
    print(f"token 剩余: {cli.expires_in()} 秒")
    return 0


if __name__ == "__main__":
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else "login"
    path = sys.argv[2] if len(sys.argv) > 2 else "open_auth.json"
    if cmd == "login":
        sys.exit(_login_cli(path))
    elif cmd == "status":
        sys.exit(_status_cli(path))
    else:
        print("用法: python quark_open.py [login|status] [auth_file]")
