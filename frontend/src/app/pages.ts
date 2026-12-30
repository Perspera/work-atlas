export interface NavChild {
  key: string;
  title: string;
  path: string;
  perm?: string;
  /** 精确匹配（版本首页/计划批次首页用） */
  end?: boolean;
  /** 额外视为当前页的路径前缀：详情页归属到对应的列表页 */
  prefix?: string;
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
  /** 自定义导航地址；不填时使用 /<key> */
  path?: string;
  /** 可折叠子菜单；有值时主导航渲染为父项 + 二级入口 */
  children?: NavChild[];
}

/** 导航顺序与权限码，与原前端 PAGES 保持一致。 */
export const PAGES: PageDef[] = [
  { key: "overview", title: "今日总览", perm: "page.overview", group: "作业" },
  { key: "inbound", title: "入库总览", perm: "page.inbound", group: "作业" },
  { key: "volume", title: "单量分析", perm: "page.volume", group: "作业", note: "待开发" },
  { key: "labor", title: "人工作业量", perm: "page.labor", group: "作业" },
  { key: "orders", title: "订单组登记", perm: "page.orders", group: "作业" },
  { key: "battery", title: "动力电池登记", perm: "page.battery", group: "作业" },
  { key: "waves", title: "波次登记", perm: "page.waves", group: "作业" },
  { key: "alerts", title: "预警中心", perm: "page.alerts", group: "作业" },
  { key: "dashboard", title: "看板总台", perm: "page.dashboard", group: "分析" },
  {
    key: "metrics",
    title: "指标监控",
    perm: "page.metrics",
    group: "分析",
    path: "/metrics",
    children: [
      { key: "metrics", title: "指标监控", path: "/metrics", end: true },
      { key: "metrics_escape", title: "本地拦截分析", path: "/metrics_escape" },
    ],
  },
  {
    key: "plan",
    title: "分仓调拨计划",
    perm: "page.plan",
    group: "分析",
    path: "/plan",
    children: [
      { key: "plan-batches", title: "计划批次", path: "/plan", end: true, prefix: "/plan/runs/" },
      { key: "plan-forecast", title: "需求预测", path: "/plan/forecast" },
      { key: "plan-sources", title: "计划源文件", path: "/plan/sources" },
      { key: "plan-no-transfer", title: "不调拨清单", path: "/plan/no-transfer" },
      { key: "plan-params", title: "参数", path: "/plan/params" },
      { key: "plan-network", title: "多仓网络", path: "/plan/v2/network", end: true },
    ],
  },
  { key: "sources", title: "数据源", perm: "page.sources", group: "数据" },
  { key: "outbound", title: "出库归档", perm: "page.outbound", group: "数据" },
  { key: "warehouses", title: "组织与仓库", perm: "page.users", group: "管理" },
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
