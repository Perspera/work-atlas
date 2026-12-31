import { useQuery } from "@tanstack/react-query";

import { api } from "./api";
import { clock } from "./format";
import { queryClient } from "./query";
import { isScopeRelevant } from "./sseScope";
import { useApp } from "./store";
import type { Me, Meta } from "./types";

export const ME_KEY = ["me"] as const;
export const META_KEY = ["meta"] as const;
export const BOOTSTRAP_KEY = ["bootstrap"] as const;

interface BootstrapPayload {
  me: Me;
  meta: Meta | null;
  page: ({ key: string } & Record<string, unknown>) | null;
}

export function useMe() {
  return useQuery({
    queryKey: ME_KEY,
    queryFn: () => api<Me>("/api/me"),
    staleTime: 60_000,
  });
}

/**
 * 首屏聚合握手：一次请求拿回 me + meta + 当前页布局，顺手写进对应查询缓存，
 * 消除打开页面时 me → meta → page 的串行网络瀑布。
 */
export function useBootstrap(pageKey: string) {
  const query = useQuery({
    // 固定键：只在首屏/重新认证时请求一次；站内切页不再重跑 bootstrap（否则会闪整屏 Loading）。
    queryKey: BOOTSTRAP_KEY,
    queryFn: async () => {
      const data = await api<BootstrapPayload>("/api/bootstrap", { query: { page: pageKey } });
      queryClient.setQueryData(ME_KEY, data.me);
      if (data.meta) {
        queryClient.setQueryData(META_KEY, data.meta);
      } else {
        queryClient.removeQueries({ queryKey: META_KEY, exact: true });
      }
      if (data.page && data.page.key) {
        queryClient.setQueryData(["page", data.page.key], data.page);
      } else if (pageKey) {
        queryClient.removeQueries({ queryKey: ["page", pageKey], exact: true });
      }
      return data;
    },
    staleTime: 60_000,
  });
  return {
    data: query.data?.me,
    isLoading: query.isLoading,
    error: query.error,
    refetch: query.refetch,
  };
}

export function useMeta() {
  return useQuery({
    queryKey: META_KEY,
    queryFn: () => api<Meta>("/api/meta"),
    staleTime: 120_000,
    // 侧栏“出库数据更新”时间随 DM 增量落账变化；SSE 失效是主通道，
    // 这里保留 30 秒兜底轮询，避免长开页面一直显示旧时间。
    refetchInterval: 120_000,
  });
}

/** 业务日期：顶栏切换后所有页面共用。 */
export function useBizDate() {
  return useApp((state) => state.date);
}

/**
 * SSE 实时刷新：收到与当前所选仓相关的 update 事件后统一失效所有查询，
 * 由 TanStack Query 决定哪些真正重取，避免每个页面各自轮询。
 *
 * 合并节流：DM 增量轮每 20–30 秒落账一次，如果每次 update 都 invalidateQueries，
 * 多个打开页面会整屏重取所有接口（waves/alerts/order-groups/...）把后端打满。
 * 这里保证两次自动失效至少间隔 180 秒，期间的事件合并为一次；用户自己的保存、
 * 筛选等交互操作仍由各自代码立即失效查询，不受此节流影响。
 * 选中单仓时，其它仓的 warehouse 事件直接跳过：既不失效查询，也不占节流窗口
 * （不安排/推进自动刷新计时），避免压掉随后到达的本仓事件。
 */
export function startEventStream(): () => void {
  let source: EventSource | null = null;
  let timer = 0;
  let reconnect = 0;
  let closed = false;
  // 页面刚打开本身就是最新拉取，以建连时刻作为节流起点，避免首屏 800ms 被 SSE 触发二次整屏重拉。
  let lastRefresh = Date.now();
  const { setOnline, touch } = useApp.getState();

  const connect = () => {
    if (closed) return;
    source = new EventSource("/api/events");
    source.addEventListener("ready", () => {
      setOnline(true);
    });
    source.addEventListener("update", (event) => {
      setOnline(true);
      touch(clock());
      let payload: unknown = null;
      try {
        payload = JSON.parse((event as MessageEvent<string>).data);
      } catch {
        payload = null;
      }
      const scope =
        payload && typeof payload === "object" && "scope" in payload
          ? (payload as { scope?: unknown }).scope
          : undefined;
      // 每次事件到达时从 store 读取最新选中的仓，避免闭包拿到切换前的旧值。
      if (!isScopeRelevant(scope, useApp.getState().warehouse)) return;
      if (timer) return;
      const wait = Math.max(800, 180_000 - (Date.now() - lastRefresh));
      timer = window.setTimeout(() => {
        timer = 0;
        lastRefresh = Date.now();
        // /api/me 只随登录/权限变化；正在请求中的查询也不打断叠加，避免首屏重发整批 batch。
        queryClient.invalidateQueries({
          predicate: (query) =>
            query.queryKey[0] !== "me" && query.state.fetchStatus !== "fetching",
        });
      }, wait);
    });
    source.onerror = () => {
      setOnline(false);
      source?.close();
      source = null;
      if (closed) return;
      reconnect = window.setTimeout(connect, 5000);
    };
  };

  connect();

  return () => {
    closed = true;
    window.clearTimeout(timer);
    window.clearTimeout(reconnect);
    source?.close();
  };
}
