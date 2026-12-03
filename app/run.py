# !/usr/bin/env python3
# -*- coding: utf-8 -*-
from flask import (
    json,
    Flask,
    url_for,
    session,
    jsonify,
    request,
    redirect,
    Response,
    render_template,
    send_from_directory,
    stream_with_context,
)
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from concurrent.futures import ThreadPoolExecutor, as_completed
from sdk.cloudsaver import CloudSaver
from sdk.pansou import PanSou
from datetime import timedelta
import subprocess
import tempfile
import requests
import hashlib
import logging
import traceback
import base64
import time
import sys
import os
import re

parent_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, parent_dir)
from quark_auto_save import Quark, Config, MagicRename
from quark_auto_save import QuarkOpen
from quark_open import OpenApi as QuarkOpenApi, OpenApiError as QuarkOpenError

print(
    r"""
   ____    ___   _____
  / __ \  /   | / ___/
 / / / / / /| | \__ \
/ /_/ / / ___ |___/ /
\___\_\/_/  |_/____/

-- Quark-Auto-Save --
 """
)
sys.stdout.flush()


def get_app_ver():
    """获取应用版本"""
    try:
        with open("build.json", "r") as f:
            build_info = json.loads(f.read())
            BUILD_SHA = build_info["BUILD_SHA"]
            BUILD_TAG = build_info["BUILD_TAG"]
    except Exception as e:
        BUILD_SHA = os.getenv("BUILD_SHA", "")
        BUILD_TAG = os.getenv("BUILD_TAG", "")
    if BUILD_TAG[:1] == "v":
        return BUILD_TAG
    elif BUILD_SHA:
        return f"{BUILD_TAG}({BUILD_SHA[:7]})"
    else:
        return "dev"


# 文件路径
PYTHON_PATH = "python3" if os.path.exists("/usr/bin/python3") else "python"
SCRIPT_PATH = os.environ.get("SCRIPT_PATH", "./quark_auto_save.py")
CONFIG_PATH = os.environ.get("CONFIG_PATH", "./config/quark_config.json")
PLUGIN_FLAGS = os.environ.get("PLUGIN_FLAGS", "")
DEBUG = os.environ.get("DEBUG", "false").lower() == "true"
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = os.environ.get("PORT", 5005)
TASK_TIMEOUT = int(os.environ.get("TASK_TIMEOUT", 1800))

config_data = {}
task_plugins_config_default = {}

app = Flask(__name__)
app.config["APP_VERSION"] = get_app_ver()
app.secret_key = "ca943f6db6dd34823d36ab08d8d6f65d"
app.config["SESSION_COOKIE_NAME"] = "QUARK_AUTO_SAVE_SESSION"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=31)
app.json.ensure_ascii = False
app.json.sort_keys = False
app.jinja_env.variable_start_string = "[["
app.jinja_env.variable_end_string = "]]"

scheduler = BackgroundScheduler()
logging.basicConfig(
    level=logging.DEBUG if DEBUG else logging.INFO,
    format="[%(asctime)s][%(levelname)s] %(message)s",
    datefmt="%m-%d %H:%M:%S",
)
# 过滤werkzeug日志输出
if not DEBUG:
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    logging.getLogger("apscheduler").setLevel(logging.ERROR)
    sys.modules["flask.cli"].show_server_banner = lambda *x: None


def gen_md5(string):
    md5 = hashlib.md5()
    md5.update(string.encode("utf-8"))
    return md5.hexdigest()


# ---------------------------------------------------------------- 接入方式
OPEN_AUTH_PATH = os.environ.get(
    "QAS_OPEN_AUTH_FILE",
    os.path.join(os.path.dirname(os.path.abspath(CONFIG_PATH)), "open_auth.json"),
)


def get_auth_mode():
    """当前接入方式：cookie（浏览器 Cookie） / openapi（官方 Skill 授权）"""
    mode = os.environ.get("QAS_AUTH_MODE") or config_data.get("auth_mode") or "cookie"
    return str(mode).lower()


def is_open_mode():
    return get_auth_mode() in ("openapi", "open", "skill")


def new_account():
    """按当前接入方式创建账号对象"""
    if is_open_mode():
        return QuarkOpen(OPEN_AUTH_PATH)
    cookies = config_data.get("cookie") or []
    if not cookies:
        raise ValueError("未配置 Cookie，且未启用官方授权接入")
    return Quark(cookies[0])


def open_api_client():
    return QuarkOpenApi(OPEN_AUTH_PATH, device_name="quark-auto-save")


# ---------------------------------------------------------------- 定时规则
def build_crontab(schedule):
    """hours/days/custom → cron，返回 (cron, err)"""
    try:
        mode = (schedule.get("mode") or "hours").strip()
        if mode == "custom":
            raw = str(schedule.get("raw") or "").strip()
            if not raw:
                return "", "请输入自定义 Cron 表达式"
            CronTrigger.from_crontab(raw)
            return raw, ""
        every = int(schedule.get("every") or 0)
        at = (schedule.get("at") or "08:00").strip()
        if mode == "days":
            if every < 1 or every > 30:
                return "", "每 N 天：天数请填 1-30"
            m = re.match(r"^(\d{1,2}):(\d{1,2})$", at)
            if not m:
                return "", "时间格式应为 HH:MM"
            hh, mm = int(m.group(1)), int(m.group(2))
            if hh > 23 or mm > 59:
                return "", "时间超出范围"
            return f"{mm} {hh} */{every} * *", ""
        if mode != "hours":
            return "", "不支持的定时模式"
        if every < 1 or every > 24:
            return "", "每 N 小时：小时数请填 1-24"
        return (f"0 */{every} * * *" if every > 1 else "0 * * * *"), ""
    except Exception as e:
        return "", f"定时设置无效：{e}"


def parse_crontab(cron):
    """常见 cron 反推回界面值，其他保留 custom/raw"""
    raw = (cron or "").strip()
    try:
        parts = raw.split()
        if len(parts) == 5:
            mm, hh, dom, month, dow = parts
            m = re.match(r"^\*/(\d+)$", dom)
            if (m and 1 <= int(m.group(1)) <= 30 and mm.isdigit() and hh.isdigit()
                    and month == "*" and dow == "*"):
                return {"mode": "days", "every": int(m.group(1)),
                        "at": f"{int(hh):02d}:{int(mm):02d}"}
            m = re.match(r"^\*/(\d+)$", hh)
            if (m and 1 <= int(m.group(1)) <= 24 and mm == "0"
                    and dom == "*" and month == "*" and dow == "*"):
                return {"mode": "hours", "every": int(m.group(1)), "at": "08:00"}
            if hh == "*" and mm == "0" and dom == "*" and month == "*" and dow == "*":
                return {"mode": "hours", "every": 1, "at": "08:00"}
    except Exception:
        pass
    if raw:
        return {"mode": "custom", "raw": raw}
    return {"mode": "hours", "every": 1, "at": "08:00"}


# ---------------------------------------------------------------- 云端备份
BACKUP_PREFIX = "qas_config_"
BACKUP_KEEP = 5


def _backup_conf():
    cb = config_data.get("cloud_backup")
    if not isinstance(cb, dict):
        cb = {}
        config_data["cloud_backup"] = cb
    cb.setdefault("dir", "_backup")
    cb.setdefault("last_backup", "")
    return cb


def _backup_dir():
    return (_backup_conf().get("dir") or "_backup").strip().strip("/") or "_backup"


def _backup_list(cli=None):
    cli = cli or open_api_client()
    fid = cli.resolve_path("/" + _backup_dir(), create=False)
    if not fid:
        return []
    out = []
    for it in cli.walk_dir(fid):
        name = it.get("filename") or ""
        if name.startswith(BACKUP_PREFIX) and name.endswith(".json"):
            out.append({"name": name, "fid": it.get("fid"),
                        "size": it.get("size"), "mtime": it.get("updated_at") or it.get("created_at")})
    out.sort(key=lambda x: x["mtime"] or 0, reverse=True)
    return out


def _backup_save():
    cli = open_api_client()
    fid = cli.resolve_path("/" + _backup_dir(), create=True)
    name = f"{BACKUP_PREFIX}{time.strftime('%Y%m%d_%H%M%S')}.json"
    tmp = os.path.join(tempfile.gettempdir(), name)
    payload = dict(config_data)
    payload.pop("webui", None)          # 不把管理密码备份到网盘
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    try:
        cli.upload_file(tmp, fid, name)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    cfg = _backup_conf()
    cfg["last_backup"] = time.strftime("%Y-%m-%d %H:%M:%S")
    Config.write_json(CONFIG_PATH, config_data)
    # 只保留最近 N 份
    files = _backup_list(cli)
    for old in files[BACKUP_KEEP:]:
        try:
            cli.remove([old["fid"]])
        except Exception:
            pass
    return {"name": name, "kept": min(len(files) or 1, BACKUP_KEEP)}


def _backup_restore(name):
    cli = open_api_client()
    files = _backup_list(cli)
    target = next((f for f in files if f["name"] == name), None)
    if not target:
        raise ValueError("云端没有这个备份文件")
    tmp = os.path.join(tempfile.gettempdir(), "qas_restore.json")
    cli.download_file(target["fid"], tmp)
    with open(tmp, "r", encoding="utf-8") as f:
        payload = json.load(f)
    if not isinstance(payload, dict) or "tasklist" not in payload:
        raise ValueError("备份文件不是有效的 QAS 配置")
    payload["webui"] = config_data.get("webui", {})
    payload.setdefault("auth_mode", get_auth_mode())
    Config.write_json(CONFIG_PATH, payload)
    return payload


def get_login_token():
    username = config_data["webui"]["username"]
    password = config_data["webui"]["password"]
    return gen_md5(f"token{username}{password}+-*/")[8:24]


def is_login():
    login_token = get_login_token()
    if session.get("token") == login_token or request.args.get("token") == login_token:
        return True
    else:
        return False


# 设置icon
@app.route("/favicon.ico")
def favicon():
    return send_from_directory(
        os.path.join(app.root_path, "static"),
        "favicon.ico",
        mimetype="image/vnd.microsoft.icon",
    )


# 登录页面
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = config_data["webui"]["username"]
        password = config_data["webui"]["password"]
        # 验证用户名和密码
        if (username == request.form.get("username")) and (
            password == request.form.get("password")
        ):
            logging.info(f">>> 用户 {username} 登录成功")
            session.permanent = True
            session["token"] = get_login_token()
            return redirect(url_for("index"))
        else:
            logging.info(f">>> 用户 {username} 登录失败")
            return render_template("login.html", message="登录失败")

    if is_login():
        return redirect(url_for("index"))
    return render_template("login.html", error=None)


# 退出登录
@app.route("/logout")
def logout():
    session.pop("token", None)
    return redirect(url_for("login"))


# 管理页面
@app.route("/")
def index():
    if not is_login():
        return redirect(url_for("login"))
    return render_template(
        "index.html",
        version=app.config["APP_VERSION"],
        plugin_flags=PLUGIN_FLAGS,
        default_savepath=config_data.get("default_savepath", "/来自：分享/TASKNAME"),
    )


# 获取配置数据
@app.route("/data")
def get_data():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    data = Config.read_json(CONFIG_PATH)
    del data["webui"]
    data["api_token"] = get_login_token()
    data["task_plugins_config_default"] = task_plugins_config_default
    data["auth_mode"] = get_auth_mode()
    data["open_auth"] = open_auth_status()
    data["schedule"] = parse_crontab(data.get("crontab", ""))
    data["last_run"] = data.get("last_run", {})
    data["cloud_backup"] = data.get("cloud_backup") or {"dir": "_backup", "last_backup": ""}
    return jsonify({"success": True, "data": data})


def open_auth_status(verify=False):
    """官方授权状态（默认读本地缓存，不阻塞管理页加载）"""
    try:
        cli = open_api_client()
        if not cli.is_authorized:
            return {"authorized": False}
        status = {
            "authorized": True,
            "device_id": cli.device_id,
            "expires_in": cli.expires_in(),
            "nickname": cli.auth.get("nickname", ""),
            "user_id": cli.auth.get("user_id", ""),
        }
        exp = (cli.auth.get("refresh_token_expires_at")
               or cli.auth.get("access_token_expires_at") or 0)
        if exp:
            expire_at = time.localtime(exp / 1000)
            status["expires_at"] = time.strftime("%Y-%m-%d", expire_at)
            status["days_left"] = max(0, int((exp / 1000 - time.time()) // 86400))
        if verify:
            try:
                info = cli.probe_user()
                nickname = info.get("nickname") or status["nickname"]
                status["nickname"] = nickname
                status["user_id"] = info.get("user_id") or status["user_id"]
                status["verified"] = True
                # 校验成功就把昵称缓存进令牌文件，后续打开页面不再请求网络
                if nickname and nickname != cli.auth.get("nickname"):
                    cli.auth["nickname"] = nickname
                    cli.save()
            except QuarkOpenError as e:
                status["error"] = e.message
        return status
    except Exception as e:
        return {"authorized": False, "error": str(e)}


@app.route("/open_auth")
def open_auth_page():
    """夸克官方授权引导页"""
    if not is_login():
        return redirect(url_for("login"))
    return render_template("open_auth.html")


@app.route("/api/diag/probe", methods=["POST"])
def api_diag_probe():
    """登录后可用的连通性探测：POST {"url": "...", "method": "GET"}"""
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    url = (request.json or {}).get("url", "")
    if not url.startswith("http"):
        return jsonify({"success": False, "message": "url 不合法"})
    import time as _time

    result = {"url": url, "ip": {}, "attempts": []}
    import socket

    host = url.split("/")[2]
    for family, label in ((socket.AF_INET, "ipv4"), (socket.AF_INET6, "ipv6")):
        try:
            infos = socket.getaddrinfo(host, 443, family, socket.SOCK_STREAM)
            result["ip"][label] = sorted({i[4][0] for i in infos})[:3]
        except Exception as e:
            result["ip"][label] = f"解析失败: {e}"
    for timeout in (5, 10):
        start = _time.time()
        try:
            resp = requests.get(url, timeout=timeout, headers={"User-Agent": "diag"})
            result["attempts"].append({
                "timeout": timeout, "ok": True, "status": resp.status_code,
                "elapsed": round(_time.time() - start, 2),
                "body": resp.text[:120],
            })
            break
        except Exception as e:
            result["attempts"].append({
                "timeout": timeout, "ok": False,
                "elapsed": round(_time.time() - start, 2), "error": str(e)[:160],
            })
    return jsonify({"success": True, "data": result})


@app.route("/api/backup/list")
def api_backup_list():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        return jsonify({"success": True, "data": {
            "dir": _backup_dir(), "files": _backup_list(),
            "last_backup": _backup_conf().get("last_backup", ""),
        }})
    except QuarkOpenError as e:
        return jsonify({"success": False, "message": e.message})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


@app.route("/api/backup/save", methods=["POST"])
def api_backup_save():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        info = _backup_save()
        logging.info(f">>> 配置已备份到网盘 {info['name']}")
        return jsonify({"success": True, "data": info})
    except QuarkOpenError as e:
        return jsonify({"success": False, "message": e.message})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


@app.route("/api/backup/restore", methods=["POST"])
def api_backup_restore():
    global config_data
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    name = (request.json or {}).get("name", "")
    if not name:
        return jsonify({"success": False, "message": "缺少备份文件名"})
    try:
        payload = _backup_restore(name)
        config_data = payload
        reload_tasks()
        logging.info(f">>> 已从云端备份恢复配置：{name}")
        return jsonify({"success": True, "message": f"已恢复 {name}"})
    except QuarkOpenError as e:
        return jsonify({"success": False, "message": e.message})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


@app.route("/api/open_auth/status")
def api_open_auth_status():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    verify = request.args.get("verify", "") in ("1", "true", "yes")
    return jsonify({"success": True, "data": open_auth_status(verify=verify)})


@app.route("/api/open_auth/begin", methods=["POST"])
def api_open_auth_begin():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        page = open_api_client().begin_auth()
        return jsonify({"success": True, "data": page})
    except QuarkOpenError as e:
        return jsonify({"success": False, "message": e.message})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


@app.route("/api/open_auth/poll", methods=["POST"])
def api_open_auth_poll():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    page_code = (request.json or {}).get("page_code", "")
    if not page_code:
        return jsonify({"success": False, "message": "缺少 page_code"})
    try:
        cli = open_api_client()
        code = cli.poll_auth(page_code)
        if not code:
            return jsonify({"success": True, "data": {"done": False}})
        cli.exchange_auth_code(code)
        logging.info(">>> 夸克官方授权成功")
        return jsonify({"success": True, "data": {"done": True, "status": open_auth_status()}})
    except QuarkOpenError as e:
        return jsonify({"success": False, "message": e.message})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


@app.route("/api/open_auth/switch", methods=["POST"])
def api_open_auth_switch():
    global config_data
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    mode = (request.json or {}).get("mode", "openapi").lower()
    config_data["auth_mode"] = "openapi" if mode in ("openapi", "open", "skill") else "cookie"
    Config.write_json(CONFIG_PATH, config_data)
    reload_tasks()
    logging.info(f">>> 接入方式切换为 {config_data['auth_mode']}")
    return jsonify({"success": True, "data": {"auth_mode": config_data["auth_mode"]}})


@app.route("/api/open_auth/logout", methods=["POST"])
def api_open_auth_logout():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        open_api_client().revoke()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


# 更新数据
@app.route("/update", methods=["POST"])
def update():
    global config_data
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    # 使用允许列表防止批量赋值攻击
    allowed_keys = ["cookie", "crontab", "push_config", "tasklist",
                    "magic_regex", "plugins", "source", "auth_mode", "cloud_backup"]
    payload = dict(request.json or {})
    # 友好的定时设置 → crontab
    if payload.get("schedule"):
        cron, err = build_crontab(payload.pop("schedule"))
        if err:
            return jsonify({"success": False, "message": err}), 400
        payload["crontab"] = cron
    for key, value in payload.items():
        if key in allowed_keys:
            config_data.update({key: value})
    Config.write_json(CONFIG_PATH, config_data)
    # 重新加载任务
    if reload_tasks():
        logging.info(f">>> 配置更新成功")
        return jsonify({"success": True, "message": "配置更新成功"})
    else:
        logging.info(f">>> 配置更新失败")
        return jsonify({"success": False, "message": "配置更新失败"})


# 处理运行脚本请求
@app.route("/run_script_now", methods=["POST"])
def run_script_now():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    tasklist = request.json.get("tasklist", [])
    command = [PYTHON_PATH, "-u", SCRIPT_PATH, CONFIG_PATH]
    logging.info(
        f">>> 手动运行任务 [{tasklist[0].get('taskname') if len(tasklist)>0 else 'ALL'}] 开始执行..."
    )

    def generate_output():
        # 设置环境变量
        process_env = os.environ.copy()
        process_env["PYTHONIOENCODING"] = "utf-8"
        if request.json.get("quark_test"):
            process_env["QUARK_TEST"] = "true"
            process_env["COOKIE"] = json.dumps(
                request.json.get("cookie", []), ensure_ascii=False
            )
            process_env["PUSH_CONFIG"] = json.dumps(
                request.json.get("push_config", {}), ensure_ascii=False
            )
            # 官方授权模式下透传令牌文件路径
            if is_open_mode():
                process_env["QAS_AUTH_MODE"] = "openapi"
                process_env["QAS_OPEN_AUTH_FILE"] = OPEN_AUTH_PATH
        if tasklist:
            process_env["TASKLIST"] = json.dumps(tasklist, ensure_ascii=False)
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=process_env,
        )
        try:
            for line in iter(process.stdout.readline, ""):
                logging.info(line.strip())
                yield f"data: {line}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            process.stdout.close()
            process.wait()

    return Response(
        stream_with_context(generate_output()),
        content_type="text/event-stream;charset=utf-8",
    )


@app.route("/task_suggestions")
def get_task_suggestions():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    query = request.args.get("q", "").lower()
    deep = request.args.get("d", "").lower()
    cs_data = config_data.get("source", {}).get("cloudsaver", {})
    ps_data = config_data.get("source", {}).get("pansou", {})

    def cs_search():
        if (
            cs_data.get("server")
            and cs_data.get("username")
            and cs_data.get("password")
        ):
            cs = CloudSaver(cs_data.get("server"))
            cs.set_auth(
                cs_data.get("username", ""),
                cs_data.get("password", ""),
                cs_data.get("token", ""),
            )
            search = cs.auto_login_search(query)
            if search.get("success"):
                if search.get("new_token"):
                    cs_data["token"] = search.get("new_token")
                    Config.write_json(CONFIG_PATH, config_data)
                search_results = cs.clean_search_results(search.get("data"))
                return search_results
        return []

    def ps_search():
        if ps_data.get("server"):
            ps = PanSou(ps_data.get("server"))
            return ps.search(query, deep == "1")
        return []

    try:
        search_results = []
        with ThreadPoolExecutor(max_workers=3) as executor:
            features = []
            if str(cs_data.get("enable", "true")).lower() == "true":
                features.append(executor.submit(cs_search))
            if str(ps_data.get("enable", "true")).lower() == "true":
                features.append(executor.submit(ps_search))
            for future in as_completed(features):
                result = future.result()
                search_results.extend(result)

        # 按时间排序并去重
        results = []
        link_array = []
        search_results.sort(key=lambda x: x.get("datetime", ""), reverse=True)
        for item in search_results:
            url = item.get("shareurl", "")
            if url != "" and url not in link_array:
                link_array.append(url)
                results.append(item)

        return jsonify({"success": True, "data": results})
    except Exception as e:
        return jsonify({"success": True, "message": f"error: {str(e)}"})


@app.route("/get_share_detail", methods=["POST"])
def get_share_detail():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    shareurl = request.json.get("shareurl", "")
    stoken = request.json.get("stoken", "")
    account = new_account()
    pwd_id, passcode, pdir_fid, paths = account.extract_url(shareurl)
    share_title = ""
    if not stoken:
        get_stoken = account.get_stoken(pwd_id, passcode)
        if get_stoken.get("status") == 200:
            stoken = get_stoken["data"]["stoken"]
            share_title = (get_stoken.get("data") or {}).get("title", "")
        else:
            return jsonify(
                {"success": False, "data": {"error": get_stoken.get("message")}}
            )
    share_detail = account.get_detail(
        pwd_id, stoken, pdir_fid, _fetch_share=1, fetch_share_full_path=1
    )

    if share_detail.get("code") != 0:
        return jsonify(
            {"success": False, "data": {"error": share_detail.get("message")}}
        )

    data = share_detail["data"]
    data["paths"] = [
        {"fid": i["fid"], "name": i["file_name"]}
        for i in share_detail["data"].get("full_path", [])
    ] or paths
    data["stoken"] = stoken
    # 分享标题：子目录分享链接下接口可能不返回 share 元信息，做兜底，
    # 否则前端拿空标题去替换 TASKNAME，保存路径会变成 /来自：分享/
    share_meta = data.get("share") or {}
    if not share_meta.get("title"):
        share_meta["title"] = share_title or (
            data["paths"][-1]["name"] if data["paths"] else ""
        )
        data["share"] = share_meta

    # 过滤 01x.mp4 类型无效视频格式
    if os.getenv("FILTER_INVALID_VIDEO", "true") == "true":
        for share_file in data["list"]:
            if (
                share_file["file_name"].lower().endswith((".mp4", ".mkv"))
                and not share_file["dir"]
                and share_file["obj_category"] != "video"
            ):
                return jsonify({"success": False, "data": {"error": "无效视频格式"}})

    # 正则处理预览
    def preview_regex(data):
        task = request.json.get("task", {})
        magic_regex = request.json.get("magic_regex", {})
        mr = MagicRename(magic_regex)
        mr.set_taskname(task.get("taskname", ""))
        account = new_account()
        get_fids = account.get_fids([task.get("savepath", "")])
        if get_fids:
            dir_file_list = account.ls_dir(get_fids[0]["fid"])["data"]["list"]
            dir_filename_list = [dir_file["file_name"] for dir_file in dir_file_list]
        else:
            dir_file_list = []
            dir_filename_list = []

        pattern, replace = mr.magic_regex_conv(
            task.get("pattern", ""), task.get("replace", "")
        )
        for share_file in data["list"]:
            search_pattern = (
                task["update_subdir"]
                if share_file["dir"] and task.get("update_subdir")
                else pattern
            )
            if re.search(search_pattern, share_file["file_name"]):
                # 文件名重命名，目录不重命名
                file_name_re = (
                    share_file["file_name"]
                    if share_file["dir"]
                    else mr.sub(pattern, replace, share_file["file_name"])
                )
                if file_name_saved := mr.is_exists(
                    file_name_re,
                    dir_filename_list,
                    (task.get("ignore_extension") and not share_file["dir"]),
                ):
                    share_file["file_name_saved"] = file_name_saved
                else:
                    share_file["file_name_re"] = file_name_re

        # 文件列表排序
        if re.search(r"\{I+\}", replace):
            mr.set_dir_file_list(dir_file_list, replace)
            mr.sort_file_list(data["list"])

    if request.json.get("task"):
        preview_regex(data)

    return jsonify({"success": True, "data": data})


@app.route("/get_savepath_detail")
def get_savepath_detail():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        if fid := request.args.get("fid", None):
            file_list = _get_file_list(fid=fid)
        elif path := request.args.get("path", "/"):
            file_list = _get_file_list(path=path)
        return jsonify({"success": True, "data": file_list})
    except Exception as e:
        return jsonify({"success": False, "data": {"error": str(e)}})


def _get_file_list(fid: str = None, path: str = None):
    account = new_account()
    paths = []
    if path and not fid:
        path = re.sub(r"/+", "/", path)
        if path == "/":
            fid = 0
        else:
            dir_names = path.split("/")
            if dir_names[0] == "":
                dir_names.pop(0)
            path_fids = []
            current_path = ""
            for dir_name in dir_names:
                current_path += "/" + dir_name
                path_fids.append(current_path)
            if get_fids := account.get_fids(path_fids):
                fid = get_fids[-1]["fid"]
                paths = [
                    {"fid": get_fid["fid"], "name": dir_name}
                    for get_fid, dir_name in zip(get_fids, dir_names)
                ]
            else:
                raise FileNotFoundError("获取fid失败")
    file_list = {
        "fid": fid,
        "list": account.ls_dir(fid)["data"]["list"],
        "paths": paths,
    }
    return file_list


def _path_to_fid(path):
    """根据路径获取文件的fid"""
    if not path:
        raise ValueError("路径不能为空")
    path = re.sub(r"/+", "/", path)
    if path == "/":
        return 0
    file_list = _get_file_list(None, os.path.dirname(path))
    for file in file_list["list"]:
        if file["file_name"] == os.path.basename(path):
            return file["fid"]
    raise FileNotFoundError(f"未找到文件: {path}")


@app.route("/delete_file", methods=["POST"])
def delete_file():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        fid = request.json.get("fid") or _path_to_fid(request.json.get("path"))
        if fid:
            account = new_account()
            response = account.delete([fid])
            response["success"] = response["code"] == 0
            return jsonify(response)
        else:
            raise ValueError("缺失必要字段: fid 或 path")
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


@app.route("/rename_file", methods=["POST"])
def rename_file():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        fid = request.json.get("fid") or _path_to_fid(request.json.get("path"))
        file_name = request.json.get("file_name")
        if fid and file_name:
            account = new_account()
            response = account.rename(fid, file_name)
            response["success"] = response["code"] == 0
            return jsonify(response)
        else:
            raise ValueError("缺失必要字段: fid, file_name")
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


# 添加任务接口
@app.route("/api/add_task", methods=["POST"])
def add_task():
    global config_data
    # 验证token
    if not is_login():
        return jsonify({"success": False, "code": 1, "message": "未登录"}), 401
    # 必选字段
    request_data = request.json
    required_fields = ["taskname", "shareurl", "savepath"]
    for field in required_fields:
        if field not in request_data or not request_data[field]:
            return (
                jsonify(
                    {"success": False, "code": 2, "message": f"缺少必要字段: {field}"}
                ),
                400,
            )
    if not request_data.get("addition"):
        request_data["addition"] = task_plugins_config_default
    # 添加任务
    config_data["tasklist"].append(request_data)
    Config.write_json(CONFIG_PATH, config_data)
    logging.info(f">>> 通过API添加任务: {request_data['taskname']}")
    return jsonify(
        {"success": True, "code": 0, "message": "任务添加成功", "data": request_data}
    )


# 定时任务执行的函数
def run_python(args):
    logging.info(f">>> 定时运行任务")
    try:
        result = subprocess.run(
            f"{PYTHON_PATH} {args}",
            shell=True,
            timeout=TASK_TIMEOUT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        # 输出执行日志
        if result.stdout:
            for line in result.stdout.strip().split("\n"):
                if line.strip():
                    logging.info(line)

        if result.returncode == 0:
            logging.info(f">>> 任务执行成功")
        else:
            logging.error(f">>> 任务执行失败，返回码: {result.returncode}")
            if result.stderr:
                logging.error(f"错误信息: {result.stderr[:500]}")
    except subprocess.TimeoutExpired as e:
        logging.error(f">>> 任务执行超时(>{TASK_TIMEOUT}s)，强制终止")
    except Exception as e:
        logging.error(f">>> 任务执行异常: {str(e)}")
        logging.error(traceback.format_exc())
    finally:
        # 确保函数能够正常返回
        logging.debug(f">>> run_python 函数执行完成")


# 重新加载任务
def reload_tasks():
    # 读取定时规则
    if crontab := config_data.get("crontab"):
        if scheduler.state == 1:
            scheduler.pause()  # 暂停调度器
        trigger = CronTrigger.from_crontab(crontab)
        scheduler.remove_all_jobs()
        scheduler.add_job(
            run_python,
            trigger=trigger,
            args=[f"{SCRIPT_PATH} {CONFIG_PATH}"],
            id=SCRIPT_PATH,
            max_instances=1,  # 最多允许1个实例运行
            coalesce=True,  # 合并错过的任务，避免堆积
            misfire_grace_time=300,  # 错过任务的宽限期(秒)，超过则跳过
            replace_existing=True,  # 替换已存在的同ID任务
        )
        if scheduler.state == 0:
            scheduler.start()
        elif scheduler.state == 2:
            scheduler.resume()
        scheduler_state_map = {0: "停止", 1: "运行", 2: "暂停"}
        logging.info(">>> 重载调度器")
        logging.info(f"调度状态: {scheduler_state_map[scheduler.state]}")
        logging.info(f"定时规则: {crontab}")
        logging.info(f"现有任务: {scheduler.get_jobs()}")
        return True
    else:
        logging.info(">>> no crontab")
        return False


def init():
    global config_data, task_plugins_config_default
    logging.info(">>> 初始化配置")
    # 检查配置文件是否存在
    if not os.path.exists(CONFIG_PATH):
        if not os.path.exists(os.path.dirname(CONFIG_PATH)):
            os.makedirs(os.path.dirname(CONFIG_PATH))
        with open("quark_config.json", "rb") as src, open(CONFIG_PATH, "wb") as dest:
            dest.write(src.read())

    # 读取配置
    config_data = Config.read_json(CONFIG_PATH)
    Config.breaking_change_update(config_data)
    if not config_data.get("magic_regex"):
        config_data["magic_regex"] = MagicRename().magic_regex

    # 默认管理账号
    config_data["webui"] = {
        "username": os.environ.get("WEBUI_USERNAME")
        or config_data.get("webui", {}).get("username", "admin"),
        "password": os.environ.get("WEBUI_PASSWORD")
        or config_data.get("webui", {}).get("password", "admin123"),
    }

    # 默认定时规则
    if not config_data.get("crontab"):
        config_data["crontab"] = "0 8,18,20 * * *"

    # 初始化插件配置
    _, plugins_config_default, task_plugins_config_default = Config.load_plugins()
    for name, config in plugins_config_default.items():
        for key, value in config.items():
            config[key] = (
                config_data.setdefault("plugins", {})
                .setdefault(name, {})
                .get(key, value)
            )
    config_data["plugins"] = plugins_config_default

    # 更新配置
    Config.write_json(CONFIG_PATH, config_data)


if __name__ == "__main__":
    init()
    reload_tasks()
    logging.info(">>> 启动Web服务")
    logging.info(f"运行在: http://{HOST}:{PORT}")
    app.run(
        debug=DEBUG,
        host=HOST,
        port=PORT,
    )
