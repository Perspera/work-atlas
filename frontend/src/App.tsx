import { Suspense, lazy, useEffect } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";

import { ChangePasswordPage, LoginPage, SetupPage } from "./app/auth";
import { Guard, Placeholder } from "./app/guard";
import { PAGES, type PageDef } from "./app/pages";
import { PAGE_LOADERS } from "./app/pageLoaders";
import { Shell } from "./app/shell";
import { Loading, Toaster } from "./components/ui";
import { AUTH_EVENT } from "./lib/api";
import { useBootstrap, useBizDate } from "./lib/hooks";
import { useApp } from "./lib/store";
import OverviewPage from "./pages/overview";

const lazyPages = Object.fromEntries(
  Object.entries(PAGE_LOADERS).map(([key, loader]) => [key, lazy(loader)]),
) as Record<string, ReturnType<typeof lazy>>;

function pageElement(page: PageDef) {
  const LazyPage = lazyPages[page.key];
  if (!LazyPage) return <Placeholder title={page.title} />;
  return (
    <Suspense fallback={<Loading />}>
      <LazyPage />
    </Suspense>
  );
}

/** 当前路由对应的页面 key（用于首屏 bootstrap 预取布局）。 */
function routePageKey(pathname: string) {
  const first = pathname.replace(/^\/+/, "").split("/")[0];
  if (!first) return "overview";
  if (first === "board") return "dashboard";
  return first;
}

export default function App() {
  const location = useLocation();
  const { data: me, isLoading, error, refetch } = useBootstrap(routePageKey(location.pathname));
  const setMe = useApp((state) => state.setMe);
  const warehouse = useApp((state) => state.warehouse);
  const setWarehouse = useApp((state) => state.setWarehouse);
  const date = useBizDate();

  useEffect(() => {
    if (me) setMe(me);
  }, [me, setMe]);

  // 换账号/权限变化后，本地记住的仓库可能已不在可见范围内：进入 Shell 之前就回退，
  // 避免强制改密页等未挂载 Shell 的场景把旧仓库头带到后续请求。
  useEffect(() => {
    const codes = me?.warehouse_scope?.warehouse_codes;
    if (warehouse && Array.isArray(codes) && !codes.includes(warehouse)) {
      setWarehouse("");
    }
  }, [me, warehouse, setWarehouse]);

  // 401（会话失效）与 428（默认口令）都通过重新拉取 /api/bootstrap 让界面回到正确分支
  useEffect(() => {
    const handler = () => {
      void refetch();
    };
    window.addEventListener(AUTH_EVENT, handler);
    return () => window.removeEventListener(AUTH_EVENT, handler);
  }, [refetch]);

  if (isLoading) {
    return (
      <div className="auth-wrap">
        <div className="auth-card">
          <Loading text="正在连接看板服务" />
        </div>
      </div>
    );
  }

  if (!me) {
    return (
      <div className="auth-wrap">
        <div className="auth-card">
          <div className="auth-title">连接失败</div>
          <div className="auth-sub">{(error as Error)?.message || "无法连接看板服务"}</div>
        </div>
      </div>
    );
  }

  if (me.setup) {
    return <SetupPage siteTitle={me.site_title} onDone={() => void refetch()} />;
  }
  if (!me.authenticated) {
    return <LoginPage siteTitle={me.site_title} onDone={() => void refetch()} />;
  }
  if (me.user?.must_change_pwd) {
    return <ChangePasswordPage forced siteTitle={me.site_title} onDone={() => void refetch()} />;
  }

  const BoardPage = lazyPages.board;
  const MetricsEscapePage = lazyPages.metrics_escape;
  const ScreenPage = lazyPages.screen;
  const SummaryPrint = lazyPages.print;

  return (
    <>
      <Routes>
        <Route element={<Shell />}>
          <Route index element={<Navigate to="/overview" replace />} />
          {PAGES.map((page) => (
            <Route
              key={page.key}
              path={page.key === "plan" ? "plan/*" : page.key}
              element={
                <Guard perm={page.perm}>
                  {page.key === "overview" ? (
                    <Suspense fallback={<Loading />}>
                      <OverviewPage />
                    </Suspense>
                  ) : (
                    pageElement(page)
                  )}
                </Guard>
              }
            />
          ))}
          <Route
            path="board/:kind/:ref"
            element={
              <Guard perm="page.dashboard">
                <Suspense fallback={<Loading />}>
                  <BoardPage />
                </Suspense>
              </Guard>
            }
          />
          <Route
            path="metrics_escape"
            element={
              <Guard perm="page.metrics">
                <Suspense fallback={<Loading />}>
                  <MetricsEscapePage />
                </Suspense>
              </Guard>
            }
          />
          <Route
            path="screen"
            element={
              <Guard perm="page.screen">
                <Suspense fallback={<Loading />}>
                  <ScreenPage />
                </Suspense>
              </Guard>
            }
          />
          <Route
            path="print"
            element={
              <Guard perm="action.export">
                <Suspense fallback={<Loading />}>
                  <SummaryPrint date={date} />
                </Suspense>
              </Guard>
            }
          />
          <Route path="*" element={<Placeholder title="页面不存在" />} />
        </Route>
      </Routes>
      <Toaster />
    </>
  );
}
