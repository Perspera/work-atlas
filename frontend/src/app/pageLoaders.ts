import type { ComponentType } from "react";

type PageModule = { default: ComponentType<any> };

/** 路由级代码分割的加载器表；App 用它做 React.lazy，导航 Hover 用它做预加载。 */
export const PAGE_LOADERS: Record<string, () => Promise<PageModule>> = {
  inbound: () => import("../pages/inbound"),
  volume: () => import("../pages/volume"),
  labor: () => import("../pages/labor"),
  orders: () => import("../pages/orders"),
  battery: () => import("../pages/battery"),
  waves: () => import("../pages/waves"),
  alerts: () => import("../pages/alerts"),
  dashboard: () => import("../pages/dashboard"),
  metrics: () => import("../pages/metrics"),
  metrics_escape: () => import("../pages/metrics-escape"),
  plan: () => import("../pages/plan"),
  sources: () => import("../pages/sources"),
  outbound: () => import("../pages/outbound"),
  warehouses: () => import("../pages/warehouses"),
  admin: () => import("../pages/admin"),
  audit: () => import("../pages/audit"),
  board: () => import("../pages/board"),
  screen: () => import("../pages/screen"),
  print: () => import("../features/summary-print"),
};

const preloaded = new Set<string>();

/** 导航项 Hover 预取对应页面 chunk；已加载或加载中的不重复触发。 */
export function preloadPage(key: string) {
  if (preloaded.has(key)) return;
  const loader = PAGE_LOADERS[key];
  if (!loader) return;
  preloaded.add(key);
  loader().catch(() => {
    preloaded.delete(key);
  });
}
