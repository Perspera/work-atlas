/**
 * SSE update 事件是否应触发当前页面的自动失效。
 *
 * 服务端只在 DM 按仓落账时发 `warehouse:<code>`，其它写入发 `global`。
 * 选中单仓时只响应本仓和 global；未选仓（全部/总部多仓）全部响应。
 * 缺失、空数组或无法识别的 scope 一律放行，宁可多刷新一次也不漏刷新。
 */
const WAREHOUSE_SCOPE = /^warehouse:([^:,\s]+)$/;

export function isScopeRelevant(
  scope: unknown,
  selectedWarehouse: string | null | undefined,
): boolean {
  const selected = selectedWarehouse || "";
  if (!selected) return true;
  if (Array.isArray(scope)) {
    if (scope.length === 0) return true;
    return scope.some((item) => isScopeRelevant(item, selected));
  }
  if (typeof scope !== "string" || scope === "") return true;
  if (scope === "global") return true;
  const match = WAREHOUSE_SCOPE.exec(scope);
  if (!match) return true;
  return match[1] === selected;
}
