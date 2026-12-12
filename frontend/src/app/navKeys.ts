/** 侧栏可折叠分组：默认收起，用户点开后仅在本次会话记住展开状态。 */

export const NAV_LABOR_OPEN_KEY = "nav-labor-open";
export const NAV_PLAN_OPEN_KEY = "nav-plan-open";
export const NAV_METRICS_OPEN_KEY = "nav-metrics-open";

/** 重新登录时清掉上一段会话的展开状态，让侧栏回到默认收起。 */
export function resetNavGroups() {
  try {
    sessionStorage.removeItem(NAV_LABOR_OPEN_KEY);
    sessionStorage.removeItem(NAV_PLAN_OPEN_KEY);
    sessionStorage.removeItem(NAV_METRICS_OPEN_KEY);
  } catch {
    // 隐私模式下 sessionStorage 不可用，忽略
  }
}
