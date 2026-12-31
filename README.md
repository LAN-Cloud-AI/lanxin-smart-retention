# 兰芯智能保客 · Lanxin Smart Retention

> **AI 原生汽车主机厂（OEM）售后保客运营中台与 OAuth 2.0 五级角色同权 MCP 智能体底座**  
> 由 **[兰芯云朵 · LAN Cloud AI](https://lancloudtech.com)** 出品并基于 **Apache-2.0** 协议开源

[![License](https://img.shields.io/badge/License-Apache_2.0-1447e6.svg)](LICENSE)
[![Website](https://img.shields.io/badge/Website-retention.lancloudtech.com-059669.svg)](https://retention.lancloudtech.com/)
[![Live Demo](https://img.shields.io/badge/Live_Demo-Cloudflare_Containers-f97316.svg)](https://demo-retention.lancloudtech.com/)
[![MCP](https://img.shields.io/badge/MCP-39_Tools_%C2%B7_OAuth_2.0_RBAC-6d28d9.svg)](services/mcp/README.md)
[![OEM Sample](https://img.shields.io/badge/OEM_Sample-210_Stores_%C2%B7_18k_Vehicles-0891b2.svg)](config/oem_brand.json)

🌐 **产品官网**：https://retention.lancloudtech.com/  
🚀 **在线演示环境（5 级角色一键切换 · 闲置 5 分钟自动休眠）**：https://demo-retention.lancloudtech.com/  
📘 **文档中心（快速开始 · 架构蓝图 · 角色权限 · AI 助理接入与沙盒 · 品牌白标 · 生产部署）**：https://retention.lancloudtech.com/docs/

---

## 为什么构建「兰芯智能保客」？

在汽车存量竞争时代，售后产值与保客留存已成为主机厂（OEM）与经销商集团的核心生命线，但一线业务长期受困于**三座孤岛**：

1. **主数据孤岛**：DMS 工单、企微 SCRM 客户群与门店通讯录各自为政，退网门店未下线、客户群归属失真、集团大客户跨店污染考核。
2. **执行触达孤岛**：报表躺在系统里“等人去看”，事故车在修超期无人升级、VIP 客户保养流失、交付 90 天满意度调研滞后、企微群响应超时缺乏量化闭环。
3. **AI 落地孤岛**：传统大模型直连企业数据极易引发越权与 PII 泄漏，而纯知识库问答又查不到真实工单、门店与豁免状态。

**兰芯智能保客** 将 **唯一主数据底座、五大高价值保客业务闭环、LanClaw 统一交互卡片与待办网关、全国空间网络洞察，以及符合 OAuth 2.0 / RFC 9728 的个人同权 MCP Server** 融为一体，并内置完整的虚拟新能源车企 **「云驰汽车（YunChi Auto）」** 样板数据集（零真实个人隐私），单机一条命令即可开箱体验。

---

## 四大核心特色

### 1. 主数据与分群统一底座（Single Source of Truth）
- **兰芯联络人（`:9015`）**：集中管理全国 6 大战区、120 家在网一网中心、8 家退网历史店、24 位督导与 268 位门店服务经理，原子下发全系统。
- **门店与用户分群（`:9016`）**：承载 18,000 台合成车辆档案与 16,500 位车主画像，支持**车辆优先客户群归属**、≥5 台集团大客户防污染隔离与灵活门店分群（直营旗舰店、冬季专项店等）。
- **DMS 数据同步中台（`:9003`）**：抽象可插拔 OEM DMS Connector，统一分发标准化源表与工单，消除下游多头抓取。

### 2. 五大高价值保客业务闭环 + 双空间网络地图
- **区域售后指标报表与豁免审批（`:9013`）**：首保 / 二保 / 新保 / 续保 / 招揽实施率 / 常备件备库率 11 表联动，连续 30 天快照 + 86 条豁免提报与督导审批流。
- **VIP 客户保养闭环（`:9002`）**：620 位 S/A/B 级 VIP 精准路由督导交互卡片，一键确认「已提醒门店」幂等回写。
- **事故车分级超期预警（`:9000`）**：7 天 / 10 天 / 14 天三级阈值分级升级触达，自动核算 7 天 / 10 天完工率 KPI。
- **NSS 交付 90 天满意度前置提醒（`:9005`）**：在问卷到达前一天（第 89 天）精准触达责任经理与督导，自动追踪售后 NPS 打分并生成自然周报 Excel。
- **企微客户群覆盖与 AI 语义超时评分（`:5001`）**：4,260 个服务群管家覆盖率统计 + 规则/AI 语义复核剔除寒暄与纯表情，输出 100/80/60/0 分档排行榜。
- **全国一/二网售后网点地图（`:9018`）& TOP 30 城保客热力图（`:9019`）**：210 个服务网点与 30 城区县级保客密度一屏洞察。

### 3. LanClaw 云爪统一通知与待办闭环网关（`:9017`）
- 收敛全系统飞书交互卡片、附件报表与待办任务，内置 **零外部依赖 `SandboxFeishuProvider`**，无需真实飞书应用密钥即可在本地完整跑通发送、卡片更新、待办完成闭环与 30 天触达统计看板（5,280+ 条样板日志）。

### 4. AI-Native OAuth 2.0 五级角色实时同权 MCP Server（`:9014`）
- 封装 **39 个标准化业务工具**（29 个只读洞察工具 + 10 个超级管理员写工具）与 2 类业务资源（`lanxin://stores`、`lanxin://reports/latest-summary`）。
- **网页端与 AI 端严格同权**：超管可读写治理；只读超管全局只读；督导按授权系统只读；**门店账号行级锁定绑定 `store_codes`**；普通用户仅看脱敏汇总且禁止调用单车明细工具；非超管在 AI 侧强制零写入；全量 `0600` JSONL 结构化审计。

---

## 三步极速体验（零外部依赖沙盒模式）

要求：Python 3.10+（推荐 Python 3.12）

```bash
git clone https://github.com/LAN-Cloud-AI/lanxin-smart-retention.git
cd lanxin-smart-retention
./start_demo.sh
```

启动后自动初始化全链路样板数据并打开以下入口：

| 模块 | 本地地址 | 职责 |
| --- | --- | --- |
| **运营门户（含 5 级角色一键切换）** | `http://127.0.0.1:9004` | 统一入口、实时健康探活、公告与权限中心 |
| **项目官网与文档中心本地预览** | `http://127.0.0.1:9020` | 商务官网 + `/docs/` 技术文档中心 |
| **兰芯保客 MCP 接入指南** | `http://127.0.0.1:9014/docs` | 39 工具目录与 5 级演示角色 Token 一键签发 |
| **区域报表与豁免审批** | `http://127.0.0.1:9013` | 30 天指标快照、明细、豁免提报与审批 |
| **兰芯联络人** | `http://127.0.0.1:9015` | 120 在网店 + 8 退网店 + 24 督导 + 268 经理 |
| **门店与用户分群** | `http://127.0.0.1:9016` | 1.8 万车 / 1.65 万客档案、企微群归属与分群 |
| **LanClaw 云爪通知中心** | `http://127.0.0.1:9017` | 跨系统交互卡片、待办闭环与每日触达统计 |
| **DMS 数据同步中台** | `http://127.0.0.1:9003` | 标准化数据集目录与同步控制台 |
| **事故车超期提醒** | `http://127.0.0.1:9000` | 7 / 10 / 14 天在修超期预警与完工率 KPI |
| **VIP 保养提醒** | `http://127.0.0.1:9002` | S / A / B 级 VIP 招揽与督导卡片闭环 |
| **NSS 问卷提醒** | `http://127.0.0.1:9005` | 交付第 89 天前置提醒、NPS 追踪与自然周报 |
| **企业微信管理与超时评分** | `http://127.0.0.1:5001` | 4,260 客户群覆盖率与 AI 语义超时排行榜 |
| **全国一二网网点地图** | `http://127.0.0.1:9018` | 210 家一网/二网服务点位空间分布 |
| **TOP 30 城客户热力图** | `http://127.0.0.1:9019` | 30 城区县级 1.8 万保客热力分布 |

停止全部本地服务：

```bash
./stop_demo.sh
```

---

## 内置五级角色一键切换清单

在任意控制台右上角点击身份菜单，即可免密切换以下 5 个高拟真体验角色（同时作用于 Web 端与 MCP `/demo/token`）：

| 角色 | 体验姓名 | 数据与操作权限范围 |
| --- | --- | --- |
| 超级管理员 (`admin`) | **林致远** | 全平台 10 系统读写、审批与权限管理，MCP 39 工具全开 |
| 只读管理员 (`readonly_admin`) | **苏清河** | 全平台 10 系统全国明细只读，严禁任何写操作 |
| 区域督导 (`supervisor`) | **周明哲** | 管辖华东区 24 店业务协同，MCP 侧严格只读 |
| 门店角色 (`store`) | **陈思远** | 严格行级锁定 `YC-SH01`（云驰上海浦东旗舰服务中心），其他 119 店不可见 |
| 普通用户 (`user`) | **赵语桐** | 仅查看汇总看板与通讯录，单车/单客自动脱敏，禁调明细工具 |

---

## 1 分钟 OEM 白标换牌

编辑 [config/oem_brand.json](config/oem_brand.json) 中的 `oem` 字段（车企名称、车系清单、虚拟 VIN 前缀与门店编码前缀），执行：

```bash
.venv/bin/python scripts/rebrand_sync.py
.venv/bin/python scripts/seed_oem_demo.py
```

即可在 2 秒内重新生成目标车企品牌的全部 12 系统样板数据与双地图数据。

---

## 安全门禁与自动化测试

```bash
# 1. 零泄漏与 UI 规范强门禁扫描（代码 + SQLite + Excel + 品牌图片 + 界面规范）
.venv/bin/python scripts/verify_desensitization.py --strict

# 2. 官网商务口径门禁（官网禁止技术术语；技术内容由 scripts/build_docs_site.py 生成到 website/docs/）
.venv/bin/python scripts/verify_website_copy.py

# 3. 启动全套服务并运行 15 端口探活 + 5 级同权 MCP + LanClaw 沙盒闭环验收
./start_demo.sh
.venv/bin/python scripts/smoke_test_suite.py
```

---

## 开源协议与署名说明

- 本项目采用 **[Apache License 2.0](LICENSE)** 开源协议，并附带 **[NOTICE](NOTICE)** 强制署名文件。
- 欢迎个人学习、二次开发与企业内部部署；依据 Apache-2.0 第 4(d) 条，任何再分发或衍生版本须完整保留 `NOTICE` 文件及 **「兰芯云朵 · LAN Cloud AI」** 署名声明。
- 商业 OEM 定制、私有化实施或企业 AI 实战交付请联系：**四川兰芯云朵智能科技有限公司**（[https://lancloudtech.com](https://lancloudtech.com) · `lance@lancloudtech.com`）。
