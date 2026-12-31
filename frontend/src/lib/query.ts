import { QueryClient, dehydrate, hydrate } from "@tanstack/react-query";

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30_000,
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

// 本地持久化：把 meta / 页面布局 / 组件结果快照写入 localStorage，
// 二次打开或切回首页时先瞬出上次快照（<50ms），随后由 TanStack Query
// 按 staleTime 在后台静默拉取最新数据替换。只持久化成功且非账号敏感查询。
const PERSIST_KEY = "work-atlas.query-cache.v1";
const PERSIST_TTL_MS = 5 * 60 * 1000;
const PERSIST_KEYS = new Set(["meta", "page", "widget"]);
let persistTimer = 0;

function shouldPersist(key: readonly unknown[]) {
  return PERSIST_KEYS.has(String(key[0] || ""));
}

function persistNow() {
  if (typeof window === "undefined") return;
  try {
    const state = dehydrate(queryClient, {
      shouldDehydrateQuery: (query) =>
        query.state.status === "success" && shouldPersist(query.queryKey),
    });
    if (!state.queries?.length) return;
    window.localStorage.setItem(
      PERSIST_KEY,
      JSON.stringify({ savedAt: Date.now(), state }),
    );
  } catch {
    try {
      window.localStorage.removeItem(PERSIST_KEY);
    } catch {
      /* 隐私模式/配额不足：放弃持久化 */
    }
  }
}

function schedulePersist() {
  if (typeof window === "undefined") return;
  if (persistTimer) return;
  persistTimer = window.setTimeout(() => {
    persistTimer = 0;
    persistNow();
  }, 800);
}

export function clearPersistedCache() {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.removeItem(PERSIST_KEY);
  } catch {
    /* ignore */
  }
}

function restorePersistedCache() {
  if (typeof window === "undefined") return;
  try {
    const raw = window.localStorage.getItem(PERSIST_KEY);
    if (!raw) return;
    const saved = JSON.parse(raw) as { savedAt?: number; state?: unknown };
    if (!saved?.savedAt || Date.now() - Number(saved.savedAt) > PERSIST_TTL_MS) {
      clearPersistedCache();
      return;
    }
    hydrate(queryClient, saved.state as never);
  } catch {
    clearPersistedCache();
  }
}

restorePersistedCache();
queryClient.getQueryCache().subscribe((event) => {
  if (event.type === "updated" || event.type === "added") schedulePersist();
});
if (typeof window !== "undefined") {
  window.addEventListener("pagehide", persistNow);
}
