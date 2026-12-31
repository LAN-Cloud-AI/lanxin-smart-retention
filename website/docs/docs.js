/* 兰芯智能保客文档中心交互：架构蓝图、AI 助理权限沙盒、品牌白标预览、代码块复制 */
(function () {
  "use strict";
  let activePersona = "admin";
  let activePrompt = "accident";

  const ARCH_NODES = {
    auth: {
      name: "lanxin-auth · 五级身份与同权认证底座",
      port: "Shared Package",
      desc: "统一承载企业级 Casdoor OIDC 单点登录、飞书验证码认证及本地零外部依赖的五级演示身份切换，保障网页控制台与 MCP 智能体服务严格实时同权。",
      bullets: [
        "五级角色权限模型：超级管理员、只读管理员、区域督导、门店（行级隔离）与普通用户",
        "基于集中式 permissions-policy.json 权限策略，授权变更无需重新登录即可跨系统即时生效",
        "全平台界面严格遵循实名展示规范，统一显示用户姓名，杜绝展示明文或脱敏掩码手机号",
      ],
      links: ["hub", "mcp", "contacts", "groups", "report", "accident", "vip", "nss", "wecom", "lanclaw"],
    },
    brand: {
      name: "config/oem_brand.json · 主机厂品牌白标配置引擎",
      port: "Config",
      desc: "将技术平台署名（兰芯云朵）与主机厂业务品牌元数据（默认示范品牌为云驰汽车）彻底解耦，通过单一配置文件即可完成全平台品牌切换。",
      bullets: [
        "集中声明主机厂名称、在售车系目录、满意度调研适用车系、企微默认检索关键字与车架号前缀",
        "配合 BoardUI 共享设计系统同步脚本，统一分发视觉样式与品牌资产至全部 12 个控制台与 2 项空间地图",
      ],
      links: ["hub", "contacts", "groups", "nss", "wecom", "maps"],
    },
    hub: {
      name: "兰芯智能保客 · 运营门户",
      port: ":9004",
      desc: "作为兰芯智能保客（集团售后保客的 AI 运营中台）的统一访问入口，集成各子系统健康状态监测、门户公告发布及账号权限申请与审批中心。",
      bullets: [
        "依据当前登录身份自动过滤可见业务模块入口，面向全员开放 MCP 接入指南与两项空间可视化地图",
        "演示模式下内置五级角色即时切换控件，支持跨子系统连贯核验不同岗位的业务视图与数据边界",
      ],
      links: ["contacts", "groups", "dms", "lanclaw", "mcp", "report", "accident", "vip", "nss", "wecom", "maps"],
    },
    contacts: {
      name: "兰芯联络人 · 组织与门店主数据中心",
      port: ":9015",
      desc: "统一维护全国 6 大业务区域、120 家在营特约门店、8 家退网归档门店、24 位区域督导与 268 位服务经理的唯一权威组织主数据。",
      bullets: [
        "主数据变更提交后以原子方式导出 store_directory.json，供下游 6 个核心业务子系统按统一契约读取",
        "完整覆盖门店退网业务交接、恢复在网、多岗位联系人槽位维护及全链路变更审计",
      ],
      links: ["groups", "report", "accident", "vip", "nss", "mcp"],
    },
    groups: {
      name: "门店与用户分群引擎",
      port: ":9016",
      desc: "集中管理 18,000 辆保有车辆档案、16,500 位车主画像、企业微信客户群归属映射及自定义门店业务分群。",
      bullets: [
        "基于车辆绑定关系实现客户服务群精准归属映射，自动识别名下 ≥5 辆车的集团大客户账号以保障分群准确性",
        "支持按直营旗舰店、北方冬季专项店等业务维度灵活构建门店分群，并实时发布 store_groups.json",
      ],
      links: ["contacts", "wecom", "report", "accident", "vip", "nss", "mcp"],
    },
    dms: {
      name: "DMS 数据同步中台",
      port: ":9003",
      desc: "集中承载主机厂 DMS 售后业务数据采集、标准化规范处理与数据集目录发布，从源头消除多系统重复采集与统计口径不一致问题。",
      bullets: [
        "提供标准化可插拔主机厂 DMS 连接器抽象层，本地演示环境内置零外部依赖的合成数据同步流水线",
        "按既定调度周期向区域售后报表、事故车超期提醒及 VIP 保养提醒子系统分发标准化业务数据集",
      ],
      links: ["report", "accident", "vip"],
    },
    lanclaw: {
      name: "LanClaw 云爪通知中心",
      port: ":9017",
      desc: "全平台统一的飞书交互卡片、数据报表附件、群组消息及飞书待办事项下发网关，并提供每日触达率统计与全量消息审计。",
      bullets: [
        "内置本地沙盒消息提供器（SandboxFeishuProvider），无需配置外部飞书凭据即可在本地完整验证卡片下发与待办闭环流程",
        "统一聚合 7 条售后保客业务线的每日触达人次、待办按期完成率与通知规则变更审计记录",
      ],
      links: ["accident", "vip", "nss", "report", "wecom", "contacts", "groups", "mcp"],
    },
    report: {
      name: "区域售后报表与豁免审批",
      port: ":9013",
      desc: "基于 11 张标准化业务源表联动核算首保、二保、新保、续保、招揽实施率与常备件备库率等核心保客指标，并承载门店考核豁免提报与区域督导在线审批。",
      bullets: [
        "预置连续 30 天全国 120 家在营门店指标日报快照与 86 条考核豁免申请及审批闭环记录",
        "严格执行五级数据权限隔离：门店角色仅限查阅绑定门店明细，普通用户角色仅限查阅汇总统计看板",
      ],
      links: ["dms", "contacts", "groups", "lanclaw", "mcp"],
    },
    accident: {
      name: "事故车分级超期提醒",
      port: ":9000",
      desc: "持续监测全国近 30 天事故维修在修工单周期，依据 7 天、10 天、14 天三级超期阈值执行分级升级预警，并自动核算按期完工率指标。",
      bullets: [
        "预置 430 条事故维修工单、68 辆在修车辆明细及全国大区 7 天 / 10 天完工率管理看板",
        "支持每日 10:00 与 17:00 双时段自动生成门店、大区及全国分级预警卡片与标准化 Excel 明细报表",
      ],
      links: ["dms", "contacts", "lanclaw", "mcp"],
    },
    vip: {
      name: "VIP 客户保养闭环管理",
      port: ":9002",
      desc: "精准识别 S / A / B 级高净值客户待执行保养任务，按所属大区与客户等级定向路由飞书交互卡片，支持区域督导在线确认并实时回写闭环状态。",
      bullets: [
        "预置 620 位 S / A / B 级 VIP 客户档案与 185 条保养跟进任务（其中 132 条已完成督导闭环确认）",
        "基于任务编码实现幂等同步机制，在后续增量数据同步过程中严格保留既有已闭环确认状态",
      ],
      links: ["dms", "contacts", "lanclaw", "mcp"],
    },
    nss: {
      name: "NSS 90 天满意度前置提醒",
      port: ":9005",
      desc: "在新车交付满 90 天官方满意度调研问卷下发前一日（第 89 天），定向触达对应门店服务经理与区域督导提前介入关怀，并持续追踪问卷参与率与售后 NPS 评分。",
      bullets: [
        "支持基于品牌白标配置动态筛选适用调研车系（默认示范车系为全新YC-7，自动排除试驾车辆）",
        "预置 1,560 辆回访队列车辆、售后 NPS 0–10 分区间分布统计及 4 期标准化自然周报",
      ],
      links: ["contacts", "report", "lanclaw", "mcp"],
    },
    wecom: {
      name: "企业微信客户群与响应评分",
      port: ":5001",
      desc: "全面监测全国 4,260 个专属客户服务群的企微管家覆盖率，融合服务时效规则与语义判定模型构建客观公正的 100 / 80 / 60 分档门店服务响应榜单。",
      bullets: [
        "有效识别礼貌寒暄、致谢结束语及非诉求消息，避免机械计时对一线服务顾问造成误判",
        "支持按业务大区、特约门店及群名称关键字（默认示范值 YC-9-VIP）检索并导出多工作表统计报表",
      ],
      links: ["groups", "lanclaw", "mcp"],
    },
    maps: {
      name: "全国一二网网点地图与 30 城热力图",
      port: ":9018 / :9019",
      desc: "直观呈现全国 210 家一网与二网售后服务网点空间布局，以及重点 30 座城市区县级 18,000 辆保有客户密度空间热力分布。",
      bullets: [
        "采用纯前端静态架构构建，零后端运行时依赖，既可随运营门户本地托管，亦可独立发布至静态托管平台",
        "辅助主机厂售后网络规划团队量化识别区域服务覆盖盲区，科学优化二网授权网点选址布局",
      ],
      links: ["brand", "contacts", "groups"],
    },
    mcp: {
      name: "兰芯保客 MCP 服务端",
      port: ":9014",
      desc: "遵循 Model Context Protocol（Streamable HTTP）与 RFC 9728 OAuth 2.0 受保护资源规范构建，统一封装 29 项只读业务查询工具与 10 项超级管理员管理写操作工具。",
      bullets: [
        "非超级管理员角色在智能体侧严格执行零写入策略，门店角色强制按 store_codes 执行行级数据隔离",
        "全链路落盘结构化 JSONL 脱敏掩码审计日志（0600 文件权限），支持 Claude 与 Cursor 等标准客户端平滑接入",
      ],
      links: ["auth", "contacts", "groups", "report", "accident", "vip", "nss", "wecom", "lanclaw"],
    },
  };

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
            title: "2027 元旦期间冬季售后保客关怀值班安排",
            published_at: "2026-12-31 12:30:40",
          },
          audit: '{"ts":"2026-12-31T12:30:40+08:00","account":"linzhiyuan","role":"admin","tool":"admin_publish_announcement","protocol_ok":true,"business_ok":true,"write":true}',
        },
      },
    },
    readonly_admin: {
      label: "苏清河 · 只读管理员",
      role: "readonly_admin",
      tools: "29 / 39",
      scope: "ALL_REGIONS · READ_ONLY",
      responses: {
        accident: {
          ok: true,
          status: "200 OK · READ_ONLY_DETAIL",
          json: {
            tool: "accident_orders",
            principal: { account: "suqinghe", role: "readonly_admin", store_scope: "ALL", mcp_write: false },
            total_overdue_10d: 18,
            records: [
              { order_no: "RO20261200001", store_code: "YC-SH01", store: "云驰上海浦东旗舰服务中心", vin: "LYC7A9S1C00100042", days_in_shop: 18, stage: "维修中" },
              { order_no: "RO20261200019", store_code: "YC-BJ02", store: "云驰北京海淀特约服务中心", vin: "LYCX53T2C00104119", days_in_shop: 15, stage: "待派工" },
            ],
          },
          audit: '{"ts":"2026-12-31T12:30:11+08:00","account":"suqinghe","role":"readonly_admin","tool":"accident_orders","protocol_ok":true,"business_ok":true,"rows":18}',
        },
        vip: {
          ok: true,
          status: "200 OK · READ_ONLY_DETAIL",
          json: {
            tool: "vip_customers",
            principal: { account: "suqinghe", role: "readonly_admin", store_scope: "ALL" },
            matched_count: 14,
            records: [
              { vin: "LYC7A9S1C00100008", owner: "沈思然", vip_level: "S级", store_code: "YC-SH01", tracking_status: "待提醒门店" },
            ],
          },
          audit: '{"ts":"2026-12-31T12:30:25+08:00","account":"suqinghe","role":"readonly_admin","tool":"vip_customers","protocol_ok":true,"business_ok":true,"rows":14}',
        },
        write: {
          ok: false,
          status: "403 DENIED · NON_ADMIN_ZERO_WRITE",
          json: {
            error: "ToolError",
            code: "forbidden_write_tool",
            message: "只读管理员角色在 MCP 服务端仅具备全局只读权限，禁止调用管理类写操作工具 admin_publish_announcement",
            required_role: "admin",
            current_role: "readonly_admin",
          },
          audit: '{"ts":"2026-12-31T12:30:40+08:00","account":"suqinghe","role":"readonly_admin","tool":"admin_publish_announcement","protocol_ok":false,"error":"forbidden_write_tool"}',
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
            message: "非超级管理员角色在 MCP 服务端严格执行只读策略，禁止调用管理类写操作工具 admin_publish_announcement",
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
      tools: "21 / 39",
      scope: 'ROW_LOCK · store_codes=["YC-SH01"]',
      responses: {
        accident: {
          ok: true,
          status: '200 OK · ROW_LOCKED ["YC-SH01"]',
          json: {
            tool: "accident_orders",
            principal: { account: "chensiyuan", role: "store", store_codes: ["YC-SH01"] },
            note: "查询结果已按当前账号绑定门店（YC-SH01）执行行级隔离过滤，其余 119 家门店数据不可见",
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
            message: "门店角色仅授权查阅绑定门店业务数据，禁止调用任何管理类写操作工具",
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
      tools: "15 / 39",
      scope: "SUMMARY_ONLY · MASKED",
      responses: {
        accident: {
          ok: false,
          status: "403 DENIED · DETAIL_TOOL_BLOCKED",
          json: {
            error: "ToolError",
            code: "forbidden_detail_tool",
            message: "普通用户角色仅授权调用汇总统计类工具（如 report_summary、accident_summary），禁止调用单车明细查询工具 accident_orders",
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
            message: "普通用户角色不具备管理类写操作授权，拒绝执行工具 admin_publish_announcement",
            required_role: "admin",
            current_role: "user",
          },
          audit: '{"ts":"2026-12-31T12:30:40+08:00","account":"zhaoyutong","role":"user","tool":"admin_publish_announcement","protocol_ok":false,"error":"forbidden_write_tool"}',
        },
      },
    },
  };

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

  function renderArch(nodeId) {
    const info = ARCH_NODES[nodeId] || ARCH_NODES.mcp;
    document.querySelectorAll(".arch-node").forEach((btn) => {
      const id = btn.dataset.node;
      const isActive = id === nodeId;
      btn.classList.toggle("active", isActive);
      btn.classList.toggle("linked", !isActive && info.links.includes(id));
      btn.setAttribute("aria-pressed", isActive ? "true" : "false");
    });
    document.getElementById("archDetailTitle").textContent = info.name;
    document.getElementById("archDetailPort").textContent = info.port;
    document.getElementById("archDetailDesc").textContent = info.desc;
    document.getElementById("archDetailBullets").innerHTML = info.bullets.map((b) => `<li>${b}</li>`).join("");
    const linksWrap = document.getElementById("archDetailLinks");
    linksWrap.innerHTML = info.links
      .map((lid) => {
        const label = (ARCH_NODES[lid] && ARCH_NODES[lid].name.split(" · ")[0]) || lid;
        return `<button type="button" class="pipe-tag" data-goto-node="${lid}">${label}</button>`;
      })
      .join("");
    linksWrap.querySelectorAll("[data-goto-node]").forEach((tag) => {
      tag.addEventListener("click", () => renderArch(tag.dataset.gotoNode));
    });
  }

  function renderMcp() {
    const p = MCP_SIM[activePersona];
    const r = p.responses[activePrompt];
    document.querySelectorAll(".persona-btn").forEach((b) => {
      const isActive = b.dataset.persona === activePersona;
      b.classList.toggle("active", isActive);
      b.setAttribute("aria-pressed", isActive ? "true" : "false");
    });
    document.querySelectorAll(".prompt-btn").forEach((b) => {
      const isActive = b.dataset.prompt === activePrompt;
      b.classList.toggle("active", isActive);
      b.setAttribute("aria-pressed", isActive ? "true" : "false");
    });
    document.getElementById("mcpRoleLabel").textContent = `${p.label} · 可见工具 ${p.tools}`;
    document.getElementById("mcpBadges").innerHTML =
      `<span class="mcp-pill scope">${p.scope}</span>` +
      `<span class="mcp-pill ${r.ok ? "allow" : "deny"}">${r.status}</span>`;
    document.getElementById("mcpJsonOut").textContent = JSON.stringify(r.json, null, 2);
    document.getElementById("mcpAuditOut").textContent = `mcp_audit.jsonl (0600): ${r.audit}`;
  }

  function renderWhiteLabel(key) {
    const p = WL_PRESETS[key];
    document.querySelectorAll(".wl-btn").forEach((b) => {
      const isActive = b.dataset.wl === key;
      b.classList.toggle("active", isActive);
      b.setAttribute("aria-pressed", isActive ? "true" : "false");
    });
    document.getElementById("wlPreviewBrand").textContent = `${p.brand_zh} · 售后保客运营门户`;
    document.getElementById("wlPreviewStore").textContent = p.sampleStore;
    document.getElementById("wlPreviewSeries").textContent = p.vehicle_series.join(" / ");
    const prefixEl = document.getElementById("wlPreviewPrefix");
    if (prefixEl) prefixEl.textContent = `${p.vin_wmi} / ${p.store_code_prefix}`;
    const kwEl = document.getElementById("wlPreviewKeyword");
    if (kwEl) kwEl.textContent = p.wecom_default_keyword;
    document.getElementById("wlJsonCode").textContent = JSON.stringify(
      {
        vendor: { name_zh: "兰芯云朵", name_en: "LAN Cloud AI" },
        suite: { name_zh: "兰芯智能保客", positioning: "集团售后保客的 AI 运营中台", gateway_name: "LanClaw 云爪通知中心" },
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

  document.addEventListener("DOMContentLoaded", () => {
    if (document.querySelector(".arch-node")) {
      document.querySelectorAll(".arch-node").forEach((b) => b.addEventListener("click", () => renderArch(b.dataset.node)));
      renderArch("mcp");
    }
    if (document.getElementById("mcpJsonOut")) {
      document.querySelectorAll(".persona-btn").forEach((b) =>
        b.addEventListener("click", () => {
          activePersona = b.dataset.persona;
          renderMcp();
        })
      );
      document.querySelectorAll(".prompt-btn").forEach((b) =>
        b.addEventListener("click", () => {
          activePrompt = b.dataset.prompt;
          renderMcp();
        })
      );
      renderMcp();
    }
    if (document.getElementById("wlJsonCode")) {
      document.querySelectorAll(".wl-btn").forEach((b) => b.addEventListener("click", () => renderWhiteLabel(b.dataset.wl)));
      renderWhiteLabel("yunchi");
    }
    document.querySelectorAll(".doc .code-block").forEach((block) => {
      const head = block.querySelector(".code-head");
      const pre = block.querySelector("pre");
      if (!head || !pre) return;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "copy-code";
      btn.textContent = "复制";
      btn.setAttribute("aria-label", "复制代码内容");
      btn.addEventListener("click", async () => {
        const codeEl = pre.querySelector("code");
        const text = codeEl ? codeEl.textContent : pre.textContent;
        try {
          await navigator.clipboard.writeText(text);
          btn.textContent = "已复制";
          btn.classList.add("copied");
        } catch (_) {
          btn.textContent = "复制失败";
        }
        setTimeout(() => {
          btn.textContent = "复制";
          btn.classList.remove("copied");
        }, 1600);
      });
      head.appendChild(btn);
    });
    const menu = document.getElementById("menuToggle");
    const nav = document.getElementById("primaryNav");
    if (menu && nav) {
      menu.addEventListener("click", () => {
        const open = nav.classList.toggle("open");
        menu.setAttribute("aria-expanded", open ? "true" : "false");
      });
      nav.addEventListener("click", (e) => {
        if (e.target.closest("a")) {
          nav.classList.remove("open");
          menu.setAttribute("aria-expanded", "false");
        }
      });
    }
    const side = document.getElementById("docsSide");
    const sideBtn = document.getElementById("docsSideToggle");
    if (side && sideBtn) {
      sideBtn.addEventListener("click", () => {
        const open = side.classList.toggle("is-open");
        sideBtn.setAttribute("aria-expanded", open ? "true" : "false");
      });
    }
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      if (nav && nav.classList.contains("open")) {
        nav.classList.remove("open");
        if (menu) menu.setAttribute("aria-expanded", "false");
      }
      if (side && side.classList.contains("is-open")) {
        side.classList.remove("is-open");
        if (sideBtn) sideBtn.setAttribute("aria-expanded", "false");
      }
    });
  });
})();
