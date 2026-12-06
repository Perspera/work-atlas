export interface NavChild {
  key: string;
  title: string;
  path: string;
  perm?: string;
  /** 精确匹配（版本首页/计划批次首页用） */
  end?: boolean;
}

export interface NavGroup {
  key: string;
  title: string;
  perm?: string;
  children: NavChild[];
}

export interface PageDef {
  key: string;
  title: string;
  perm: string;
  /** 左侧导航分组，与样卡一致：作业 / 分析 / 数据 / 管理 */
  group: string;
  /** 可选状态标记，例如“待开发” */
  note?: string;
  /** 可折叠子菜单；有值时主导航渲染为父项 + 二级入口 */
  children?: NavGroup[];
}

/** 导航顺序与权限码，与原前端 PAGES 保持一致。 */
export const PAGES: PageDef[] = [
  { key: "overview", title: "今日总览", perm: "page.overview", group: "作业" },
  { key: "volume", title: "单量分析", perm: "page.volume", group: "作业", note: "待开发" },
  { key: "labor", title: "人工作业量", perm: "page.labor", group: "作业" },
  { key: "orders", title: "订单组登记", perm: "page.orders", group: "作业" },
  { key: "battery", title: "动力电池登记", perm: "page.battery", group: "作业" },
  { key: "waves", title: "波次登记", perm: "page.waves", group: "作业" },
  { key: "alerts", title: "预警中心", perm: "page.alerts", group: "作业" },
  { key: "dashboard", title: "看板总台", perm: "page.dashboard", group: "分析" },
  { key: "metrics", title: "指标监控", perm: "page.metrics", group: "分析" },
  {
    key: "plan",
    title: "分仓调拨计划",
    perm: "page.plan",
    group: "分析",
    children: [
      {
        key: "v10",
        title: "V1.0 现行",
        perm: "page.plan",
        children: [
          { key: "plan-batches", title: "计划批次", path: "/plan", end: true },
          { key: "plan-sources", title: "数据源", path: "/plan/sources" },
          { key: "plan-no-transfer", title: "不做调拨清单", path: "/plan/no-transfer" },
          { key: "plan-params", title: "参数", path: "/plan/params" },
        ],
      },
      {
        key: "v15",
        title: "V1.5 预测版",
        perm: "page.plan.v15",
        children: [
          { key: "v15-overview", title: "预测总览", path: "/plan/v15", end: true },
          { key: "v15-forecast", title: "需求预测", path: "/plan/v15/forecast" },
          { key: "v15-safety", title: "安全库存", path: "/plan/v15/safety" },
          { key: "v15-runs", title: "V1.5 计划", path: "/plan/v15/runs" },
          { key: "v15-params", title: "参数", path: "/plan/v15/params" },
        ],
      },
      {
        key: "v2",
        title: "V2.0 多仓版",
        perm: "page.plan.v2",
        children: [
          { key: "v2-overview", title: "网络总览", path: "/plan/v2", end: true },
          { key: "v2-runs", title: "多仓计划", path: "/plan/v2/runs" },
          { key: "v2-model", title: "模型与回测", path: "/plan/v2/model" },
          { key: "v2-params", title: "参数", path: "/plan/v2/params" },
        ],
      },
    ],
  },
  { key: "sources", title: "数据源", perm: "page.sources", group: "数据" },
  { key: "outbound", title: "出库归档", perm: "page.outbound", group: "数据" },
  { key: "admin", title: "用户与权限", perm: "page.users", group: "管理" },
  { key: "audit", title: "审计日志", perm: "page.audit", group: "管理" },
];

/** 按分组折叠导航，保持 PAGES 的原始顺序。 */
export function navGroups(pages: PageDef[]): { name: string; pages: PageDef[] }[] {
  const groups: { name: string; pages: PageDef[] }[] = [];
  for (const page of pages) {
    const last = groups[groups.length - 1];
    if (last && last.name === page.group) last.pages.push(page);
    else groups.push({ name: page.group, pages: [page] });
  }
  return groups;
}
