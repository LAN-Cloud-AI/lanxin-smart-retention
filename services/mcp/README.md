# lanxin-mcp（兰芯保客 MCP）

兰芯智能保客平台 OAuth 2.0 鉴权 MCP（Model Context Protocol）服务端。将平台全部 10 个核心中台与业务系统的查询能力（以及面向超级管理员的受控写能力）以标准化 MCP 协议安全暴露给 AI 客户端。

## 核心架构

- **传输协议**：Streamable HTTP，挂载 `/mcp`，`stateless_http=True`、`json_response=True`，健康检查 `GET /healthz` 返回 `{"ok": true, "service": "lanxin-mcp"}`。
- **内置标准 OAuth 2.0 授权服务器 + 双验签（`DualTokenVerifier`）**：
  - 当配置 `LANXIN_AUTH_SSO_SECRET` 时自动启用内置 OAuth 2.0 AS：
    - RFC 9728 Protected Resource Metadata：`/.well-known/oauth-protected-resource/mcp` 与根路径别名 `/.well-known/oauth-protected-resource`；
    - RFC 8414 Authorization Server Metadata：`/.well-known/oauth-authorization-server`、`/mcp` 与 `/.well-known/openid-configuration`；
    - RFC 7591 动态客户端注册：`POST /mcp/oauth/register`（`0600` 原子持久化，仅放行回环地址、HTTPS 与主流桌面 AI 客户端 scheme）；
    - Authorization Code + PKCE `S256`：`GET/POST /mcp/oauth/authorize` 直接复用统一网关 `lx_sso` 登录态与撤销表（未登录 302 跳转 `/_auth/login`，未完成首次设密 `npw=True` 302 跳转 `/_auth/set-password`，登录态渲染带 CSRF 防护的确认授权页）；
    - 令牌签发、轮换与撤销：`POST /mcp/oauth/token`（签发 12 小时 HS256 JWT，签名密钥由 `LANXIN_AUTH_SSO_SECRET` 独立派生；支持 30 天轮换 Refresh Token）与 `POST /mcp/oauth/revoke`。
  - 同时 100% 向下兼容 Casdoor RS256 JWKS Token（`DualTokenVerifier` 自动按算法头分流并严格校验 `iss`/`aud`/`exp`/`nbf`/`owner`/禁用状态/撤销文件）。
- **五级角色实时同权（`permissions-policy.json`）**：
  - 每次调用均实时读取 `LANXIN_AUTH_POLICY_FILE`（文件损坏或为符号链接时 fail-closed 降级为 `user` + 空系统集），权限与用户在 Web 工作台中的实际权限完全一致；
  - 除超级管理员外，**其余全部 4 类角色在 MCP 中均为严格只读（0 个写工具）**，写工具对非超管在 `tools/list` 中完全隐藏且在调用入口双重拦截；
  - `store`（门店）角色在全部门店/单车/单客/工单/客户群工具中强制锁定所绑定的 `store_codes`（跨店查询拒绝，空绑定返回 0 行绝不回退全量）；
  - `user`（用户）角色禁止下钻单车、单客、在修工单、客户群明细与定向公告。
- **数据安全与隐私口径**：
  - 全部读工具均以只读方式访问各系统 SQLite / 数据快照，不写任何业务库；
  - 全部 10 个超级管理员写工具均通过本机环回 HTTP 转发至目标系统已有鉴权写接口（携带短效 60s 内部超管 `lx_sso` + `Origin` + `X-Forwarded-Host`），完整经过下游校验与审计，**严禁直写其他系统 SQLite**；
  - **脱敏规则**：仅对 11 位中国大陆手机号与 18 位身份证号脱敏；员工一律展示真实姓名、绝不暴露手机号或 `open_id`；`cleaner_groups` 绝不暴露 `room_id`/`wr...` 内部群标识；
  - 结构化 JSONL 审计日志强制 `0600` 权限且拒绝符号链接，不记录 JWT 原文、密钥或敏感凭据。

## 五级角色权限矩阵

| 角色 | 角色标识 | 典型可见工具数 | 权限范围说明 |
| --- | --- | --- | --- |
| 超级管理员 | `admin` | 39（29 只读 + 10 写） | 全 10 系统完整读取 + 10 项全系统受控写工具 |
| 只读管理员 | `readonly_admin` | 29（0 写） | 全 10 系统只读查询，零写工具 |
| 督导 | `supervisor` | 26（0 写，随模板实时变化） | 按模板/个人配置开放系统只读查询，不含未开通中台管理与写工具 |
| 门店 | `store` | 21（0 写，随模板实时变化） | 按开放系统只读查询，且全部门店/单客/单车/工单/客户群严格行级锁定本店 |
| 用户 | `user` | 10（0 写，随模板实时变化） | 仅可查看已开通系统汇总、基础门店目录、全员公开公告与本人权限申请，禁调明细工具 |

## 全量工具列表（39 个：29 只读 + 10 超管专属写工具）

### 1. 通用身份与门户公告 / 权限申请（4 只读 + 4 写）

| 工具 | 类型 | 最低角色 | 说明 |
| --- | --- | --- | --- |
| `whoami` | 只读 | `user` | 返回当前身份、角色群体、管辖区域、绑定门店、开放系统及 `mcp_write_enabled` 状态 |
| `hub_list_announcements` | 只读 | `user` | 分页查询当前用户可见的已发布系统公告（自动按受众隔离） |
| `hub_get_announcement` | 只读 | `user` | 按公告编号查看完整内容与附件清单（严格校验可见范围） |
| `hub_list_access_requests` | 只读 | `user` | 查询权限申请记录（非超管仅看本人提交记录，超管可看全量） |
| `admin_publish_announcement` | 写 | `admin` | 【仅超管】在控制台黄页发布或更新系统公告（支持全体/按角色/指定人及置顶/弹窗/飞书推送） |
| `admin_recall_announcement` | 写 | `admin` | 【仅超管】撤回、重新发布、置顶或删除黄页公告 |
| `admin_review_access_request` | 写 | `admin` | 【仅超管】审批员工只读权限申请（`approve` / `reject`） |
| `admin_update_account_permissions` | 写 | `admin` | 【仅超管】修改账号角色群体、管辖区域、绑定门店或自定义开放系统 |

### 2. 兰芯联络人 & 跨系统门店目录（3 只读 + 1 写）

| 工具 | 类型 | 最低角色 | 说明 |
| --- | --- | --- | --- |
| `list_stores` | 只读 | `user` | 分页查询在网标准门店清单（`store` 角色仅返回已绑定门店） |
| `get_store` | 只读 | `user` | 按店代码或名称查询单个门店基础资料与联络人（`store` 角色跨店拒绝） |
| `list_supervisors` | 只读 | `user` | 查询售后区域服务督导汇总清单（仅展示姓名，不暴露手机号） |
| `admin_update_store_contact` | 写 | `admin` | 【仅超管】在兰芯联络人中台更新指定门店基础资料或联络人 |

### 3. 区域报表（4 只读 + 1 写）

| 工具 | 类型 | 最低角色 | 说明 |
| --- | --- | --- | --- |
| `report_snapshots` | 只读 | `user` | 查询区域报表可用快照日期清单 |
| `report_summary` | 只读 | `user` | 查询区域报表汇总视图（白名单清洗内部字段） |
| `report_detail` | 只读 | `store` | 查询首保/二保/新保/续保/任务/备件明细（`user` 禁用，`store` 角色锁定本店） |
| `report_exemptions` | 只读 | `store` | 查询豁免/剔除申请记录（`store` 角色仅看本店） |
| `admin_review_report_exemption` | 写 | `admin` | 【仅超管】审批区域报表豁免/剔除申请并自动触发受影响快照重算 |

### 4. 门店与用户分群（5 只读 + 2 写）

| 工具 | 类型 | 最低角色 | 说明 |
| --- | --- | --- | --- |
| `get_store_profile` | 只读 | `user` | 查询单店总档案或分页检索门店档案（`store` 角色仅限本店） |
| `get_vehicle_profile` | 只读 | `store` | 按 VIN 查询车辆档案及关联人/分群（`user` 禁用，`store` 角色仅限本店车辆） |
| `get_owner_profile` | 只读 | `store` | 按客户编号或关键字查询车主档案（`user` 禁用，`store` 角色仅限本店车主） |
| `list_user_cohorts` | 只读 | `user` | 列出用户分群清单；`user` 仅看汇总不可下钻人/车单客明细，`store` 明细锁定本店 |
| `list_store_mappings` | 只读 | `supervisor` | 查询「门店关联」原始店名到标准门店映射记录 |
| `admin_set_store_mapping` | 写 | `admin` | 【仅超管】设置原始门店名称到标准门店编码的关联映射 |
| `admin_create_cohort` | 写 | `admin` | 【仅超管】新建手动门店分群 |

### 5. NSS 问卷提醒 & VIP 保养提醒（6 只读）

| 工具 | 类型 | 最低角色 | 说明 |
| --- | --- | --- | --- |
| `nss_status` | 只读 | `user` | 查询 NSS 问卷提醒同步与发送汇总状态 |
| `nss_weekly_reports` | 只读 | `store` | 查询 NSS 周报文件清单 |
| `nss_sent_log` | 只读 | `store` | 查询 NSS 发送记录（`store` 角色锁定本店） |
| `vip_status` | 只读 | `user` | 查询 VIP 保养提醒缓存、任务与运行汇总状态 |
| `vip_customers` | 只读 | `store` | 查询 VIP 客户清单（`store` 角色锁定本店） |
| `vip_recipients` | 只读 | `supervisor` | 查询 VIP 提醒收件人汇总（仅姓名，不含敏感凭据） |

### 6. 事故车提醒 & 企业微信管理（4 只读 + 1 写）

| 工具 | 类型 | 最低角色 | 说明 |
| --- | --- | --- | --- |
| `accident_summary` | 只读 | `user` | 查询事故车在修与超期汇总统计（`store` 角色仅统计本店） |
| `accident_orders` | 只读 | `store` | 分页查询事故车在修/超期工单明细（`user` 禁用，`store` 角色锁定本店） |
| `cleaner_summary` | 只读 | `user` | 查询企业微信门店客户群覆盖与超时回复汇总（`store` 角色仅统计本店） |
| `cleaner_groups` | 只读 | `store` | 分页查询门店客户群清单（`user` 禁用，`store` 锁定本店，严禁暴露 `room_id`） |
| `admin_assign_wecom_group` | 写 | `admin` | 【仅超管】在企业微信管理中指派客户群归属标准门店 |

### 7. LanClaw 通知 & DMS 数据同步控制台（3 只读 + 1 写）

| 工具 | 类型 | 最低角色 | 说明 |
| --- | --- | --- | --- |
| `lanclaw_overview` | 只读 | `supervisor` | 查询 LanClaw 通知与待办每日/分系统统计总览 |
| `lanclaw_logs` | 只读 | `supervisor` | 分页查询飞书通知与待办日志（仅展示接收人姓名，零手机号与 `open_id`） |
| `dms_sync_status` | 只读 | `supervisor` | 查询 DMS 数据同步控制台任务同步状态与最新快照时间 |
| `admin_send_lanclaw_message` | 写 | `admin` | 【仅超管】通过 LanClaw 发送飞书通知卡片或待办（支持 `dry_run` 演练） |

## 只读资源（2 个）

| URI | 权限 | 说明 |
| --- | --- | --- |
| `lanxin://stores` | 任意系统权限（同 `list_stores`） | 门店清单汇总（按区域/省份统计） |
| `lanxin://reports/latest-summary` | `report` 系统权限 | 最新区域报表汇总 |

## 环境变量

| 变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `LANXIN_MCP_RESOURCE_URL` | 是 | — | 本服务资源标识，如 `https://mcp.example.invalid/mcp` 或 `https://<your-hostname>/mcp` |
| `LANXIN_MCP_ISSUER` | 是 | — | 外部 OAuth/OIDC issuer URL，如 `https://<your-hostname>` 或 `https://sso.example.invalid` |
| `LANXIN_AUTH_SSO_SECRET` | 推荐 | 空 | 与统一网关共享的签名密钥；非空时自动启用内置 OAuth 2.0 AS 与 HS256 JWT 签发/验签 |
| `LANXIN_AUTH_POLICY_FILE` | 推荐 | 同目录 `permissions-policy.json` | 五级角色实时同权策略文件路径（只读，拒绝符号链接） |
| `LANXIN_MCP_OAUTH_STATE_PATH` | 否 | 内存模式 | DCR 客户端、PKCE 授权码与轮换 Refresh Token 持久化路径（`0600` 原子写） |
| `LANXIN_AUTH_REVOKE_FILE` | 否 | — | 账号强制下线撤销表 JSON（`LANXIN_AUTH_REQUIRE_REVOKE_FILE=true` 时强制存在且合法） |
| `LANXIN_AUTH_ROLE_OVERRIDES_FILE` | 否 | — | 单系统角色覆写 JSON（损坏时 fail-safe 降级为 `user`） |
| `LANXIN_MCP_JWKS_URL` | 否 | `http://127.0.0.1:8000/.well-known/jwks` | Casdoor RS256 JWKS 地址（仅允许 HTTPS 或回环 HTTP） |
| `LANXIN_MCP_ORG` / `LANXIN_MCP_ROLE_PREFIX` | 否 | `lanxin` / `lanxin-` | 组织名与 Casdoor 角色前缀 |
| `LANXIN_MCP_ALLOWED_HOSTS` / `LANXIN_MCP_ALLOWED_ORIGINS` | 否 | 自动由资源 URL 推导 | DNS 重绑定保护 Host 白名单与浏览器 CORS Origin 白名单 |
| `LANXIN_MCP_SCOPES` / `LANXIN_MCP_REQUIRED_SCOPES` | 否 | `openid,profile,offline_access,mcp:read` / 空 | 公布及强制校验的 OAuth scopes |
| `LANXIN_PUBLIC_BASE_URL` | 否 | 资源 URL origin | 拼接跨系统直达链接（如 `/segments/...`）的基址 |
| `LANXIN_REPORTDB_PATH` / `LANXIN_STORES_DB_PATH` | 否 | — | 区域报表 SQLite（只读）与可选门店回退库 |
| `LANXIN_CONTACTS_EXPORT_PATH` / `LANXIN_CONTACTS_DB_PATH` | 否 | — | 兰芯联络人只读 JSON / SQLite 路径 |
| `LANXIN_GROUPS_EXPORT_PATH` / `LANXIN_GROUPS_DB_PATH` | 否 | — | 门店与用户分群只读 JSON / SQLite 路径 |
| `LANXIN_HUB_DB` / `LANXIN_LANCLAW_DB_PATH` / `LANXIN_CLEANER_DB_PATH` | 否 | — | 黄页、LanClaw 与企业微信管理只读 SQLite 路径 |
| `LANXIN_NSS_DATA_DIR` / `LANXIN_VIP_DATA_DIR` / `LANXIN_ACCIDENT_DATA_DIR` / `LANXIN_DMS_DATA_DIR` | 否 | — | NSS、VIP、事故车与 DMS 中台只读数据目录 |
| `LANXIN_*_INTERNAL_URL`（`HUB`/`REPORT`/`CONTACTS`/`GROUPS`/`LANCLAW`/`CLEANER`/`DMS`） | 否 | `http://127.0.0.1:<默认端口>` | 超管写工具转发的目标系统本机环回地址 |
| `LANXIN_LANCLAW_TOKEN` / `LANXIN_GROUPS_TOKEN` / `LANXIN_CONTACTS_TOKEN` | 否 | 空 | 超管写工具携带的可选内部服务 Bearer 令牌 |
| `LANXIN_MCP_AUDIT_LOG` | 否 | — | 结构化白名单审计日志 JSONL 路径（`0600`，拒绝符号链接） |

## 本地运行与测试

```bash
cp deploy/mcp-web.env.example .env
# 按需填写 .env（至少配置 LANXIN_MCP_RESOURCE_URL / LANXIN_MCP_ISSUER / LANXIN_AUTH_SSO_SECRET / 数据源路径）
set -a; . ./.env; set +a
.venv/bin/uvicorn lanxin_mcp.server:create_app --factory --host 127.0.0.1 --port 9014

# 本地验证元数据与健康检查
curl -s http://127.0.0.1:9014/healthz
curl -s http://127.0.0.1:9014/.well-known/oauth-protected-resource/mcp
curl -s http://127.0.0.1:9014/.well-known/oauth-authorization-server

# 运行全量测试（含 redlines 红线校验与 134 项单测）
.venv/bin/pytest -q
```

## 部署示例

`deploy/` 目录下提供不含真实域名的配置模板：

- `mcp-web.env.example`：环境变量模板
- `supervisord-mcp.conf.example`：supervisord 进程示例
- `nginx-mcp.conf.example`：反向代理示例（需同步将 `/.well-known/oauth-authorization-server` 与 `/mcp` 转发至 `127.0.0.1:9014`，并保持 Casdoor 原有 OIDC 元数据不受影响）
- `casdoor-app.example.json`：Casdoor 应用配置示例
