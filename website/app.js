/* Interactive logic for Lanxin Smart Retention official website */
(function () {
  "use strict";

  let currentLang = "zh";
  let cardConfirmed = false;
  let activeScenario = "report";
  let activePersona = "admin";
  let activePrompt = "accident";
  let activeWl = "yunchi";

  // ==================== 1. Architecture Nodes Data ====================
  const ARCH_NODES = {
    auth: {
      name: "lanxin-auth · 5级实时同权底座",
      port: "Shared Package",
      desc: "统一承载 Casdoor OIDC、飞书验证码及零外部依赖 5 级演示角色切换（Demo Mode），确保网页端与 MCP 智能体实时同权。",
      bullets: [
        "五级角色体系：超级管理员 / 只读管理员 / 区域督导 / 门店（行级锁定）/ 普通用户",
        "共享原子 permissions-policy.json，权限变更免重登秒级跨系统生效",
        "强制界面仅展示用户姓名，绝不泄漏明文或脱敏手机号",
      ],
      links: ["hub", "mcp", "contacts", "groups", "report", "accident", "vip", "nss", "wecom", "lanclaw"],
    },
    brand: {
      name: "config/oem_brand.json · OEM 白标引擎",
      port: "Config",
      desc: "将平台署名（兰芯云朵）与示范主机厂元数据（默认云驰汽车）完全解耦，支持售前 1 分钟一键换牌。",
      bullets: [
        "集中定义车企名、车系清单、NSS 考核车系、企微默认 VIP 关键字与虚拟 VIN 前缀",
        "配合 BoardUI 共享设计系统自动同步全部 12 个控制台与 2 张空间地图",
      ],
      links: ["hub", "contacts", "groups", "nss", "wecom", "maps"],
    },
    hub: {
      name: "兰芯智能保客 · 运营门户",
      port: ":9004",
      desc: "全套中台与业务应用的统一入口、实时端口健康探活、富文本公告与权限申请审批中心。",
      bullets: [
        "按账号权限自动过滤可见业务卡片，全员开放 MCP 指南与双空间地图",
        "内置 5 级体验身份切换器，一键跨端口体验不同岗位视角",
      ],
      links: ["contacts", "groups", "dms", "lanclaw", "mcp", "report", "accident", "vip", "nss", "wecom", "maps"],
    },
    contacts: {
      name: "兰芯联络人 · 门店主数据中心",
      port: ":9015",
      desc: "全国 6 大战区、120 家在网特约店、8 家退网店、24 位区域督导与 268 位服务经理的唯一权威主数据源。",
      bullets: [
        "写操作自动原子导出 store_directory.json 并实时广播下游 6 大业务系统",
        "完整支持门店退网交接、恢复在网、联系人多槽位管理与变更审计",
      ],
      links: ["groups", "report", "accident", "vip", "nss", "mcp"],
    },
    groups: {
      name: "门店与用户分群引擎",
      port: ":9016",
      desc: "承载 18,000 台车辆档案、16,500 位车主画像、车辆优先企微群归属与自定义门店分群管理。",
      bullets: [
        "车辆优先客户群归属算法，自动识别 ≥5 台集团大客户账号防止跨群污染",
        "支持直营旗舰店、北方冬季专项店等灵活门店分群，实时下发 store_groups.json",
      ],
      links: ["contacts", "wecom", "report", "accident", "vip", "nss", "mcp"],
    },
    dms: {
      name: "DMS 数据同步中台",
      port: ":9003",
      desc: "统一托管主机厂 DMS 业务数据采集、标准化清洗与目录发布，消除下游多头抓取与口径打架。",
      bullets: [
        "抽象可插拔 OEM DMS Connector，演示环境内置零依赖本地样板同步流水线",
        "每日定时向区域报表、事故车预警与 VIP 保养推送标准化数据集",
      ],
      links: ["report", "accident", "vip"],
    },
    lanclaw: {
      name: "LanClaw 云爪通知中心",
      port: ":9017",
      desc: "全系统飞书交互卡片、报表附件、群通知与飞书待办统一发送网关、每日触达统计与日志审计中心。",
      bullets: [
        "内置 SandboxFeishuProvider：零飞书密钥即可本地跑通卡片发送与待办完成闭环",
        "统一汇总 7 大业务线的每日触达人数、待办完成率与全量规则变更审计",
      ],
      links: ["accident", "vip", "nss", "report", "wecom", "contacts", "groups", "mcp"],
    },
    report: {
      name: "区域售后报表与豁免审批",
      port: ":9013",
      desc: "融合首保、二保、新保、续保、招揽实施率与常备件备库率 11 表联动计算，支持门店豁免提报与督导审批。",
      bullets: [
        "预置连续 30 天全国 120 店指标快照与 86 条豁免审批全流程记录",
        "严格遵循 5 级权限：门店角色仅看本店明细，普通用户仅看汇总看板",
      ],
      links: ["dms", "contacts", "groups", "lanclaw", "mcp"],
    },
    accident: {
      name: "事故车分级超期预警",
      port: ":9000",
      desc: "监控全国近 30 天事故维修在修工单，按 7 天 / 10 天 / 14 天三级阈值分级升级触达并核算完工率 KPI。",
      bullets: [
        "预置 430 条事故工单、68 台在修车辆及 7天/10天完工率全国看板",
        "10:00 / 17:00 双时段自动生成门店、战区、全国卡片与 Excel 报表",
      ],
      links: ["dms", "contacts", "lanclaw", "mcp"],
    },
    vip: {
      name: "VIP 客户保养闭环",
      port: ":9002",
      desc: "精准命中 S/A/B 级高净值客户保养任务，按战区与级别路由交互卡片，督导一键确认「已提醒门店」回写闭环。",
      bullets: [
        "预置 620 位 S/A/B 级 VIP 档案与 185 条保养跟进任务（132 条已闭环确认）",
        "任务编码幂等去重，已闭环记录在后续同步中严格保留确认状态",
      ],
      links: ["dms", "contacts", "lanclaw", "mcp"],
    },
    nss: {
      name: "NSS 90 天满意度前置提醒",
      port: ":9005",
      desc: "在交付满 90 天调研问卷到达前一天（第 89 天）精准触达门店服务经理与督导，并追踪参与率与售后 NPS 打分。",
      bullets: [
        "白标化车系资格过滤（默认 全新YC-7，自动排除试驾车）",
        "预置 1,560 台队列车辆、售后 NPS 0~10 分分布及 4 期自然周报 Excel",
      ],
      links: ["contacts", "report", "lanclaw", "mcp"],
    },
    wecom: {
      name: "企微客户群与超时评分",
      port: ":5001",
      desc: "监控全国 4,260 个客户专属服务群的管家覆盖率，结合规则过滤 + AI 语义复核生成公正的 100/80/60 分档榜单。",
      bullets: [
        "自动过滤重复触发、寒暄致谢与纯表情，杜绝误判一线服务顾问",
        "支持按战区、门店与群名关键字（默认 YC-9-VIP）一键导出多表 Excel",
      ],
      links: ["groups", "lanclaw", "mcp"],
    },
    maps: {
      name: "一二网售后网点地图 & 30城热力图",
      port: ":9018 / :9019",
      desc: "全国 210 家一网/二网服务网点空间分布与 TOP 30 核心城市区县级 1.8 万保客密度热力可视化。",
      bullets: [
        "纯静态零后端依赖，支持随门户本地托管或独立部署至 GitHub Pages",
        "辅助主机厂网络发展部评估服务盲区、优化二网授权布局",
      ],
      links: ["brand", "contacts", "groups"],
    },
    mcp: {
      name: "兰芯保客 MCP Server",
      port: ":9014",
      desc: "符合 RFC 9728 与 OAuth 2.0 标准的 Streamable HTTP MCP 服务端，封装 29 个只读洞察工具与 10 个超管写工具。",
      bullets: [
        "非超管角色在 AI 侧强制零写入，门店账号严格行级锁定 store_codes",
        "全链路结构化 JSONL 脱敏审计（0600 权限），支持 Claude / Cursor 一键接入",
      ],
      links: ["auth", "contacts", "groups", "report", "accident", "vip", "nss", "wecom", "lanclaw"],
    },
  };

  // ==================== 2. 5-Scenario Console Previews ====================
  const SCENARIOS = {
    report: {
      url: "http://127.0.0.1:9013/tables/summary",
      title: "区域售后指标总览与豁免审批",
      kpis: [
        { label: "全国首保实施率", value: "87.4%" },
        { label: "全国常备件备库率", value: "91.6%" },
        { label: "本月核准豁免单", value: "54 / 86" },
      ],
      headers: ["战区", "首保率", "二保率", "续保率", "状态"],
      rows: [
        ["华东区（24店）", "90.8%", "82.4%", "76.1%", '<span class="status-pill st-ok">第 1 名</span>'],
        ["华南区（22店）", "88.9%", "80.1%", "74.5%", '<span class="status-pill st-ok">第 2 名</span>'],
        ["华北区（21店）", "86.5%", "77.9%", "71.8%", '<span class="status-pill st-info">第 3 名</span>'],
        ["西南区（16店）", "85.2%", "75.6%", "70.3%", '<span class="status-pill st-warn">持续跟进</span>'],
      ],
      cardTitle: "LanClaw · 区域报表日报与豁免待办",
      cardKv: [
        ["目标角色", "华东区督导 · 周明哲"],
        ["触发场景", "云驰上海浦东旗舰中心提交首保豁免申请"],
        ["涉及车辆", "LYC7A***0128（全新YC-7）"],
        ["申请事由", "客户长期海外出差，已确认返程预约"],
      ],
    },
    vip: {
      url: "http://127.0.0.1:9002/",
      title: "VIP 客户保养招揽督导闭环",
      kpis: [
        { label: "在库 S/A/B 级 VIP", value: "620 位" },
        { label: "督导已确认闭环", value: "132 / 185" },
        { label: "闭环完成率", value: "71.4%" },
      ],
      headers: ["任务编码", "门店", "VIP 级别", "督导", "闭环状态"],
      rows: [
        ["VIPTK2026120001", "云驰上海浦东旗舰服务中心", "S级", "周明哲", '<span class="status-pill st-ok">已提醒门店</span>'],
        ["VIPTK2026120014", "云驰北京朝阳旗舰服务中心", "S级", "韩景川", '<span class="status-pill st-warn">待提醒门店</span>'],
        ["VIPTK2026120029", "云驰深圳南山旗舰服务中心", "A级", "梁博铭", '<span class="status-pill st-ok">已提醒门店</span>'],
        ["VIPTK2026120042", "云驰成都高新旗舰服务中心", "A级", "程启衡", '<span class="status-pill st-warn">待提醒门店</span>'],
      ],
      cardTitle: "LanClaw · S 级 VIP 保养提醒卡片",
      cardKv: [
        ["接收督导", "华东区督导 · 周明哲"],
        ["归属门店", "云驰上海浦东旗舰服务中心"],
        ["VIP 客户", "沈*然（S级 · 创始车主）"],
        ["到期保养", "2027-01-04（全新YC-7 旗舰版）"],
      ],
    },
    accident: {
      url: "http://127.0.0.1:9000/",
      title: "事故车 7/10/14 天三级超期预警",
      kpis: [
        { label: "在修超期 ≥7 天", value: "29 台" },
        { label: "10 天内完工率 KPI", value: "89.2%" },
        { label: "严重超期 ≥14 天", value: "11 台" },
      ],
      headers: ["派工单号", "归属门店", "车系", "在修天数", "预警分级"],
      rows: [
        ["RO20261200001", "云驰上海浦东旗舰服务中心", "全新YC-7", "18 天", '<span class="status-pill st-danger">14天重度超期</span>'],
        ["RO20261200004", "云驰杭州西湖特约服务中心", "YC-9", "12 天", '<span class="status-pill st-warn">10天中度超期</span>'],
        ["RO20261200012", "云驰武汉武昌旗舰服务中心", "YC-9L", "8 天", '<span class="status-pill st-info">7天预警</span>'],
        ["RO20261200019", "云驰北京海淀特约服务中心", "YC-X5", "15 天", '<span class="status-pill st-danger">14天重度超期</span>'],
      ],
      cardTitle: "LanClaw · 事故车 14 天重度超期升级告警",
      cardKv: [
        ["接收责任人", "服务经理 · 陈思远 / 督导 · 周明哲"],
        ["派工单号", "RO20261200001（沪AD10482）"],
        ["当前阶段", "维修中 · 已在店 18 天"],
        ["要求动作", "核查钣喷配件到货节点并反馈车主预计交期"],
      ],
    },
    nss: {
      url: "http://127.0.0.1:9005/",
      title: "NSS 交付 89 天满意度前置提醒与 NPS 追踪",
      kpis: [
        { label: "今日满 89 天待触达", value: "28 台" },
        { label: "调研问卷参与率", value: "83.6%" },
        { label: "售后 NPS 均分", value: "8.84 / 10" },
      ],
      headers: ["VIN", "交付门店", "车系", "问卷参与", "售后 NPS"],
      rows: [
        ["LYC7A***0012", "云驰上海浦东旗舰服务中心", "全新YC-7", "参加", '<span class="status-pill st-ok">10 分</span>'],
        ["LYC7A***0045", "云驰南京鼓楼特约服务中心", "全新YC-7", "参加", '<span class="status-pill st-ok">9 分</span>'],
        ["LYC7A***0088", "云驰广州天河旗舰服务中心", "全新YC-7", "参加", '<span class="status-pill st-warn">7 分</span>'],
        ["LYC7A***0103", "云驰西安雁塔特约服务中心", "全新YC-7", "待明日触达", '<span class="status-pill st-info">今日提醒</span>'],
      ],
      cardTitle: "LanClaw · NSS 满意度调研前置提醒",
      cardKv: [
        ["接收人", "服务经理 · 陈思远（同步抄送督导）"],
        ["提醒时机", "交付第 89 天 09:00（问卷明日到达）"],
        ["目标车辆", "全新YC-7 · 沪AD22819"],
        ["提醒内容", "该车主明天将收到 NSS 调研问卷，请及时回访确认用车体验"],
      ],
    },
    wecom: {
      url: "http://127.0.0.1:5001/score",
      title: "企微专属服务群覆盖与 AI 语义超时评分",
      kpis: [
        { label: "全国客户群总数", value: "4,260 个" },
        { label: "企微管家覆盖率", value: "91.8%" },
        { label: "语义过滤无效触发", value: "34.1%" },
      ],
      headers: ["门店名称", "战区", "管家群数", "有效超时", "得分档位"],
      rows: [
        ["云驰上海浦东旗舰服务中心", "华东区", "68", "4 次", '<span class="status-pill st-ok">100 分 · 前20%</span>'],
        ["云驰深圳南山旗舰服务中心", "华南区", "62", "5 次", '<span class="status-pill st-ok">100 分 · 前20%</span>'],
        ["云驰成都高新旗舰服务中心", "西南区", "59", "9 次", '<span class="status-pill st-info">80 分 · 20-50%</span>'],
        ["云驰太原小店特约服务中心", "华北区", "31", "16 次", '<span class="status-pill st-warn">60 分 · 后50%</span>'],
      ],
      cardTitle: "LanClaw · 企微群响应超时评分周报",
      cardKv: [
        ["统计周期", "2026-12-01 ~ 2026-12-31"],
        ["规则与语义复核", "自动剔除寒暄/纯表情 1,074 条"],
        ["华东区满分门店", "云驰上海浦东旗舰服务中心等 6 家"],
        ["待改善关注", "2 家新开业门店尚未接入企微管家"],
      ],
    },
    maps: {
      url: "http://127.0.0.1:9018 & :9019",
      title: "全国 210 家一/二网门店分布 & TOP 30 城保客热力",
      kpis: [
        { label: "一网特约服务中心", value: "120 家" },
        { label: "二网授权服务站", value: "90 家" },
        { label: "核心 30 城热力车主", value: "16,500 位" },
      ],
      headers: ["核心城市", "一网中心", "二网站点", "区县保客基盘", "网络状态"],
      rows: [
        ["上海（16 区县）", "6 家", "4 家", "1,382 位", '<span class="status-pill st-ok">高密覆盖</span>'],
        ["北京（16 区县）", "7 家", "2 家", "1,314 位", '<span class="status-pill st-ok">高密覆盖</span>'],
        ["成都（20 区县）", "7 家", "4 家", "1,246 位", '<span class="status-pill st-ok">高密覆盖</span>'],
        ["深圳（9 区县）", "6 家", "3 家", "1,290 位", '<span class="status-pill st-ok">高密覆盖</span>'],
      ],
      cardTitle: "空间洞察 · 建网选址与服务半径联动",
      cardKv: [
        ["一网/二网协同", "210 个点位全部与兰芯联络人实时对齐"],
        ["区县级热力", "30 城真实行政区划边界 GeoJSON 渐变填色"],
        ["高潜空白识别", "一键对比高保客密度区县与二网授权覆盖缺口"],
        ["部署模式", "纯静态零后端依赖，支持本地托管与 Pages 直出"],
      ],
    },
  };

  // ==================== 3. Live 5-Role MCP RBAC Simulator ====================
  const MCP_SIM = {
    admin: {
      label: "林致远 · 超级管理员",
      role: "admin",
      tools: "39 / 39",
      scope: "ALL_REGIONS · FULL_RW",
      responses: {
        accident: {
          ok: true,
          status: "200 OK · FULL_DETAIL",
          json: {
            tool: "accident_orders",
            principal: { account: "linzhiyuan", role: "admin", store_scope: "ALL" },
            total_overdue_10d: 18,
            records: [
              { order_no: "RO20261200001", store_code: "YC-SH01", store: "云驰上海浦东旗舰服务中心", vin: "LYC7A9S1C00100042", days_in_shop: 18, stage: "维修中" },
              { order_no: "RO20261200019", store_code: "YC-BJ02", store: "云驰北京海淀特约服务中心", vin: "LYCX53T2C00104119", days_in_shop: 15, stage: "待派工" },
              { order_no: "RO20261200004", store_code: "YC-HZ01", store: "云驰杭州西湖旗舰服务中心", vin: "LYC9B7S1C00101805", days_in_shop: 12, stage: "维修中" },
            ],
          },
          audit: '{"ts":"2026-12-31T12:30:11+08:00","account":"linzhiyuan","role":"admin","tool":"accident_orders","protocol_ok":true,"business_ok":true,"rows":18}',
        },
        vip: {
          ok: true,
          status: "200 OK · FULL_DETAIL",
          json: {
            tool: "vip_customers",
            principal: { account: "linzhiyuan", role: "admin", store_scope: "ALL" },
            matched_count: 14,
            records: [
              { vin: "LYC7A9S1C00100008", owner: "沈思然", vip_level: "S级", store_code: "YC-SH01", tracking_status: "待提醒门店" },
              { vin: "LYC9B2T1C00100031", owner: "陆景明", vip_level: "A级", store_code: "YC-SH01", tracking_status: "已提醒门店" },
            ],
          },
          audit: '{"ts":"2026-12-31T12:30:25+08:00","account":"linzhiyuan","role":"admin","tool":"vip_customers","protocol_ok":true,"business_ok":true,"rows":14}',
        },
        write: {
          ok: true,
          status: "200 OK · ADMIN_WRITE_ALLOWED",
          json: {
            tool: "admin_publish_announcement",
            principal: { account: "linzhiyuan", role: "admin" },
            ok: true,
            announcement_id: 104,
            title: "2027 元旦期间冬季保客关怀值班安排",
            published_at: "2026-12-31 12:30:40",
          },
          audit: '{"ts":"2026-12-31T12:30:40+08:00","account":"linzhiyuan","role":"admin","tool":"admin_publish_announcement","protocol_ok":true,"business_ok":true,"write":true}',
        },
      },
    },
    supervisor: {
      label: "周明哲 · 华东区督导",
      role: "supervisor",
      tools: "26 / 39",
      scope: "READ_ONLY · 华东区",
      responses: {
        accident: {
          ok: true,
          status: "200 OK · READ_ONLY_DETAIL",
          json: {
            tool: "accident_orders",
            principal: { account: "zhoumingzhe", role: "supervisor", regions: ["华东区"], mcp_write: false },
            total_overdue_10d: 18,
            records: [
              { order_no: "RO20261200001", store_code: "YC-SH01", store: "云驰上海浦东旗舰服务中心", vin: "LYC7A9S1C00100042", days_in_shop: 18, stage: "维修中" },
              { order_no: "RO20261200004", store_code: "YC-HZ01", store: "云驰杭州西湖旗舰服务中心", vin: "LYC9B7S1C00101805", days_in_shop: 12, stage: "维修中" },
            ],
          },
          audit: '{"ts":"2026-12-31T12:30:11+08:00","account":"zhoumingzhe","role":"supervisor","tool":"accident_orders","protocol_ok":true,"business_ok":true,"rows":18}',
        },
        vip: {
          ok: true,
          status: "200 OK · READ_ONLY_DETAIL",
          json: {
            tool: "vip_customers",
            principal: { account: "zhoumingzhe", role: "supervisor", regions: ["华东区"] },
            matched_count: 14,
            records: [
              { vin: "LYC7A9S1C00100008", owner: "沈思然", vip_level: "S级", store_code: "YC-SH01", tracking_status: "待提醒门店" },
            ],
          },
          audit: '{"ts":"2026-12-31T12:30:25+08:00","account":"zhoumingzhe","role":"supervisor","tool":"vip_customers","protocol_ok":true,"business_ok":true,"rows":14}',
        },
        write: {
          ok: false,
          status: "403 DENIED · NON_ADMIN_ZERO_WRITE",
          json: {
            error: "ToolError",
            code: "forbidden_write_tool",
            message: "非超级管理员角色在 MCP 侧严格只读，禁止调用管理写工具 admin_publish_announcement",
            required_role: "admin",
            current_role: "supervisor",
          },
          audit: '{"ts":"2026-12-31T12:30:40+08:00","account":"zhoumingzhe","role":"supervisor","tool":"admin_publish_announcement","protocol_ok":false,"error":"forbidden_write_tool"}',
        },
      },
    },
    store: {
      label: "陈思远 · 上海浦东店经理",
      role: "store",
      tools: "24 / 39",
      scope: 'ROW_LOCK · store_codes=["YC-SH01"]',
      responses: {
        accident: {
          ok: true,
          status: '200 OK · ROW_LOCKED ["YC-SH01"]',
          json: {
            tool: "accident_orders",
            principal: { account: "chensiyuan", role: "store", store_codes: ["YC-SH01"] },
            note: "已按绑定门店行级锁定过滤，其他 119 家门店数据不可见",
            total_overdue_10d: 2,
            records: [
              { order_no: "RO20261200001", store_code: "YC-SH01", store: "云驰上海浦东旗舰服务中心", vin: "LYC7A9S1C00100042", days_in_shop: 18, stage: "维修中" },
            ],
          },
          audit: '{"ts":"2026-12-31T12:30:11+08:00","account":"chensiyuan","role":"store","store_scope":["YC-SH01"],"tool":"accident_orders","protocol_ok":true,"rows":2}',
        },
        vip: {
          ok: true,
          status: '200 OK · ROW_LOCKED ["YC-SH01"]',
          json: {
            tool: "vip_customers",
            principal: { account: "chensiyuan", role: "store", store_codes: ["YC-SH01"] },
            matched_count: 5,
            records: [
              { vin: "LYC7A9S1C00100008", owner: "沈思然", vip_level: "S级", store_code: "YC-SH01", tracking_status: "待提醒门店" },
            ],
          },
          audit: '{"ts":"2026-12-31T12:30:25+08:00","account":"chensiyuan","role":"store","store_scope":["YC-SH01"],"tool":"vip_customers","protocol_ok":true,"rows":5}',
        },
        write: {
          ok: false,
          status: "403 DENIED · NON_ADMIN_ZERO_WRITE",
          json: {
            error: "ToolError",
            code: "forbidden_write_tool",
            message: "门店角色仅限查看绑定门店数据，严禁调用任何写操作工具",
            required_role: "admin",
            current_role: "store",
          },
          audit: '{"ts":"2026-12-31T12:30:40+08:00","account":"chensiyuan","role":"store","store_scope":["YC-SH01"],"tool":"admin_publish_announcement","protocol_ok":false,"error":"forbidden_write_tool"}',
        },
      },
    },
    user: {
      label: "赵语桐 · 售后运营专员",
      role: "user",
      tools: "16 / 39",
      scope: "SUMMARY_ONLY · MASKED",
      responses: {
        accident: {
          ok: false,
          status: "403 DENIED · DETAIL_TOOL_BLOCKED",
          json: {
            error: "ToolError",
            code: "forbidden_detail_tool",
            message: "普通用户角色仅允许调用汇总看板类工具（如 report_summary / accident_summary），禁止下钻单车明细工具 accident_orders",
            required_role: "store",
            current_role: "user",
          },
          audit: '{"ts":"2026-12-31T12:30:11+08:00","account":"zhaoyutong","role":"user","tool":"accident_orders","protocol_ok":false,"error":"forbidden_detail_tool"}',
        },
        vip: {
          ok: true,
          status: "200 OK · PII_MASKED_SUMMARY",
          json: {
            tool: "vip_status",
            principal: { account: "zhaoyutong", role: "user", full_detail: false },
            total_vip: 620,
            confirmed_tasks: 132,
            pending_tasks: 53,
            sample_masked_preview: [
              { vin: "LYC7A***0008", owner: "沈*", vip_level: "S级", store: "云驰上海浦东旗舰服务中心" },
            ],
          },
          audit: '{"ts":"2026-12-31T12:30:25+08:00","account":"zhaoyutong","role":"user","tool":"vip_status","protocol_ok":true,"masked":true}',
        },
        write: {
          ok: false,
          status: "403 DENIED · NON_ADMIN_ZERO_WRITE",
          json: {
            error: "ToolError",
            code: "forbidden_write_tool",
            message: "普通用户角色无权执行管理写工具 admin_publish_announcement",
            required_role: "admin",
            current_role: "user",
          },
          audit: '{"ts":"2026-12-31T12:30:40+08:00","account":"zhaoyutong","role":"user","tool":"admin_publish_announcement","protocol_ok":false,"error":"forbidden_write_tool"}',
        },
      },
    },
  };

  // ==================== 4. White-Label OEM Presets ====================
  const WL_PRESETS = {
    yunchi: {
      brand_zh: "云驰汽车",
      brand_en: "YunChi Auto",
      short_prefix: "云驰",
      vin_wmi: "LYC",
      store_code_prefix: "YC",
      vehicle_series: ["全新YC-7", "YC-9", "YC-9L", "YC-X5"],
      nss_eligible_series: ["全新YC-7"],
      wecom_default_keyword: "YC-9-VIP",
      sampleStore: "云驰上海浦东旗舰服务中心 (YC-SH01)",
    },
    xinglan: {
      brand_zh: "星澜汽车",
      brand_en: "XingLan Motors",
      short_prefix: "星澜",
      vin_wmi: "LXL",
      store_code_prefix: "XL",
      vehicle_series: ["星澜S7", "星澜S9", "星澜GT", "星澜MPV"],
      nss_eligible_series: ["星澜S7"],
      wecom_default_keyword: "S9-VIP",
      sampleStore: "星澜上海浦东旗舰服务中心 (XL-SH01)",
    },
    jiyao: {
      brand_zh: "极曜汽车",
      brand_en: "JiYao EV",
      short_prefix: "极曜",
      vin_wmi: "LJY",
      store_code_prefix: "JY",
      vehicle_series: ["JY-01", "JY-07", "JY-09"],
      nss_eligible_series: ["JY-07"],
      wecom_default_keyword: "JY09-VIP",
      sampleStore: "极曜上海浦东旗舰服务中心 (JY-SH01)",
    },
  };

  // ==================== Renderers ====================
  function syncThemeLabel() {
    const dict = window.LANXIN_I18N[currentLang] || window.LANXIN_I18N.zh;
    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    const btn = document.getElementById("themeToggle");
    if (btn) btn.textContent = isDark ? dict.themeLight : dict.themeDark;
  }

  function applyI18n(lang) {
    currentLang = lang;
    const dict = window.LANXIN_I18N[lang] || window.LANXIN_I18N.zh;
    document.documentElement.lang = lang === "en" ? "en" : "zh-CN";
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const key = el.getAttribute("data-i18n");
      if (dict[key]) el.textContent = dict[key];
    });
    syncThemeLabel();
  }

  function renderArch(nodeId) {
    const info = ARCH_NODES[nodeId] || ARCH_NODES.mcp;
    document.querySelectorAll(".arch-node").forEach((btn) => {
      const id = btn.dataset.node;
      btn.classList.toggle("active", id === nodeId);
      btn.classList.toggle("linked", id !== nodeId && info.links.includes(id));
    });
    document.getElementById("archDetailTitle").textContent = info.name;
    document.getElementById("archDetailPort").textContent = info.port;
    document.getElementById("archDetailDesc").textContent = info.desc;
    document.getElementById("archDetailBullets").innerHTML = info.bullets.map((b) => `<li>${b}</li>`).join("");
    document.getElementById("archDetailLinks").innerHTML = info.links
      .map((lid) => `<span class="pipe-tag">↔ ${(ARCH_NODES[lid] && ARCH_NODES[lid].name.split(" · ")[0]) || lid}</span>`)
      .join("");
  }

  function renderScenario(key) {
    activeScenario = key;
    cardConfirmed = false;
    const sc = SCENARIOS[key];
    document.querySelectorAll(".scenario-tab").forEach((b) => b.classList.toggle("active", b.dataset.scenario === key));
    document.getElementById("consoleUrl").textContent = sc.url;
    document.getElementById("consoleTitle").textContent = sc.title;
    document.getElementById("consoleKpis").innerHTML = sc.kpis
      .map((k) => `<div class="kpi-tile"><span>${k.label}</span><strong>${k.value}</strong></div>`)
      .join("");
    document.getElementById("consoleHead").innerHTML = `<tr>${sc.headers.map((h) => `<th>${h}</th>`).join("")}</tr>`;
    document.getElementById("consoleRows").innerHTML = sc.rows
      .map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`)
      .join("");
    document.getElementById("imCardTitle").textContent = sc.cardTitle;
    document.getElementById("imCardBody").innerHTML = sc.cardKv
      .map(([k, v]) => `<div class="im-kv"><span>${k}</span><strong>${v}</strong></div>`)
      .join("");
    updateImCardState();
  }

  function updateImCardState() {
    const btn = document.getElementById("imActionBtn");
    const status = document.getElementById("imCardStatus");
    if (cardConfirmed) {
      btn.textContent = "已闭环确认";
      btn.disabled = true;
      btn.style.opacity = "0.7";
      status.innerHTML = '<span class="status-pill st-ok">已回写 LanClaw 待办与跟踪表</span>';
    } else {
      btn.textContent = "确认已提醒门店";
      btn.disabled = false;
      btn.style.opacity = "1";
      status.innerHTML = '<span class="status-pill st-warn">待督导点击闭环</span>';
    }
  }

  function renderMcp() {
    const p = MCP_SIM[activePersona];
    const r = p.responses[activePrompt];
    document.querySelectorAll(".persona-btn").forEach((b) => b.classList.toggle("active", b.dataset.persona === activePersona));
    document.querySelectorAll(".prompt-btn").forEach((b) => b.classList.toggle("active", b.dataset.prompt === activePrompt));
    document.getElementById("mcpRoleLabel").textContent = `${p.label} · 可见工具 ${p.tools}`;
    document.getElementById("mcpBadges").innerHTML =
      `<span class="mcp-pill scope">${p.scope}</span>` +
      `<span class="mcp-pill ${r.ok ? "allow" : "deny"}">${r.status}</span>`;
    document.getElementById("mcpJsonOut").textContent = JSON.stringify(r.json, null, 2);
    document.getElementById("mcpAuditOut").textContent = `audit.jsonl (0600): ${r.audit}`;
  }

  function renderWhiteLabel(key) {
    activeWl = key;
    const p = WL_PRESETS[key];
    document.querySelectorAll(".wl-btn").forEach((b) => b.classList.toggle("active", b.dataset.wl === key));
    document.getElementById("wlPreviewBrand").textContent = `${p.brand_zh} · 售后保客运营门户`;
    document.getElementById("wlPreviewStore").textContent = p.sampleStore;
    document.getElementById("wlPreviewSeries").textContent = p.vehicle_series.join(" / ");
    document.getElementById("wlJsonCode").textContent = JSON.stringify(
      {
        vendor: { name_zh: "兰芯云朵", name_en: "LAN Cloud AI" },
        suite: { name_zh: "兰芯智能保客", gateway_name: "LanClaw 云爪通知中心" },
        oem: {
          brand_zh: p.brand_zh,
          brand_en: p.brand_en,
          short_prefix: p.short_prefix,
          vin_wmi: p.vin_wmi,
          store_code_prefix: p.store_code_prefix,
          vehicle_series: p.vehicle_series,
          nss_eligible_series: p.nss_eligible_series,
          wecom_default_keyword: p.wecom_default_keyword,
        },
      },
      null,
      2
    );
  }

  // ==================== Init ====================
  document.addEventListener("DOMContentLoaded", () => {
    // Theme toggle
    const themeBtn = document.getElementById("themeToggle");
    themeBtn.addEventListener("click", () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      syncThemeLabel();
    });

    // Language toggle
    document.getElementById("langToggle").addEventListener("click", () => {
      applyI18n(currentLang === "zh" ? "en" : "zh");
    });

    // Copy quickstart
    const copyBtn = document.getElementById("copyQuickstart");
    copyBtn.addEventListener("click", async () => {
      const cmd = "git clone https://github.com/LAN-Cloud-AI/lanxin-smart-retention.git\ncd lanxin-smart-retention\n./start_demo.sh";
      try { await navigator.clipboard.writeText(cmd); } catch (_) {}
      const dict = window.LANXIN_I18N[currentLang];
      copyBtn.textContent = dict.termCopied;
      setTimeout(() => { copyBtn.textContent = dict.termCopy; }, 1600);
    });

    // Architecture nodes
    document.querySelectorAll(".arch-node").forEach((b) => b.addEventListener("click", () => renderArch(b.dataset.node)));

    // Scenario tabs & IM card interaction
    document.querySelectorAll(".scenario-tab").forEach((b) => b.addEventListener("click", () => renderScenario(b.dataset.scenario)));
    document.getElementById("imActionBtn").addEventListener("click", () => {
      cardConfirmed = true;
      updateImCardState();
    });

    // MCP simulator
    document.querySelectorAll(".persona-btn").forEach((b) => b.addEventListener("click", () => {
      activePersona = b.dataset.persona;
      renderMcp();
    }));
    document.querySelectorAll(".prompt-btn").forEach((b) => b.addEventListener("click", () => {
      activePrompt = b.dataset.prompt;
      renderMcp();
    }));

    // White-label switcher
    document.querySelectorAll(".wl-btn").forEach((b) => b.addEventListener("click", () => renderWhiteLabel(b.dataset.wl)));

    applyI18n("zh");
    renderArch("mcp");
    renderScenario("report");
    renderMcp();
    renderWhiteLabel("yunchi");
  });
})();
