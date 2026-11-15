import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate, useParams } from "react-router-dom";
import GridLayout, { WidthProvider, type Layout as RGLLayout } from "react-grid-layout";
import "react-grid-layout/css/styles.css";
import "react-resizable/css/styles.css";

import { api } from "../lib/api";
import { GRID_COLS, GRID_GAP, GRID_MIN_H, GRID_MIN_W, GRID_ROW_HEIGHT } from "../lib/grid";
import { useBizDate } from "../lib/hooks";
import { hasPerm, useApp } from "../lib/store";
import type { WidgetAppearance } from "../lib/widget-appearance";
import { Empty, Loading, Modal } from "../components/ui";
import { WidgetCard, WidgetGrid, type Layout, type LayoutWidget } from "../features/dashboard";
import { WidgetConfigModal, type WidgetCatalog } from "../features/widget-config";

const Grid = WidthProvider(GridLayout);
const HISTORY_LIMIT = 50;
/** 从任意边/角都能拉伸：靠右的卡片才能向左长。 */
const RESIZE_HANDLES = ["n", "s", "e", "w", "ne", "nw", "se", "sw"] as const;

interface PageData {
  key: string;
  name: string;
  layout: Layout;
  source: string;
  can_edit: boolean;
  can_publish: boolean;
  public_version: number;
  personal_version: number;
}

interface DashData {
  id: number;
  name: string;
  layout: Layout;
  editable: boolean;
  can_publish: boolean;
  version: number;
  updated_at: string;
}

/** first-fit 紧凑排布：按 y/x 依次放进 12 列画布的第一个空位。 */
function packWidgets(list: LayoutWidget[]): LayoutWidget[] {
  const sorted = [...list].sort((a, b) => a.y - b.y || a.x - b.x);
  const placed: LayoutWidget[] = [];
  for (const widget of sorted) {
    const h = Math.max(1, widget.h);
    const w = Math.max(1, Math.min(GRID_COLS, widget.w));
    let spot = { x: 0, y: 0 };
    for (let y = 0; y < 500; y++) {
      let found = false;
      for (let x = 0; x + w <= GRID_COLS; x++) {
        const taken = placed.some(
          (p) => p.x < x + w && p.x + p.w > x && p.y < y + h && p.y + p.h > y,
        );
        if (!taken) {
          spot = { x, y };
          found = true;
          break;
        }
      }
      if (found) break;
    }
    placed.push({ ...widget, ...spot });
  }
  return placed;
}

/** 把 RGL 的几何写回 widget 列表；几何没变时返回原数组（避免无意义重渲染）。 */
function mergeGeometry(base: LayoutWidget[], next: RGLLayout[]): LayoutWidget[] {
  let changed = false;
  const merged = base.map((item) => {
    const found = next.find((entry) => entry.i === item.id);
    if (!found) return item;
    if (found.x === item.x && found.y === item.y && found.w === item.w && found.h === item.h) {
      return item;
    }
    changed = true;
    return { ...item, x: found.x, y: found.y, w: found.w, h: found.h };
  });
  return changed ? merged : base;
}

export default function BoardPage() {
  const { kind = "page", ref = "" } = useParams();
  const navigate = useNavigate();
  const date = useBizDate();
  const me = useApp((state) => state.me);
  const toast = useApp((state) => state.toast);
  const queryClient = useQueryClient();
  const isPage = kind === "page";
  const boardKey = `${kind}:${ref}`;

  const [widgets, setWidgets] = useState<LayoutWidget[]>([]);
  const [name, setName] = useState("");
  // 已从服务端载入过哪一块看板（kind:ref）。换看板/首次加载才重置，
  // 保存后的刷新走显式 reload()，不能再用「loaded=false + 旧缓存」覆盖当前编辑结果。
  const [loadedKey, setLoadedKey] = useState<string | null>(null);
  const [past, setPast] = useState<LayoutWidget[][]>([]);
  const [future, setFuture] = useState<LayoutWidget[][]>([]);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [configEdit, setConfigEdit] = useState<LayoutWidget | null>(null);

  // widgetsRef 为唯一事实源：拖动过程高频更新，事件回调里也能读到最新值
  const widgetsRef = useRef<LayoutWidget[]>([]);
  const dragBeforeRef = useRef<LayoutWidget[]>([]);

  const pageQuery = useQuery({
    queryKey: ["board", "page", ref],
    queryFn: () => api<PageData>(`/api/pages/${ref}`),
    enabled: isPage && Boolean(ref),
    staleTime: 0,
  });
  const dashQuery = useQuery({
    queryKey: ["board", "dash", ref],
    queryFn: () => api<DashData>(`/api/dashboards/${ref}`),
    enabled: !isPage && Boolean(ref),
    staleTime: 0,
  });
  const catalog = useQuery({
    queryKey: ["widget-catalog"],
    queryFn: () => api<WidgetCatalog>("/api/widget-catalog"),
  });

  const source = isPage ? pageQuery.data : dashQuery.data;
  const canEdit = Boolean(
    hasPerm(me, "action.dashboard.edit") &&
      (isPage ? (pageQuery.data?.can_edit ?? false) : (dashQuery.data?.editable ?? false)),
  );
  const canPublish = isPage ? pageQuery.data?.can_publish : dashQuery.data?.can_publish;
  const isLoading = isPage ? pageQuery.isLoading : dashQuery.isLoading;
  const error = isPage ? pageQuery.error : dashQuery.error;

  const sourceLabel = isPage
    ? pageQuery.data?.source === "personal"
      ? `我的布局 v${pageQuery.data?.personal_version ?? 0}`
      : `公共默认 v${pageQuery.data?.public_version ?? 0}`
    : `专题看板 v${dashQuery.data?.version ?? 0}`;

  /** 把服务端布局落到编辑器（首次加载、换看板、保存后刷新都走这里）。 */
  const applySource = (data: { name: string; layout?: Layout }) => {
    const next = data.layout?.widgets || [];
    widgetsRef.current = next;
    setWidgets(next);
    setName(data.name);
    setPast([]);
    setFuture([]);
  };

  useEffect(() => {
    // 只在首次进入 / 切换看板时按服务端数据初始化；
    // 保存后由 reload() 显式应用最新响应，避免用 refetch 期间的旧缓存把编辑结果覆盖掉。
    if (!source || loadedKey === boardKey) return;
    applySource(source);
    setLoadedKey(boardKey);
  }, [source, loadedKey, boardKey]);

  // 与只读渲染同一套几何（lib/grid.ts），保证编辑器里什么样、页面就什么样
  const layout: RGLLayout[] = useMemo(
    () =>
      widgets.map((item) => ({
        i: item.id,
        x: item.x,
        y: item.y,
        w: item.w,
        h: item.h,
        minW: GRID_MIN_W,
        minH: GRID_MIN_H,
      })),
    [widgets],
  );

  /**
   * 保存/发布/恢复默认之后重新取布局并直接应用。
   * 不能只 `refetch()` 再置 loaded=false：refetch 期间 React Query 仍返回旧 data，
   * 会把界面重置成保存前的尺寸（"保存后又还原"的根因）。
   */
  const reload = async () => {
    const result = isPage ? await pageQuery.refetch() : await dashQuery.refetch();
    if (!result.data) return;
    applySource(result.data);
    setLoadedKey(boardKey);
  };

  /** 布局写入后让相关查询失效：页面、总台、大屏立即取到新数据（当前编辑器由 reload 显式刷新）。 */
  const refreshLayoutCaches = () => {
    void queryClient.invalidateQueries({ queryKey: ["page"] });
    void queryClient.invalidateQueries({ queryKey: ["boards"] });
    void queryClient.invalidateQueries({ queryKey: ["screen-data"] });
  };

  // ---- 历史提交（结构性变更统一入口）
  const commit = (next: LayoutWidget[]) => {
    const before = widgetsRef.current;
    if (JSON.stringify(next) === JSON.stringify(before)) return;
    setPast((p) => [...p.slice(-(HISTORY_LIMIT - 1)), before]);
    setFuture([]);
    widgetsRef.current = next;
    setWidgets(next);
  };

  const applyLayout = (next: RGLLayout[]) => {
    const merged = mergeGeometry(widgetsRef.current, next);
    if (merged === widgetsRef.current) return;
    widgetsRef.current = merged;
    setWidgets(merged);
  };

  const undo = () => {
    if (!past.length) return;
    const prev = past[past.length - 1];
    const current = widgetsRef.current;
    setPast((p) => p.slice(0, -1));
    setFuture((f) => [current, ...f]);
    widgetsRef.current = prev;
    setWidgets(prev);
  };

  const redo = () => {
    if (!future.length) return;
    const next = future[0];
    const current = widgetsRef.current;
    setFuture((f) => f.slice(1));
    setPast((p) => [...p, current]);
    widgetsRef.current = next;
    setWidgets(next);
  };

  // 拖动/缩放结束才进历史；拖动过程由 onLayoutChange 高频更新
  const rememberDrag = () => {
    dragBeforeRef.current = widgetsRef.current;
  };
  // RGL 的 onLayoutChange 只在**松手后**触发，所以这里先用 onDragStop/onResizeStop
  // 拿到的最终布局同步状态，再决定是否写入历史（否则撤销永远拿不到这一步）。
  const finishDrag = (next: RGLLayout[]) => {
    const before = dragBeforeRef.current;
    const merged = mergeGeometry(widgetsRef.current, next);
    widgetsRef.current = merged;
    setWidgets(merged);
    if (JSON.stringify(merged) === JSON.stringify(before)) return;
    setPast((p) => [...p.slice(-(HISTORY_LIMIT - 1)), before]);
    setFuture([]);
  };

  const tidy = () => {
    const placed = packWidgets(widgetsRef.current);
    if (JSON.stringify(placed) === JSON.stringify(widgetsRef.current)) {
      toast("已经是紧凑的，无需整理", "ok");
      return;
    }
    commit(placed);
    toast("已整理布局", "ok");
  };

  /** 把 KPI 卡统一成 2 行高（140px）再紧凑排布——一键回到接近原「数字带」的观感。 */
  const equalizeKpi = () => {
    const current = widgetsRef.current;
    if (!current.some((item) => item.type === "kpi")) {
      toast("这个看板没有 KPI 卡", "err");
      return;
    }
    const next = packWidgets(
      current.map((item) => (item.type === "kpi" ? { ...item, h: 2 } : item)),
    );
    if (JSON.stringify(next) === JSON.stringify(current)) {
      toast("KPI 已经是紧凑高度", "ok");
      return;
    }
    commit(next);
    toast("已把 KPI 卡统一为紧凑高度", "ok");
  };

  // Ctrl+Z / Ctrl+Shift+Z / Ctrl+Y（输入框聚焦时跳过）
  useEffect(() => {
    if (!canEdit) return;
    const onKey = (event: KeyboardEvent) => {
      if (!(event.ctrlKey || event.metaKey)) return;
      const tag = (document.activeElement?.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select") return;
      const key = (event.key || "").toLowerCase();
      if (key === "z") {
        event.preventDefault();
        if (event.shiftKey) redo();
        else undo();
      } else if (key === "y") {
        event.preventDefault();
        redo();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  });

  const addPreset = (preset: WidgetCatalog["presets"][number]) => {
    const maxY = widgetsRef.current.reduce((max, item) => Math.max(max, item.y + item.h), 0);
    const widget: LayoutWidget = {
      id: `${preset.key}-${Date.now()}`,
      type: preset.type as LayoutWidget["type"],
      title: preset.title,
      spec: preset.spec,
      x: 0,
      y: maxY,
      w: preset.w || 6,
      h: preset.h || (preset.type === "kpi" ? 2 : 4),
    };
    commit([...widgetsRef.current, widget]);
    setPaletteOpen(false);
  };

  const duplicate = (widget: LayoutWidget) => {
    commit([
      ...widgetsRef.current,
      { ...widget, id: `${widget.id}-copy-${Date.now()}`, title: `${widget.title} 副本`, y: widget.y + 1 },
    ]);
  };

  const remove = (widget: LayoutWidget) => {
    commit(widgetsRef.current.filter((item) => item.id !== widget.id));
  };

  const applyConfig = (next: {
    title: string;
    spec: Record<string, unknown>;
    text?: string;
    appearance?: WidgetAppearance;
  }) => {
    if (!configEdit) return;
    commit(
      widgetsRef.current.map((item) =>
        item.id === configEdit.id
          ? { ...item, title: next.title, spec: next.spec, text: next.text, appearance: next.appearance }
          : item,
      ),
    );
    setConfigEdit(null);
  };

  const save = async () => {
    const layoutPayload = { widgets: widgetsRef.current };
    try {
      if (isPage) {
        await api(`/api/pages/${ref}`, { method: "PUT", body: { target: "personal", layout: layoutPayload } });
      } else {
        await api(`/api/dashboards/${ref}`, { method: "PUT", body: { name, layout: layoutPayload } });
      }
      toast(canPublish ? "已保存到「我的布局」；要给所有人看请点「发布」" : "已保存", "ok");
      await reload();
      refreshLayoutCaches();
    } catch (err) {
      toast((err as Error).message, "err");
    }
  };

  const publish = async () => {
    const confirmed = window.confirm(
      isPage
        ? "发布为公共默认，并同步到「我的布局」？\n\n所有人打开这个页面都会看到新布局；你自己也会立即看到（原来那份「我的布局」会被覆盖）。"
        : "把这个专题发布成公共专题看板？\n\n同事会在「看板总台 → 专题看板」看到它（只读）。",
    );
    if (!confirmed) return;
    try {
      if (isPage) {
        await api(`/api/pages/${ref}`, {
          method: "PUT",
          body: { target: "public", layout: { widgets: widgetsRef.current }, sync_personal: true },
        });
      } else {
        await api(`/api/dashboards/${ref}/publish`, { method: "POST" });
      }
      toast(isPage ? "已发布，并已同步到「我的布局」" : "已发布", "ok");
      await reload();
      refreshLayoutCaches();
    } catch (err) {
      toast((err as Error).message, "err");
    }
  };

  const resetPage = async () => {
    if (!window.confirm("删除我的布局，回到公共默认？")) return;
    try {
      await api(`/api/pages/${ref}/reset`, { method: "POST" });
      toast("已恢复公共默认", "ok");
      await reload();
      refreshLayoutCaches();
    } catch (err) {
      toast((err as Error).message, "err");
    }
  };

  if (isLoading) return <Loading />;
  if (error) return <Empty text={(error as Error).message} />;
  if (!source) return <Empty text="看板不存在" />;

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">{isPage ? `编辑导航页看板 · ${name}` : `编辑专题看板 · ${name}`}</h1>
          <div className="page-sub">
            <span className={`board-source${isPage && pageQuery.data?.source === "personal" ? " personal" : ""}`}>
              {sourceLabel}
            </span>
            {canEdit
              ? "拖动卡片移动（KPI 卡整张可拖），从任意边/角拉伸改变大小；Ctrl+Z 撤销 / Ctrl+Y 重做。"
              : "当前账号对该看板只有查看权限"}
          </div>
          {canEdit && isPage && pageQuery.data?.source === "personal" && canPublish && (
            <div className="page-hint">
              当前编辑的是「我的布局」，别人看不到；点「发布」才会同步给所有人（并覆盖你自己的这份）。
            </div>
          )}
        </div>
        <div className="toolbar">
          {canEdit && (
            <>
              <button className="btn btn-sm" disabled={!past.length} onClick={undo} title="撤销 (Ctrl+Z)">撤销</button>
              <button className="btn btn-sm" disabled={!future.length} onClick={redo} title="重做 (Ctrl+Y)">重做</button>
              <button className="btn btn-sm" onClick={tidy} title="把所有组件往上紧凑排列">整理布局</button>
              <button className="btn btn-sm" onClick={equalizeKpi} title="把所有 KPI 卡统一成 2 行高并紧凑排列">KPI 等高</button>
              <button className="btn btn-sm" onClick={() => setPaletteOpen(true)}>添加组件</button>
              <button className="btn btn-sm btn-primary" onClick={save}>保存</button>
              {canPublish && <button className="btn btn-sm" onClick={publish}>发布</button>}
              {isPage && <button className="btn btn-sm btn-ghost" onClick={resetPage}>恢复默认</button>}
            </>
          )}
          <button className="btn" onClick={() => navigate("/dashboard")}>返回总台</button>
        </div>
      </div>

      {canEdit ? (
        widgets.length === 0 ? (
          <Empty text="空看板，点「添加组件」开始" />
        ) : (
          <Grid
            className="layout board-editor"
            layout={layout}
            cols={GRID_COLS}
            rowHeight={GRID_ROW_HEIGHT}
            margin={[GRID_GAP, GRID_GAP]}
            containerPadding={[GRID_GAP, GRID_GAP]}
            compactType={null}
            preventCollision={false}
            allowOverlap={false}
            resizeHandles={[...RESIZE_HANDLES]}
            draggableHandle=".dg-drag"
            draggableCancel=".no-drag"
            onDragStart={rememberDrag}
            onResizeStart={rememberDrag}
            onDragStop={finishDrag}
            onResizeStop={finishDrag}
            onLayoutChange={applyLayout}
          >
            {widgets.map((widget) => (
              <div key={widget.id} className="widget-slot-host">
                <WidgetCard
                  widget={widget}
                  date={date}
                  editable
                  actions={
                    <div className="toolbar" style={{ gap: 2 }}>
                      <button
                        className="btn btn-sm btn-ghost"
                        title="配置数据集 / 维度 / 指标 / 筛选 / 外观"
                        onClick={() => setConfigEdit(widget)}
                      >
                        设置
                      </button>
                      <button className="btn btn-sm btn-ghost" onClick={() => duplicate(widget)}>复制</button>
                      <button className="btn btn-sm btn-danger" onClick={() => remove(widget)}>
                        删除
                      </button>
                    </div>
                  }
                />
              </div>
            ))}
          </Grid>
        )
      ) : (
        <WidgetGrid layout={{ widgets }} date={date} />
      )}

      {paletteOpen && (
        <Modal title="添加组件" wide onClose={() => setPaletteOpen(false)}>
          {catalog.isLoading && <Loading />}
          <div className="preset-grid">
            {Object.entries(
              (catalog.data?.presets || []).reduce<Record<string, WidgetCatalog["presets"]>>((groups, preset) => {
                (groups[preset.group] = groups[preset.group] || []).push(preset);
                return groups;
              }, {}),
            ).map(([group, items]) => (
              <div className="preset-group" key={group}>
                <div className="preset-group-title">{group}</div>
                {items.map((preset) => (
                  <button key={preset.key} className="preset-card" onClick={() => addPreset(preset)}>
                    <div className="preset-top">
                      <span className="preset-title">{preset.title}</span>
                      <span className="badge">{preset.type}</span>
                    </div>
                    <div className="preset-desc">{preset.desc}</div>
                  </button>
                ))}
              </div>
            ))}
          </div>
        </Modal>
      )}

      {configEdit && catalog.data && (
        <WidgetConfigModal
          widget={configEdit}
          catalog={catalog.data}
          date={date}
          onClose={() => setConfigEdit(null)}
          onApply={applyConfig}
        />
      )}
    </>
  );
}
