# 兰芯联络人（lanxin-contacts）

兰芯智能保客平台的核心中台之一（`:9015`），作为全国 110 家在网特约店、6 大售后区域、区域服务督导与门店售后负责人的**唯一权威主数据源**。

## 核心特性

- **唯一主数据源（110 店 / 6 大售后区域）**：集中维护特约店编码、标准简称、所属售后区域（原华中1区/华中2区已统一合并为「华中区」）、省市区行政区划、服务督导及 1~4 位门店售后负责人。
- **飞书多维表格高频自动同步与变更触发**：支持与上游飞书多维表格高频自动同步，并提供变更触发入口（`POST /api/v1/webhooks/bitable-sync`），后台全自动更新无需人工手动刷新。
- **全平台只读联动**：所有非中台业务系统（事故车提醒、VIP 保养提醒、区域报表、企业微信管理、NSS 问卷提醒、门店与用户分群、LanClaw 等）的联系人页面均为**纯只读视图**并实时同步自本中台（双通道：原子落盘 `0600` `store_directory.json` + `/api/v1/directory` 接口），统一引导回本中台维护。
- **一店一路由详情页（`/stores/<code>`）**：提供标准门店专属档案页与跨系统单店直达快捷切换（联动门店与用户分群、区域报表、企业微信管理、事故车、VIP、NSS）。
- **权限与隐私规范**：
  - 接入全平台统一 `lx_sso` 五级权限体系：超级管理员（`admin`）与服务督导（`supervisor`，按所辖区域作用域）拥有新增门店、编辑门店与联系人、办理退网/恢复在网与维护督导权限；其余角色按权限模板只读查看。
  - **全系统界面一律展示人员姓名，严禁展示明文或脱敏手机号**（手机号仅在新增/编辑门店联系人或督导表单弹窗中按需输入，列表页、详情页、日志与通知标签均只显示姓名）。
  - 复用 LanClaw 飞书凭据自动解析并缓存企业飞书 `open_id`，不跨应用混用。

## 本地运行与测试

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m lanxin_contacts.seed --source <store_directory.json> --db data/contacts.sqlite3 --export data/store_directory.json
.venv/bin/python -m lanxin_contacts.web --host 127.0.0.1 --port 9015

# 运行全量单元测试
.venv/bin/pytest -q
```

## 核心页面与接口速览

- **Web 页面**：`/`（门店目录）、`/stores/<code>`（单店详情页）、`/stores/new` & `/stores/<code>/edit`（新增/编辑）、`/supervisors`（服务督导与飞书待办设置）、`/audit`（变更审计日志）、`/export.xlsx` & `/export.csv`
- **健康检查与目录接口**：`GET /healthz`、`GET /api/v1/directory`（`?include_retired=1` 含退网门店）
- **门店 CRUD**：`GET/POST /api/v1/stores`、`GET/PUT/PATCH /api/v1/stores/<code>`、`POST /api/v1/stores/<code>/retire` & `restore`
- **督导与同步**：`GET/POST /api/v1/supervisors`、`PUT/PATCH /api/v1/supervisors/<id>`、`GET/POST /api/v1/todo-settings`、`POST /api/v1/webhooks/bitable-sync`、`GET /api/v1/audit`
