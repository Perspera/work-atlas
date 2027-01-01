import { useEffect, useRef, useState } from "react";
import { Link, NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import { api } from "../lib/api";
import { startEventStream, useMeta } from "../lib/hooks";
import { hasPerm, useApp } from "../lib/store";
import { LABOR_TABS } from "../lib/labor-tabs";
import { queryClient } from "../lib/query";
import { Badge, Loading, Modal } from "../components/ui";
import { navGroups, PAGES } from "./pages";
import { preloadPage } from "./pageLoaders";
import { NAV_LABOR_OPEN_KEY, NAV_METRICS_OPEN_KEY, NAV_PLAN_OPEN_KEY } from "./navKeys";

interface AlertRow {
  id: number;
  level: string;
  title: string;
  body?: string;
  read_at?: string | null;
  created_at?: string;
}

function BellMenu({ onClose, onViewAll }: { onClose: () => void; onViewAll: () => void }) {
  const { data, refetch, isLoading } = useQuery({
    queryKey: ["alerts", "bell"],
    queryFn: () => api<{ rows: AlertRow[]; unread?: number }>("/api/alerts", { query: { limit: 20 } }),
  });
  const toast = useApp((state) => state.toast);

  const markAll = async () => {
    try {
      await api("/api/alerts/read", { method: "POST", body: { all: true } });
      refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  return (
    <div className="bell-menu" onClick={(event) => event.stopPropagation()}>
      <div className="bell-head">
        <span>预警消息</span>
        <a href="#read-all" onClick={(event) => { event.preventDefault(); void markAll(); }}>
          全部已读
        </a>
      </div>
      <div className="bell-list">
        {isLoading && <Loading text="加载中" />}
        {!isLoading && !data?.rows.length && <div className="small muted" style={{ padding: 10 }}>暂无预警消息</div>}
        {data?.rows.map((row) => (
          <div key={row.id} className={`bell-item${row.read_at ? "" : " unread"}`}>
            <div className="bell-title">
              <Badge kind={row.level === "danger" ? "danger" : "warn"}>
                {row.level === "danger" ? "超时" : "临近"}
              </Badge>{" "}
              {row.title}
            </div>
            <div className="small muted">
              {row.body || ""} · {row.created_at || ""}
            </div>
          </div>
        ))}
      </div>
      <div className="bell-foot">
        <a href="/alerts" onClick={(event) => { event.preventDefault(); onClose(); onViewAll(); }}>
          查看全部 →
        </a>
      </div>
    </div>
  );
}

function PasswordModal({ onClose }: { onClose: () => void }) {
  const [oldPwd, setOldPwd] = useState("");
  const [newPwd, setNewPwd] = useState("");
  const [busy, setBusy] = useState(false);
  const toast = useApp((state) => state.toast);

  const save = async () => {
    setBusy(true);
    try {
      await api("/api/change-password", { method: "POST", body: { old_password: oldPwd, new_password: newPwd } });
      toast("密码已更新", "ok");
      onClose();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      title="修改密码"
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={busy} onClick={save}>保存</button>
        </>
      }
    >
      <div className="field">
        <label>原密码</label>
        <input className="input" type="password" value={oldPwd} autoFocus
          onChange={(event) => setOldPwd(event.target.value)} />
      </div>
      <div className="field">
        <label>新密码</label>
        <input className="input" type="password" placeholder="至少 8 位，含字母和数字" value={newPwd}
          onChange={(event) => setNewPwd(event.target.value)} />
      </div>
    </Modal>
  );
}

export function Shell() {
  const me = useApp((state) => state.me);
  const date = useApp((state) => state.date);
  const setDate = useApp((state) => state.setDate);
  const meta = useMeta();
  const warehouse = useApp((state) => state.warehouse);
  const setWarehouse = useApp((state) => state.setWarehouse);
  const navigate = useNavigate();
  const location = useLocation();
  const [bellOpen, setBellOpen] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const [laborOpen, setLaborOpen] = useState(() => {
    try {
      return sessionStorage.getItem(NAV_LABOR_OPEN_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [planOpen, setPlanOpen] = useState(() => {
    try {
      return sessionStorage.getItem(NAV_PLAN_OPEN_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [metricsOpen, setMetricsOpen] = useState(() => {
    try {
      return sessionStorage.getItem(NAV_METRICS_OPEN_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [navOpen, setNavOpen] = useState(false);
  const [dateOpen, setDateOpen] = useState(false);
  const [dateMonth, setDateMonth] = useState("");
  const [dateAnchor, setDateAnchor] = useState<{ left: number; top: number } | null>(null);
  const dateBtnRef = useRef<HTMLButtonElement>(null);
  const datePanelRef = useRef<HTMLDivElement>(null);
  const [pwdOpen, setPwdOpen] = useState(false);
  const initialised = useRef(false);

  // 首次拿到 meta 时把业务日期落到今天
  useEffect(() => {
    if (!meta.data) return;
    if (!initialised.current && !date) {
      initialised.current = true;
      setDate(meta.data.default_biz_date);
    }
  }, [meta.data, date, setDate]);

  // 换账号/权限变化后，本地记住的仓库可能已不在可见范围内：自动回退到"全部仓库"。
  useEffect(() => {
    const codes = me?.warehouse_scope?.warehouse_codes;
    if (warehouse && Array.isArray(codes) && !codes.includes(warehouse)) {
      setWarehouse("");
      queryClient.invalidateQueries();
    }
  }, [me, warehouse, setWarehouse]);

  // 直接进入人工作业量某个子页时展开这一组；导航到 /labor 的深链也适用。
  useEffect(() => {
    if (location.pathname !== "/labor") return;
    setLaborOpen(true);
    try {
      sessionStorage.setItem(NAV_LABOR_OPEN_KEY, "1");
    } catch {
      // 忽略隐私模式下 sessionStorage 不可用
    }
  }, [location.pathname]);

  // 直接进入分仓调拨计划任一页时展开这一组。
  useEffect(() => {
    if (!location.pathname.startsWith("/plan")) return;
    setPlanOpen(true);
    try {
      sessionStorage.setItem(NAV_PLAN_OPEN_KEY, "1");
    } catch {
      // 忽略隐私模式下 sessionStorage 不可用
    }
  }, [location.pathname]);

  // 直接进入指标监控 / 本地拦截分析时展开这一组。
  useEffect(() => {
    if (!location.pathname.startsWith("/metrics")) return;
    setMetricsOpen(true);
    try {
      sessionStorage.setItem(NAV_METRICS_OPEN_KEY, "1");
    } catch {
      // 忽略隐私模式下 sessionStorage 不可用
    }
  }, [location.pathname]);

  // 抽屉：路由变化后自动收起
  useEffect(() => {
    setNavOpen(false);
  }, [location.pathname]);

  useEffect(() => startEventStream(), []);

  useEffect(() => {
    if (!dateOpen) return;
    const onDown = (event: MouseEvent) => {
      const target = event.target as Node;
      if (datePanelRef.current?.contains(target) || dateBtnRef.current?.contains(target)) return;
      setDateOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setDateOpen(false);
    };
    const onMove = () => setDateOpen(false);
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    window.addEventListener("scroll", onMove);
    window.addEventListener("resize", onMove);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("scroll", onMove);
      window.removeEventListener("resize", onMove);
    };
  }, [dateOpen]);

  useEffect(() => {
    if (!bellOpen && !menuOpen) return;
    const close = () => {
      setBellOpen(false);
      setMenuOpen(false);
    };
    document.addEventListener("click", close);
    return () => document.removeEventListener("click", close);
  }, [bellOpen, menuOpen]);

  const unread = useQuery({
    queryKey: ["alerts", "unread"],
    queryFn: () => api<{ rows: AlertRow[]; unread?: number }>("/api/alerts", { query: { unread: 1, limit: 1 } }),
    staleTime: 60_000,
    refetchInterval: 120_000,
  });

  const logout = async () => {
    try {
      await api("/api/logout", { method: "POST" });
    } finally {
      setWarehouse("");
      window.location.assign("/");
    }
  };

  const today = meta.data?.today || date;
  // 侧栏底部展示「出库数据更新」：最近一次发运账本落账时间（无 DM 发运数据时回退旧归档）
  const outboundUpdated = (meta.data?.outbound_updated_at || "").slice(0, 16);
  const dates = meta.data?.biz_dates || [];
  const monthGroups: { month: string; items: typeof dates }[] = [];
  for (const item of dates) {
    const month = item.biz_date.slice(0, 7);
    const last = monthGroups[monthGroups.length - 1];
    if (last && last.month === month) last.items.push(item);
    else monthGroups.push({ month, items: [item] });
  }
  const dateBits = (item: (typeof dates)[number]) => {
    const bits: string[] = [];
    if (item.biz_date === today || item.is_today) bits.push("今天");
    if (item.waves) bits.push(`登记 ${item.waves}`);
    if (item.archived) bits.push("已存档");
    if (!item.waves && item.data_lines) bits.push(`有数据 ${item.data_lines}`);
    return bits.join(" · ");
  };
  const dateLabel = (item: (typeof dates)[number]) => {
    const bits = dateBits(item);
    return item.biz_date + (bits ? `（${bits}）` : "");
  };
  const currentItem = dates.find((item) => item.biz_date === date);

  const badge = unread.data?.unread || 0;

  const groups = navGroups(PAGES.filter((page) => hasPerm(me, page.perm)));

  const laborActive = location.pathname === "/labor";
  const planActive = location.pathname.startsWith("/plan");
  const metricsActive = location.pathname.startsWith("/metrics");
  const laborTabParam = new URLSearchParams(location.search).get("tab") || "live";
  const laborTab = LABOR_TABS.some((item) => item.key === laborTabParam) ? laborTabParam : "live";
  const laborTabs = LABOR_TABS.filter((item) => !item.perm || hasPerm(me, item.perm));
  const laborHref = (key: string) => (key === "live" ? "/labor" : `/labor?tab=${key}`);
  const toggleLabor = () => {
    setLaborOpen((open) => {
      const next = !open;
      try {
        if (next) sessionStorage.setItem(NAV_LABOR_OPEN_KEY, "1");
        else sessionStorage.removeItem(NAV_LABOR_OPEN_KEY);
      } catch {
        // 忽略隐私模式下 sessionStorage 不可用
      }
      return next;
    });
  };
  const toggleMetrics = () => {
    setMetricsOpen((open) => {
      const next = !open;
      try {
        if (next) sessionStorage.setItem(NAV_METRICS_OPEN_KEY, "1");
        else sessionStorage.removeItem(NAV_METRICS_OPEN_KEY);
      } catch {
        // 忽略
      }
      return next;
    });
  };

  const togglePlan = () => {
    setPlanOpen((open) => {
      const next = !open;
      try {
        if (next) sessionStorage.setItem(NAV_PLAN_OPEN_KEY, "1");
        else sessionStorage.removeItem(NAV_PLAN_OPEN_KEY);
      } catch {
        // 忽略隐私模式下 sessionStorage 不可用
      }
      return next;
    });
  };
  return (
    <>
      <div className="app">
        <aside className={`side${navOpen ? " open" : ""}`}>
          <div className="brand">
            <span className="brand-mark">量</span>
            <span className="brand-text">{meta.data?.site_title || me?.site_title || "单量与作业进度看板"}</span>
          </div>
          <nav className="nav">
            {groups.map((group) => (
              <div key={group.name} className="nav-group">
                <div className="grp">{group.name}</div>
                {group.pages.map((page) =>
                  page.key === "labor" ? (
                    <NavParent
                      key={page.key}
                      title={page.title}
                      open={laborOpen}
                      onToggle={toggleLabor}
                      active={laborActive}
                      id="nav-labor-subs"
                    >
                      {laborTabs.map((item) => (
                        <Link
                          key={item.key}
                          to={laborHref(item.key)}
                          onMouseEnter={() => preloadPage("labor")}
                          className={laborActive && laborTab === item.key ? "active" : ""}
                        >
                          {item.label}
                        </Link>
                      ))}
                    </NavParent>
                  ) : page.children?.length ? (
                    <NavParent
                      key={page.key}
                      title={page.title}
                      open={page.key === "plan" ? planOpen : metricsOpen}
                      onToggle={page.key === "plan" ? togglePlan : toggleMetrics}
                      active={page.key === "plan" ? planActive : metricsActive}
                      id={`nav-${page.key}-subs`}
                    >
                      {(page.children || [])
                        .filter((child) => !child.perm || hasPerm(me, child.perm))
                        .map((child) => (
                          <NavLink
                            key={child.key}
                            to={child.path}
                            end={child.end}
                            onMouseEnter={() => preloadPage(page.key)}
                            className={({ isActive }) =>
                              isActive ||
                              (child.prefix ? location.pathname.startsWith(child.prefix) : false)
                                ? "active"
                                : ""
                            }
                          >
                            <span className="nav-sub-title">{child.title}</span>
                          </NavLink>
                        ))}
                    </NavParent>
                  ) : (
                    <NavLink
                      key={page.key}
                      to={page.path || `/${page.key}`}
                      onMouseEnter={() => preloadPage(page.key)}
                      className={({ isActive }) => (isActive ? "active" : "")}
                    >
                      <span>{page.title}</span>
                      {page.note && <span className="nav-note">{page.note}</span>}
                    </NavLink>
                  ),
                )}
              </div>
            ))}
          </nav>
          <div className="side-foot">
            {outboundUpdated ? (
              <>
                <div>出库数据更新</div>
                <div className="mono">{outboundUpdated}</div>
              </>
            ) : (
              "出库数据更新 —"
            )}
          </div>
        </aside>

        <div className="main">
          <div className="mainbar">
            <button
              type="button"
              className="nav-toggle"
              aria-label="打开导航"
              onClick={() => setNavOpen(true)}
            >
              <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor"
                strokeWidth="1.6" strokeLinecap="round" aria-hidden="true">
                <path d="M2 4h12M2 8h12M2 12h12" />
              </svg>
            </button>
            <div className="topbar-right">
              {(meta.data?.warehouses || []).length > 1 && (
                <select
                  className="select"
                  aria-label="切换仓库"
                  title="按仓库查看数据（只显示当前账号可见的仓）"
                  value={(meta.data?.warehouses || []).some((item) => item.code === warehouse) ? warehouse : ""}
                  style={{ width: "auto" }}
                  onChange={(event) => {
                    setWarehouse(event.target.value);
                    queryClient.invalidateQueries();
                  }}
                >
                  <option value="">全部仓库</option>
                  {(meta.data?.warehouses || []).map((item) => (
                    <option key={item.code} value={item.code}>{item.name || item.code}</option>
                  ))}
                </select>
              )}
              <div style={{ position: "relative" }}>
                <button
                  ref={dateBtnRef}
                  type="button"
                  className="btn"
                  aria-haspopup="listbox"
                  aria-expanded={dateOpen}
                  style={{ minWidth: 170, justifyContent: "space-between", display: "inline-flex" }}
                  onClick={(event) => {
                    event.stopPropagation();
                    if (!dateOpen && dateBtnRef.current) {
                      const rect = dateBtnRef.current.getBoundingClientRect();
                      const width = Math.min(280, window.innerWidth - 16);
                      const left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8));
                      setDateAnchor({ left, top: rect.bottom + 4 });
                      const currentMonth = date ? date.slice(0, 7) : "";
                      setDateMonth(
                        monthGroups.some((group) => group.month === currentMonth)
                          ? currentMonth
                          : monthGroups[0]?.month || "",
                      );
                    }
                    setDateOpen((open) => !open);
                  }}
                >
                  <span
                    style={{
                      maxWidth: 240,
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      whiteSpace: "nowrap",
                    }}
                  >
                    {currentItem ? dateLabel(currentItem) : date}
                  </span>
                  <span className="small muted">▾</span>
                </button>
                {dateOpen && dateAnchor && (
                  <div
                    ref={datePanelRef}
                    role="listbox"
                    style={{
                      position: "fixed",
                      zIndex: 1000,
                      left: dateAnchor.left,
                      top: dateAnchor.top,
                      width: "min(280px, calc(100vw - 16px))",
                      maxHeight: "min(440px, 70vh)",
                      overflowY: "auto",
                      background: "#fff",
                      border: "1px solid #dfe4ea",
                      borderRadius: 8,
                      boxShadow: "0 12px 30px rgba(0,0,0,.16)",
                      padding: 6,
                    }}
                  >
                    {dates.length === 0 && (
                      <div className="small muted" style={{ padding: 8 }}>{date}（暂无其他业务日）</div>
                    )}
                    {dates.length > 0 && (
                      <div
                        style={{
                          display: "flex",
                          flexWrap: "wrap",
                          gap: 4,
                          padding: "2px 4px 6px",
                          borderBottom: "1px solid #eef1f5",
                          marginBottom: 4,
                          position: "sticky",
                          top: -6,
                          background: "#fff",
                          zIndex: 1,
                        }}
                      >
                        {monthGroups.map((group) => {
                          const active = (dateMonth || group.month) === group.month;
                          return (
                            <button
                              key={group.month}
                              type="button"
                              onClick={() => setDateMonth(group.month)}
                              style={{
                                padding: "4px 8px",
                                borderRadius: 6,
                                border: `1px solid ${active ? "#1d5fbf" : "#dfe4ea"}`,
                                background: active ? "#eef4ff" : "#fff",
                                color: active ? "#1d5fbf" : "inherit",
                                fontSize: 12,
                                cursor: "pointer",
                              }}
                            >
                              {`${group.month.slice(0, 4)} 年 ${Number(group.month.slice(5, 7))} 月`}
                            </button>
                          );
                        })}
                      </div>
                    )}
                    {(monthGroups.find((group) => group.month === dateMonth)?.items ||
                      monthGroups[0]?.items ||
                      []).map((item) => (
                          <button
                            key={item.biz_date}
                            type="button"
                            role="option"
                            aria-selected={item.biz_date === date}
                            onClick={() => {
                              setDate(item.biz_date);
                              setDateOpen(false);
                            }}
                            style={{
                              display: "flex",
                              alignItems: "center",
                              justifyContent: "space-between",
                              gap: 8,
                              width: "100%",
                              padding: "6px 8px",
                              border: "none",
                              borderRadius: 6,
                              cursor: "pointer",
                              textAlign: "left",
                              fontSize: 13,
                              background: item.biz_date === date ? "#eef4ff" : "transparent",
                              color: item.biz_date === date ? "#1d5fbf" : "inherit",
                            }}
                          >
                            <span>{item.biz_date}</span>
                            <span className="small muted" style={{ whiteSpace: "nowrap" }}>{dateBits(item)}</span>
                          </button>
                        ))}
                  </div>
                )}
              </div>
              {date && today && date !== today && (
                <button className="btn btn-sm" onClick={() => setDate(today)}>
                  回到今天
                </button>
              )}
              {hasPerm(me, "page.screen") && (
                <button className="btn btn-sm" onClick={() => navigate("/screen")}>
                  大屏
                </button>
              )}
              {hasPerm(me, "page.alerts") && (
                <button
                  className="btn btn-sm"
                  style={{ position: "relative" }}
                  title="预警消息"
                  aria-label="预警消息"
                  onClick={(event) => {
                    event.stopPropagation();
                    setBellOpen((open) => !open);
                  }}
                >
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor"
                    strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                    <path d="M8 2a3.5 3.5 0 0 0-3.5 3.5c0 3-1.5 4-1.5 4h10s-1.5-1-1.5-4A3.5 3.5 0 0 0 8 2Z" />
                    <path d="M6.6 12.5a1.5 1.5 0 0 0 2.8 0" />
                  </svg>
                  {badge > 0 && <span className="bell-dot">{badge > 99 ? "99+" : badge}</span>}
                </button>
              )}
              <div
                className="user-chip"
                onClick={(event) => {
                  event.stopPropagation();
                  setMenuOpen((open) => !open);
                }}
              >
                {me?.user?.display_name || me?.user?.username || ""}
              </div>
            </div>
          </div>

          <div className={`page${location.pathname.startsWith("/plan") ? " page-wide" : ""}`}>
            <Outlet />
          </div>
        </div>
        {navOpen && <div className="side-backdrop" onClick={() => setNavOpen(false)} />}
      </div>

      {bellOpen && <BellMenu onClose={() => setBellOpen(false)} onViewAll={() => navigate("/alerts")} />}
      {menuOpen && (
        <div className="menu" onClick={(event) => event.stopPropagation()}>
          <div style={{ padding: "6px 10px 8px", color: "#7b8794", fontSize: 12 }}>
            {me?.user?.display_name || ""}
          </div>
          <div className="sep" />
          <button
            onClick={() => {
              setMenuOpen(false);
              setPwdOpen(true);
            }}
          >
            修改密码
          </button>
          <button onClick={logout}>退出登录</button>
        </div>
      )}
      {pwdOpen && <PasswordModal onClose={() => setPwdOpen(false)} />}
    </>
  );
}

/** 可展开的导航父项：整行可点，样式与人工作业量统一。 */
function NavParent({
  title,
  open,
  onToggle,
  active,
  id,
  children,
}: {
  title: string;
  open: boolean;
  onToggle: () => void;
  active: boolean;
  id: string;
  children: React.ReactNode;
}) {
  return (
    <div className={`nav-parent-wrap${open ? " open" : ""}`}>
      <button
        type="button"
        className={`nav-parent${active && !open ? " on" : ""}`}
        aria-expanded={open}
        aria-controls={id}
        onClick={onToggle}
      >
        <span className="nav-parent-label">{title}</span>
        <span className="nav-caret" aria-hidden="true">
          <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor"
            strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
            <path d="M4 6.5 8 10.5l4-4" />
          </svg>
        </span>
      </button>
      {open && (
        <div className="nav-subs" id={id}>
          {children}
        </div>
      )}
    </div>
  );
}
