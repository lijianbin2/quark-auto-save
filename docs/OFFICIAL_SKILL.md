# 夸克官方 Skill（开放平台 OAuth）接入

本项目默认用浏览器 Cookie 访问夸克网盘私有接口。本分支新增一种接入方式：
走**夸克网盘官方 Skill 同源的开放平台接口**（`open-api-drive.quark.cn`），
用 OAuth 授权码换取令牌，请求带 `x-pan-token` 签名，**不再需要 Cookie**。

## 为什么可以不用 Cookie

| 能力 | 原来 | 现在 |
| --- | --- | --- |
| 登录态 | 手工复制浏览器 Cookie | OAuth 授权码 → access_token + refresh_token（自动续期） |
| 分享读取 | 带 Cookie 的 `share/sharepage/*` | 客态接口（本来就不需要登录） |
| 转存/文件操作 | `1/clouddrive/*` 私有接口 | `open/v1/*` 开放平台接口（签名鉴权） |

## 启用

配置文件 `quark_config.json`：

```json
{
  "auth_mode": "openapi",
  "cookie": []
}
```

或用环境变量强制：`QAS_AUTH_MODE=openapi`、`QAS_OPEN_AUTH_FILE=/app/config/open_auth.json`。

首次授权二选一：

1. WebUI 打开 `/open_auth`，点「开始授权」→ 浏览器完成授权 → 自动回填；
2. 命令行：`python quark_open.py login config/open_auth.json`。

令牌保存在 `open_auth.json`（与配置文件同目录），`access_token` 失效时自动用 `refresh_token` 续期。

## 行为差异

| 功能 | 说明 |
| --- | --- |
| 每日签到 | 开放平台无接口，直接跳过 |
| 回收站彻底删除 | 无接口，「重存模式」只删到回收站 |
| 自动解压 `auto_unarchive` | 无解压接口，建议 `PLUGIN_FLAGS=-auto_unarchive` |
| 转存 / 重命名 / 子目录 / 插件 | 与 Cookie 模式一致 |

## 实现

- `quark_open.py`：开放平台客户端（签名、OAuth、文件/分享/转存/任务、目录路径解析）
- `quark_auto_save.py`：`QuarkOpen(Quark)`，返回值结构刻意与 Cookie 版一致，上层逻辑与插件零改动
- `app/run.py` + `app/templates/open_auth.html`：`new_account()` 账号工厂与授权引导页
- `tests/test_quark_open.py`：离线单测（签名、路径解析、分页、错误处理）

```bash
python -m unittest discover -s tests -v
```
