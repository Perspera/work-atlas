export type LaborTab = "live" | "summary" | "detail" | "groups" | "settings";

export interface LaborTabDef {
  key: LaborTab;
  label: string;
  /** 需要该权限码才显示；未配置表示总是显示。 */
  perm?: string;
}

/** 人工作业量的 5 个子页面：左侧导航与页面内共用同一份定义。 */
export const LABOR_TABS: LaborTabDef[] = [
  { key: "live", label: "实时作业量" },
  { key: "summary", label: "汇总作业量" },
  { key: "detail", label: "人员明细" },
  { key: "groups", label: "人员分组" },
  { key: "settings", label: "作业设置", perm: "action.labor.settings" },
];
