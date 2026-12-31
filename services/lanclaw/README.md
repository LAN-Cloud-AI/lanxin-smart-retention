# LanClaw 云爪通知中心（lanxin-lanclaw）

兰芯智能保客全平台统一飞书消息通知与飞书待办网关、每日触达统计与日志审计中心，同时承载飞书长连接智能链接预览、机器人自定义底部菜单以及统一认证飞书验证码通道。

## 核心能力

### 1. 统一通知与待办网关（`/api/v1/notify/*`）
- `POST /api/v1/notify/send`：统一投递飞书私聊文本、富交互卡片（支持带签名快审按钮如「同意」「驳回」「查看详情」）、报表文件附件、群消息、群 Webhook 与飞书待办（`notify` / `todo` / `both`）。
- `POST /api/v1/notify/batch`：批量投递接口。
- `POST /api/v1/notify/todo/complete`：飞书待办统一完成闭环接口。
- `POST /api/v1/notify/card/patch`：交互卡片审批结果原地更新接口。
- `POST /api/v1/notify/resolve-phones` & `GET /api/v1/recipients/directory`：手机号统一解析飞书标识并共享缓存，界面与日志一律展示人员真实姓名、不展示明文或脱敏手机号。

### 2. 飞书长连接（`lanclaw-ws`）与回调事件（`POST /feishu/callback`）
- **后台长连接守护进程（`python -m mlanclaw.ws_runner`）**：基于官方 `lark-oapi` 持久连接飞书开放平台事件通道，与 HTTP 回调 `POST /feishu/callback`（支持 AES-256-CBC 解密、`X-Lark-Signature` 验签与 `url_verification` 握手）共用同一套核心处理器（`mlanclaw/feishu_callback.py`）。
- **智能链接预览（`url.preview.get`）**：在飞书聊天发送平台任意系统链接时（<50ms 只读响应），自动展开带品牌图标与「立即打开」按钮的实时预览卡片，覆盖全部 10 系统、单店详情、已发布全员公告（定向/草稿公告严格泛化回退防越权），车辆/车主路由严格零 PII 脱敏。
- **机器人底部三栏快捷菜单（`application.bot.menu_v6`）**：涵盖「工作台首页」（首页/公告/权限申请/权限中心）、「业务应用」（企业微信管理/区域报表/NSS/事故车/VIP）、「核心中台」（DMS 同步/兰芯联络人/门店与用户分群/LanClaw 通知/兰芯保客 MCP），点击即刻推送带直达按钮的导航卡片。

### 3. 统一认证飞书通道（`/api/v1/auth/*`）
- `POST /api/v1/auth/send-otp`：专用身份验证码飞书私聊发送接口，按白名单 `scene` 渲染卡片标题与正文（`login` → 登录验证码、`change_password` → 修改密码验证码、`bind_phone` → 更换绑定手机号验证码；未知值一律兜底 `登录验证码`），**严格不写入 `notify_logs`、不记录明文验证码、不污染每日通知统计**。
- `POST /api/v1/auth/resolve-open-id`：服务令牌鉴权的三层飞书 `open_id` 反查手机号验真接口（缓存 → 统一目录 → 飞书通讯录复核），用于飞书一键 OAuth 精准匹配既有员工账号。

### 4. Web 控制台页面（`http://127.0.0.1:9017`）
- `/`：每日 × 各业务系统通知与待办触达统计总览（支持导出 `/export/stats.xlsx`）。
- `/logs`：多维筛选通知与待办日志（仅展示接收人真实姓名，支持导出 `/export/logs.xlsx`）。
- `/systems`：全平台各系统接入状态与通知规则汇总。
- `/healthz`：健康检查接口。

## 关键环境变量摘要

| 变量 | 说明 |
|------|------|
| `LANCLAW_DB` / `LANXIN_LANCLAW_DB_PATH` | LanClaw SQLite 数据库路径（默认 `data/lanclaw.sqlite3`） |
| `LANXIN_LANCLAW_TOKEN` | 内部服务间调用 Bearer Token（保护 `/api/v1/notify/*` 与 `/api/v1/auth/*`） |
| `LANCLAW_FEISHU_APP_ID` / `LANCLAW_FEISHU_APP_SECRET` | 企业自建飞书应用凭据 |
| `LANCLAW_FEISHU_ENCRYPT_KEY` / `LANCLAW_FEISHU_VERIFICATION_TOKEN` | HTTP 回调验签与解密密钥 |
| `LANXIN_HUB_DB` | 黄页公告 SQLite 只读路径（供 `url.preview.get` 解析已发布全员公告） |
| `LANXIN_CONTACTS_EXPORT_PATH` | 兰芯联络人 `store_directory.json` 只读路径（供门店预览与姓名解析） |
| `LANXIN_MCP_DOC_URL` | 机器人菜单「兰芯保客 MCP」指南文档外链覆盖地址 |
| `LANXIN_PUBLIC_BASE_URL` | 卡片跳转基址（生产配置为 `https://<your-hostname>`，不写进仓库） |

## 本地启动与测试

```bash
# 启动 Web 控制台与接口网关
python -m mlanclaw.web --host 127.0.0.1 --port 9017

# 启动飞书长连接守护进程（接收 url.preview.get / application.bot.menu_v6）
python -m mlanclaw.ws_runner

# 运行全量单元测试
PYTHONPATH=../lanxin-1/lanxin-auth pytest -q
```
