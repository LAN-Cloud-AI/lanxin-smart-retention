# 门店与用户分群（lanxin-groups）

**兰芯智能保客**平台的核心中台服务（默认本地端口 `http://127.0.0.1:9016`，统一网关前缀 `https://<your-hostname>/segments/`），向全平台各业务系统与云驰售后 MCP 提供单一权威的 **人 / 车 / 店三大实体主档案、110 家标准门店关联映射与多维分群管理** 出口。

## 核心架构与功能

### 1. 实体管理（`/entities`）

平台统一预置 **人 / 车 / 店** 三大基础实体数据集，支持按实体切换浏览、筛选、导出及上传自定义数据集开展交叉分析与建群：

| 实体 | 路由入口 | 唯一主键 | 权威数据源与更新方式 |
| --- | --- | --- | --- |
| **店 · 门店实体** | `/entities?entity=store`、`/stores` | 门店编码 | 实时自动同步自「兰芯联络人（`http://127.0.0.1:9015`）」110 家标准在网售后门店及 6 大售后区域（华北/华东/华南/华中/西南/西北），为门店唯一权威源 |
| **人 · 车主实体** | `/entities?entity=person`、`/owners` | 客户编号 | 由「DMS 数据同步控制台（`http://127.0.0.1:9003`）」每周定时自动同步 DMS 客户信息与客户车辆关系表，关联名下车辆、归属门店、VIP 等级与企微信息 |
| **车 · 车辆实体** | `/entities?entity=vehicle`、`/vehicles` | VIN | 由「DMS 数据同步控制台（`http://127.0.0.1:9003`）」每周定时自动同步 DMS 车辆档案，涵盖车系、车型、车牌、交付日期、VIP 等级与归属门店 |

> 门店约束：DMS 同步过程中新出现的未匹配原始门店绝不在标准门店表中衍生非标准记录，而是自动进入「门店关联」待分配池；人工关联至 110 家标准门店后立即回填车辆与车主归属，再次全量同步持久保留。

### 2. 实体专属档案页闭环（全平台直链穿透）

每个实体均提供标准化一档一页直达路由，供企业微信管理、区域报表、NSS 问卷提醒、事故车提醒、VIP 保养提醒与云驰售后 MCP 等全平台系统直接穿透查看：

- **一客一页**：`/owners/<customer_id>`（另提供 `/owners/by-vin/<vin>` 按 VIN 跳转对应车主档案）
- **一车一页**：`/vehicles/<vin>`
- **一店一页**：`/stores/<store_code>`（聚合门店主档案、历史别名、所属分群、关联车辆/车主/服务群预览及全平台跨系统快捷切换入口）

### 3. 门店关联（`/mappings`）

- 将历史门店、销售渠道、DMS 与 SCRM 原始门店名称及编码统一关联映射至 110 家标准在网门店，保存后立即同步回填车辆/车主归属并刷新全平台下游导出数据。
- **架构迁移说明**：原「客户群归属」页面已迁入 **企业微信管理（`store-timeout-cleaner`）** 系统维护；访问本服务 `GET /groups` 将自动 `302` 重定向至企业微信管理对应页面（底层保留客户群归属同步与兼容接口）。

### 4. 门店分群与多维用户分群（`/cohorts`、`/segments`）

- 统一分群工作台位于 `/cohorts`（旧入口 `GET /segments` 自动 `302` 重定向至 `/cohorts?entity_type=store`）。
- 全站分群选择统一遵循 **「先选实体（人 / 车 / 店）→ 再选数据集/分群」** 交互方式，支持：
  - **基础数据集**：系统预置人/车/店基础实体数据集与内置分群（6 大售后大区分群 `region-*`、在网全量 `all-active`、直营门店 `direct-stores` 等）；**直营门店同时叠加归属所属售后大区与直营标签**；
  - **门店手工选店分群**：按区域勾选门店维护自定义业务分群；
  - **按实体条件筛选建群**：按区域、门店、车系、VIP 等级、车主类型、交付时间等条件动态建群并实时预览命中；
  - **上传自定义实体数据集交叉分析**：支持上传 Excel/CSV 名单与人/车/店基础实体交叉分析并持久化保存为可复用分群。
- 变更自动原子导出至 `store_groups.json`（文件权限 `0600`），并通过 `/api/v1/*` 向全平台实时提供分群与映射查询。

### 5. 权限、隐私、通知与全自动同步

- **五级角色与作用域（统一接入 `lx_sso`）**：
  - **超级管理员（`admin`）**：全页面、全接口、通知管理与数据导入完整读写；
  - **督导（`supervisor`）**：全国实体、分群、门店关联与变更记录可读对标，**在所辖售后区域作用域内**拥有门店关联与本区分群编辑权限；跨区写入、通知管理与全局系统写入一律拒绝（`403`）；
  - **只读管理员（`readonly_admin`）**：全国实体、分群、门店关联、变更记录与通知管理全量只读，零写入；
  - **门店（`store`）与用户（`user`）**：由权限管理中心模板控制准入；单独授权时，门店角色严格按绑定 `store_codes` 行级隔离只读（未绑定门店展示友好空态，绝不回退全国），用户角色仅开放门店汇总信息只读（屏蔽单车与单客明细）。
- **隐私脱敏与人员展示规范**：
  - 全系统**仅对 11 位中国大陆手机号与 18 位中国大陆身份证号脱敏**（含邮箱、地址、名称等文本中内嵌的手机号或身份证号），姓名、客户编号、VIN、车牌等其余业务档案字段原样展示；
  - 所有系统界面、变更记录（`/audit`）与通知配置中的员工/操作人**一律仅展示姓名**，绝不展示明文或脱敏手机号。
- **LanClaw 统一通知管理（`/notifications`）**：
  - 接入 LanClaw 通知网关配置规则，待关联门店提醒与分群变更通知自动下发携带直达交互按钮（如「前往门店关联」「查看门店/车主/车辆分群」「查看实体管理」）的飞书卡片。
- **全自动同步与交互反馈**：
  - 前端已全面移除手动同步与手动刷新按钮，浏览器手工同步表单端点已停用；数据更新由后台定时自动同步、联络人文件监听及服务令牌（`LANXIN_GROUPS_TOKEN`）自动化 API 驱动；
  - 页面操作反馈采用固定浮层提示（`LanxinFeedback`），不占文档流，杜绝操作后页面滚动跳动。

## 主要页面与 API 路由

| 类别 | 路由 | 说明 |
| --- | --- | --- |
| **实体管理** | `GET /`、`GET /entities`、`GET /stores`、`GET /owners`、`GET /vehicles` | 三大实体切换与多维筛选列表（支持 `.csv` 明细导出） |
| **实体专属档案** | `GET /stores/<store_code>`、`GET /owners/<customer_id>`、`GET /vehicles/<vin>` | 一店/一客/一车专属档案页（含 `/owners/by-vin/<vin>`） |
| **分群管理** | `GET /cohorts`、`GET /segments`（302 至门店分群） | 先选实体再选分群，支持手工选店、条件筛选与上传交叉分析 |
| **门店关联与审计** | `GET /mappings`、`GET /audit`、`GET /notifications` | 原始门店关联映射、操作变更记录、LanClaw 通知规则管理 |
| **跨系统只读 API** | `GET /api/v1/export`、`GET /api/v1/stores`、`GET /api/v1/owners`、`GET /api/v1/vehicles`、`GET /api/v1/mappings`、`GET /api/v1/segments`、`GET /api/v1/user-cohorts`、`POST /api/v1/resolve` | 供全平台下游系统与 MCP 实时调用 |
| **自动化同步 API** | `POST /api/v1/sync`、`POST /api/v1/owners/sync-from-dms`、`POST /api/v1/groups/import-order-links` | 供后台定时任务与 DMS 同步中台凭 `LANXIN_GROUPS_TOKEN` 自动触发 |
| **健康检查** | `GET /healthz` | 服务存活探针 |

## 启动、同步与测试

```bash
# 安装依赖
pip install -r requirements.txt

# 命令行执行一次全量同步并原子导出 store_groups.json
python -m lanxin_groups.export --sync

# 启动 Web 控制台（默认监听 127.0.0.1:9016）
python -m lanxin_groups.web --host 127.0.0.1 --port 9016

# 运行全量单元测试（需确保 lanxin-auth 在 PYTHONPATH 中）
PYTHONPATH=../lanxin-1/lanxin-auth pytest -q
```

## 关键环境变量

| 变量名 | 说明 |
| --- | --- |
| `GROUPS_DB` | SQLite 主库路径（默认 `data/store_groups.sqlite3`） |
| `GROUPS_EXPORT_PATH` / `LANXIN_GROUPS_EXPORT_PATH` | 全平台共享导出 `store_groups.json` 路径 |
| `GROUPS_IMPORTS_DIR` | 上传数据文件留存目录 |
| `GROUPS_NOTIFY_RULES_FILE` | LanClaw 通知规则配置文件路径 |
| `LANXIN_CONTACTS_DB_PATH` / `LANXIN_CONTACTS_EXPORT_PATH` / `LANXIN_CONTACTS_URL` | 「兰芯联络人」主数据源路径或本地地址（如 `http://127.0.0.1:9015`） |
| `LANXIN_DMS_DATA_DIR` / `LANXIN_DMS_URL` / `LANXIN_DMS_TOKEN` | 「DMS 数据同步控制台」自动同步工作簿目录或本地拉取地址（如 `http://127.0.0.1:9003`） |
| `LANXIN_GROUPS_TOKEN` | 自动化同步与跨系统服务端调用令牌（Bearer Token） |
| `LANXIN_AUTH_GROUPS` / `LANXIN_AUTH` | 认证开关（`on` 启用统一 `lx_sso` 认证，`off` 本地开发模式） |
| `LANXIN_PUBLIC_BASE_URL` | 飞书通知卡片与跨系统直链前缀（如 `https://<your-hostname>`） |
| `GROUPS_AUTO_WATCH_CONTACTS` | 是否开启联络人主数据变更自动监听（默认 `1`） |
