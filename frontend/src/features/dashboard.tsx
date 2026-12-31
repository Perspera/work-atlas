import { useQuery } from "@tanstack/react-query";
import { useState, type CSSProperties, type ReactNode } from "react";
import { createPortal } from "react-dom";

import { api } from "../lib/api";
import { money, num, pct } from "../lib/format";
import { GRID_ROW_HEIGHT, gridCanvasHeight, gridItemStyle } from "../lib/grid";
import {
  appearanceClassName,
  appearanceVars,
  resolveChartFontSize,
  resolveKpiColor,
  resolveKpiValueSize,
  sanitizeAppearance,
  type WidgetAppearance,
} from "../lib/widget-appearance";
import { BarChart, DonutChart, FunnelChart, LineChart } from "../components/charts";
import { Empty, Loading } from "../components/ui";
import { InboundWidgetCard } from "./inbound-widgets";
import { PendingDetailModal } from "./pending-detail";

export interface LayoutWidget {
  id: string;
  type: "kpi" | "bar" | "line" | "pie" | "funnel" | "table" | "detail" | "alert" | "progress" | "text" | "cards" | "inbound";
  title: string;
  spec?: Record<string, unknown>;
  text?: string;
  x: number;
  y: number;
  w: number;
  h: number;
  /** 展示层外观（字号/颜色/卡片样式），与几何一起存在 layout_json 里。 */
  appearance?: WidgetAppearance;
}

export interface Layout {
  widgets: LayoutWidget[];
}

type WidgetSeries = {
  name: string;
  values: number[];
  metric?: string;
  /** 后端可选返回的单位（如「行/小时」），用于人效判定。 */
  unit?: string;
};

interface WidgetColumn {
  key: string;
  label: string;
  align?: string;
  /** 单元格格式：yuan=按元显示（服务端已是元，勿再按万元换算）。 */
  format?: string;
}

export type WidgetData =
  | { kind: "value"; value: number | string; metric: string; label: string; unit?: string; delta?: number | null; prev_value?: number | string; prev_date?: string; eta?: string; eta_remaining?: number }
  | { kind: "series"; categories: string[]; series: WidgetSeries[]; dimension?: string }
  | { kind: "funnel"; items: { label: string; value: number }[] }
  | { kind: "rows"; rows: Record<string, unknown>[]; columns: WidgetColumn[]; total?: number; empty_text?: string; summary?: Record<string, number | null> }
  | { kind: "text"; text: string };

/** 组件级配色：默认单色，马卡龙/多巴胺为可选色系（与旧版 COLOR_SCHEMES 一致）。 */
const COLOR_SCHEMES: Record<string, string[]> = {
  "": ["#1d5fbf"],
  macaron: ["#b25c7a", "#4a7ba7", "#4f8f6a", "#b3832e", "#7c67a8", "#3f8e93"],
  dopamine: ["#ff5d8f", "#ff9f1c", "#e0b100", "#2ec4b6", "#3a86ff", "#8e44ad"],
};

export function paletteFor(spec?: Record<string, unknown>): string[] | null {
  if (!spec) return null;
  const scheme = spec.color_scheme as string | undefined;
  const single = spec.color as string | undefined;
  if (!scheme && !single) return null;
  const colors = COLOR_SCHEMES[scheme || ""] || null;
  if (single) {
    return colors ? [single, ...colors.filter((c) => c !== single)] : [single];
  }
  return colors;
}

/** 人效类指标：值是「行/小时」，按 1 位小数展示，不能套百分比。与旧版 web/app.js:2806-2826 一致。 */
const PER_HOUR_METRICS = new Set([
  "pick_rate", "check_rate", "labor_rate",
  "pick_group_rate", "check_group_rate", "rate",
  "receive_rate", "putaway_rate", "receive_group_rate", "flexible_group_rate",
]);

/** 是否「行/小时」人效指标：以后端 unit 为准，集合用于兜底（series/rows 不带 unit）。 */
function isPerHour(metric: string, unit?: string) {
  return (unit || "").includes("/小时") || PER_HOUR_METRICS.has(metric);
}

/** 工时类指标：1 位小数 + h。 */
const HOURS_METRICS = new Set([
  "labor_hours",
  "hours",
  "pick_group_hours",
  "check_group_hours",
  "pick_hours",
  "check_hours",
  "cycle_avg",
  "cycle_max",
  "pick_lag_avg",
  "check_lag_avg",
  "out_lag_avg",
]);

/** KPI 取值与单位，逐条对齐旧版 web/app.js:2806-2826 的 drawData 分支。 */
function formatKpi(metric: string, value: number | string | null | undefined, unit?: string) {
  const metricUnit = unit || "";
  const isAmount = metric === "amount" || /_amount$/.test(metric);
  if (value === null || value === undefined) {
    return { text: "-", unit: isAmount ? metricUnit || "万元" : metricUnit };
  }
  if (typeof value === "string") return { text: value, unit: metricUnit };
  if (isPerHour(metric, metricUnit)) return { text: num(value, 1), unit: metricUnit || "行/小时" };
  if (metric.includes("_rate")) return { text: pct(value), unit: "" };
  if (HOURS_METRICS.has(metric)) return { text: num(value, 1), unit: metricUnit || "h" };
  return { text: num(value, isAmount ? 2 : 0), unit: isAmount ? metricUnit || "万元" : metricUnit };
}

const DIMENSION_LABELS: Record<string, string> = {
  route: "承运商 / 线路",
  zone: "库区",
  region: "区域",
  doc_type: "单据类型",
  dealer: "经销商",
  wave: "波次",
  carrier_tms: "运输承运商",
  status: "发运状态",
  hour: "小时",
  date: "日期",
  erp_status: "ERP回传状态",
  person: "人员",
  pick_person: "拣货人",
  check_person: "复核人",
  warehouse: "仓库",
  freight_free: "是否免运费",
};

function dimensionLabel(dimension?: string) {
  return (dimension && DIMENSION_LABELS[dimension]) || "维度";
}

/** 表格单元格：与旧版 web/app.js:2636-2648 seriesToTable 的取值规则一致。 */
function tableCell(metric: string, value: number | null | undefined) {
  if (value === null || value === undefined) return "-";
  if (isPerHour(metric)) return num(value, 1);
  if (metric.includes("_rate")) return pct(value);
  return num(value, metric === "amount" || /_amount$/.test(metric) ? 2 : 0);
}

/** table / detail 组件：后端返回的是 series，需在前端转成表格（旧版 seriesToTable 同构）。 */
function TableBody({ data }: { data: Extract<WidgetData, { kind: "series" }> }) {
  if (!data.categories.length) return <Empty text="暂无数据" />;
  return (
    <div className="table-wrap" style={{ maxHeight: "100%" }}>
      <table className="tbl">
        <thead>
          <tr>
            <th>{dimensionLabel(data.dimension)}</th>
            {data.series.map((series) => (
              <th key={series.metric || series.name} className="num">
                {series.name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {data.categories.map((label, index) => (
            <tr key={`${label}-${index}`}>
              <td className="nowrap">{label}</td>
              {data.series.map((series) => (
                <td key={series.metric || series.name} className="num">
                  {tableCell(series.metric || "", series.values[index])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function SeriesBody({
  data,
  type,
  stacked,
  palette,
  showValues,
  fontSize,
  labelColor,
  orientation,
  spec,
}: {
  data: Extract<WidgetData, { kind: "series" }>;
  type: string;
  stacked?: boolean;
  palette?: string[] | null;
  showValues?: boolean;
  fontSize?: number;
  labelColor?: string;
  /** 柱状图方向：auto=分类多时自动横向；vertical/horizontal 强制。 */
  orientation?: "auto" | "vertical" | "horizontal";
  /** 组件配置：目标线、Y 轴范围等（与 charts 组件参数对接）。 */
  spec?: Record<string, unknown>;
}) {
  if (type === "pie") {
    const first = data.series[0];
    const rows = data.categories.map((label, index) => ({ label, value: Number(first?.values[index] || 0) }));
    return (
      <DonutChart
        rows={rows}
        height="100%"
        palette={palette || undefined}
        showValues={showValues}
        fontSize={fontSize}
        labelColor={labelColor}
      />
    );
  }
  if (type === "progress") {
    // 进度条按 *_rate 指标取比率：优先出库，其次复核/拣货；取不到就找任意 *_rate。
    const rateIndex = (() => {
      for (const metric of ["out_rate", "checked_rate", "picked_rate"]) {
        const index = data.series.findIndex((item) => item.metric === metric);
        if (index >= 0) return index;
      }
      return data.series.findIndex(
        (item) => (item.metric || "").endsWith("_rate") && !isPerHour(item.metric || "", item.unit),
      );
    })();
    // 右侧显示的量取第一个非比率序列（一般是行数），没有就用第一条。
    const labelSeries =
      data.series.find((item) => !(item.metric || "").endsWith("_rate")) || data.series[0];
    // 配色只改“进行中”的填充色；100% 仍用成功绿，保留状态语义。
    const barColor = palette?.[0] || "#1d5fbf";
    return (
      <div style={{ padding: "4px 2px", height: "100%", overflow: "auto" }}>
        {data.categories.map((label, index) => {
          const rate = rateIndex >= 0 ? Number(data.series[rateIndex]?.values[index] || 0) : 0;
          return (
            <div key={label} style={{ marginBottom: 8 }}>
              <div className="small" style={{ display: "flex", justifyContent: "space-between" }}>
                <span>{label}</span>
                <span className="muted">
                  {pct(rate)} · {num(Number(labelSeries?.values[index] || 0))}
                </span>
              </div>
              <div style={{ height: 6, background: "#eef1f6", borderRadius: 4, marginTop: 3 }}>
                <div
                  style={{
                    width: `${Math.min(100, rate * 100)}%`,
                    height: "100%",
                    borderRadius: 4,
                    background: rate >= 0.999 ? "#0b8a63" : barColor,
                  }}
                />
              </div>
            </div>
          );
        })}
      </div>
    );
  }
  if (type === "line") {
    const target = Number((spec || {}).target);
    const yMin = Number((spec || {}).y_min);
    const yMax = Number((spec || {}).y_max);
    const rateSeries = data.series.some((item) => (item.metric || "").endsWith("_rate"));
    // 目标线用一条「目标 x%」虚线序列而不是 markLine：markLine 在部分主题下不渲染。
    const series = Number.isFinite(target)
      ? [
          ...data.series,
          {
            name: `目标 ${target}%`,
            values: data.categories.map(() => target),
            dashed: true,
            labels: false,
            color: "#be123c",
          },
        ]
      : data.series;
    return (
      <LineChart
        categories={data.categories}
        series={series}
        height="100%"
        palette={palette || undefined}
        showValues={showValues}
        fontSize={fontSize}
        labelColor={labelColor}
        labelSuffix={rateSeries ? "%" : undefined}
        yMin={Number.isFinite(yMin) ? yMin : undefined}
        yMax={Number.isFinite(yMax) ? yMax : undefined}
      />
    );
  }
  const horizontal =
    orientation === "horizontal" || (orientation !== "vertical" && data.categories.length > 8);
  const barRate = data.series.some((item) => (item.metric || "").endsWith("_rate"));
  return (
    <BarChart
      categories={data.categories}
      series={data.series}
      height="100%"
      horizontal={horizontal}
      stacked={stacked}
      palette={palette || undefined}
      showValues={showValues}
      fontSize={fontSize}
      labelColor={labelColor}
      labelSuffix={barRate ? "%" : undefined}
    />
  );
}

function CardsBody({ data }: { data: Extract<WidgetData, { kind: "series" }> }) {
  if (!data.categories.length) return <Empty text="暂无数据" />;
  const primary = data.series[0];
  const secondary = data.series[1];
  return (
    <div className="board-cards">
      {data.categories.map((label, index) => {
        const value = primary ? Number(primary.values[index] || 0) : 0;
        const sub = secondary ? Number(secondary.values[index] || 0) : null;
        return (
          <div className="board-card-item" key={label}>
            <div className="board-card-label">{label}</div>
            <div className="board-card-value">
              {num(value)}
              <span className="board-card-unit">{primary?.unit || "个"}</span>
            </div>
            {sub !== null && (
              <div className="board-card-sub">{num(sub)} 行</div>
            )}
          </div>
        );
      })}
    </div>
  );
}

function RowsBody({ data }: { data: Extract<WidgetData, { kind: "rows" }> }) {
  if (!data.rows.length) return <Empty text={data.empty_text || "暂无数据"} />;
  const summary = data.summary;
  return (
    <div className="table-wrap" style={{ maxHeight: "100%" }}>
      <table className="tbl">
        <thead>
          <tr>
            {data.columns.map((column) => (
              <th key={column.key} className={column.align === "right" ? "num" : ""}>
                {column.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {data.rows.map((row, index) => (
            <tr
              key={String(row.group_no ?? row.id ?? index)}
              className={row.overdue === true ? "danger-row" : ""}
            >
              {data.columns.map((column) => {
                const value = row[column.key];
                const perHour = isPerHour(column.key);
                const isRate = !perHour && column.key.endsWith("_rate");
                const isAmount = column.key === "amount" && typeof value === "number";
                return (
                  <td key={column.key} className={column.align === "right" ? "num" : ""}>
                    {perHour
                      ? num(value as number, 1)
                      : isRate
                        ? pct(value as number)
                        : isAmount
                          ? column.format === "yuan"
                            ? num(value as number, 2)
                            : money(value as number)
                          : (value as string) ?? "-"}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
        {summary && (
          <tfoot>
            <tr>
              {data.columns.map((column, index) => {
                const value = summary[column.key];
                const perHour = isPerHour(column.key);
                const isRate = !perHour && column.key.endsWith("_rate");
                const isAmount = column.key === "amount" && typeof value === "number";
                return (
                  <td key={column.key} className={column.align === "right" ? "num" : ""}>
                    {index === 0
                      ? "合计"
                      : value === null || value === undefined
                        ? ""
                        : perHour
                          ? num(value, 1)
                          : isRate
                            ? pct(value)
                            : isAmount
                              ? column.format === "yuan"
                                ? num(value, 2)
                                : money(value)
                              : typeof value === "number"
                                ? num(value)
                                : String(value)}
                  </td>
                );
              })}
            </tr>
          </tfoot>
        )}
      </table>
    </div>
  );
}

export function WidgetBody({
  type,
  data,
  stacked,
  palette,
  showValues,
  title,
  fontSize,
  labelColor,
  valueColor,
  orientation,
  spec,
}: {
  type: LayoutWidget["type"];
  data: WidgetData;
  stacked?: boolean;
  palette?: string[] | null;
  showValues?: boolean;
  title?: string;
  fontSize?: number;
  labelColor?: string;
  /** KPI 数字颜色（外观数字色 > 配色 > 默认）。 */
  valueColor?: string;
  orientation?: "auto" | "vertical" | "horizontal";
  spec?: Record<string, unknown>;
}) {
  if (data.kind === "text") return <div className="widget-text">{data.text}</div>;
  if (data.kind === "value") {
    const kpi = formatKpi(data.metric, data.value, data.unit);
    const trend = typeof data.delta === "number" && Number.isFinite(data.delta) ? data.delta : null;
    return (
      <>
        <div className="kpi-label">{title || data.label}</div>
        <div className="kpi-value" style={valueColor ? { color: valueColor } : undefined}>
          {kpi.text}
          {kpi.unit && <span className="kpi-unit">{kpi.unit}</span>}
        </div>
        <div className="kpi-sub">
          {trend !== null && data.prev_date && (
            <span className={trend >= 0 ? "kpi-up" : "kpi-down"}>
              较 {/^\d{4}-\d{2}-\d{2}$/.test(String(data.prev_date))
                ? String(data.prev_date).slice(5)
                : String(data.prev_date)} {trend >= 0 ? "▲" : "▼"} {pct(Math.abs(trend))}
            </span>
          )}
        </div>
        {data.eta && <div className="kpi-eta">预计完成 {data.eta}</div>}
      </>
    );
  }
  if (data.kind === "funnel") {
    return (
      <FunnelChart
        rows={data.items}
        height="100%"
        palette={palette || undefined}
        fontSize={fontSize}
        labelColor={labelColor}
      />
    );
  }
  if (data.kind === "rows") return <RowsBody data={data} />;
  if (data.kind === "series") {
    if (type === "cards") return <CardsBody data={data} />;
    // table/detail 也要画成表格：旧版 web/app.js:2916 对这两种类型走 seriesToTable。
    if (type === "table" || type === "detail") return <TableBody data={data} />;
    return (
      <SeriesBody
        data={data}
        type={type}
        stacked={stacked}
        palette={palette}
        showValues={showValues}
        fontSize={fontSize}
        labelColor={labelColor}
        orientation={orientation}
        spec={spec}
      />
    );
  }
  return null;
}

export interface WidgetContext {
  period?: "week" | "month" | "quarter";
  offset?: number;
}

// ---- 组件取数批处理（M2 P1-2 / P1 快慢拆组）：KPI 快卡片先行渲染，避免被重图表/明细表队头阻塞 ----
type WidgetBatchResponse = {
  items?: Array<{ index: number; data?: WidgetData; error?: string }>;
};
type WidgetQueueItem = {
  payload: Record<string, unknown>;
  resolve: (value: WidgetData) => void;
  reject: (reason: Error) => void;
};
const FAST_WIDGET_TYPES = new Set(["kpi", "progress", "text", "alert"]);
const HEAVY_BATCH_SIZE = 12;
const HEAVY_CONCURRENCY = 2;

let fastWidgetQueue: WidgetQueueItem[] = [];
let heavyWidgetQueue: WidgetQueueItem[] = [];
let widgetTimer = 0;

export function enqueueWidgetFetch(payload: Record<string, unknown>): Promise<WidgetData> {
  return new Promise<WidgetData>((resolve, reject) => {
    const wtype = String(payload.widget_type || "");
    if (FAST_WIDGET_TYPES.has(wtype)) {
      fastWidgetQueue.push({ payload, resolve, reject });
    } else {
      heavyWidgetQueue.push({ payload, resolve, reject });
    }
    if (!widgetTimer) widgetTimer = window.setTimeout(flushWidgetBatch, 16);
  });
}

async function sendWidgetChunk(part: WidgetQueueItem[]) {
  try {
    const res = await api<WidgetBatchResponse>("/api/widgets/batch", {
      method: "POST",
      body: { items: part.map((item) => item.payload) },
    });
    const byIndex = new Map((res.items || []).map((item) => [item.index, item]));
    part.forEach((item, index) => {
      const hit = byIndex.get(index);
      if (hit && !hit.error && hit.data !== undefined) item.resolve(hit.data);
      else item.reject(new Error(hit?.error || "组件取数失败"));
    });
  } catch (err) {
    const error = err instanceof Error ? err : new Error(String(err));
    part.forEach((item) => item.reject(error));
  }
}

async function flushWidgetBatch() {
  const fastBatch = fastWidgetQueue;
  const heavyBatch = heavyWidgetQueue;
  fastWidgetQueue = [];
  heavyWidgetQueue = [];
  widgetTimer = 0;

  const fastChunks: WidgetQueueItem[][] = [];
  for (let start = 0; start < fastBatch.length; start += 40) {
    fastChunks.push(fastBatch.slice(start, start + 40));
  }
  const heavyChunks: WidgetQueueItem[][] = [];
  for (let start = 0; start < heavyBatch.length; start += HEAVY_BATCH_SIZE) {
    heavyChunks.push(heavyBatch.slice(start, start + HEAVY_BATCH_SIZE));
  }

  const runHeavy = async () => {
    let cursor = 0;
    const workers = Array.from({ length: Math.min(HEAVY_CONCURRENCY, heavyChunks.length) }, async () => {
      while (cursor < heavyChunks.length) {
        const chunk = heavyChunks[cursor++];
        await sendWidgetChunk(chunk);
      }
    });
    await Promise.all(workers);
  };

  await Promise.all([
    ...fastChunks.map((chunk) => sendWidgetChunk(chunk)),
    runHeavy(),
  ]);
}

function GenericWidgetCard({
  widget,
  date,
  mode = "live",
  actions,
  fontSize,
  rowHeight,
  editable = false,
  context,
}: {
  widget: LayoutWidget;
  date: string;
  mode?: "live" | "archive";
  actions?: ReactNode;
  fontSize?: number;
  /** 只读/大屏可覆盖行高，KPI 数字自适应据此计算；编辑器用默认 64。 */
  rowHeight?: number;
  /** 编辑器内：渲染拖拽手柄与操作按钮；只读页面不渲染任何编辑元素。 */
  editable?: boolean;
  /** 汇总页的周期上下文；其他页面为空。 */
  context?: WidgetContext;
}) {
  const [pendingDate, setPendingDate] = useState<string | null>(null);
  const { data, isLoading, error } = useQuery({
    queryKey: ["widget", widget.type, widget.id, date, mode, widget.spec, context],
    queryFn: () =>
      enqueueWidgetFetch({
        widget_type: widget.type,
        date,
        spec: widget.spec,
        text: widget.text,
        mode,
        ...(context?.period ? { period: context.period } : {}),
        ...(typeof context?.offset === "number" ? { offset: context.offset } : {}),
      }),
  });
  const appearance = sanitizeAppearance(widget.appearance);
  const palette = paletteFor(widget.spec);
  const showValues = widget.spec?.show_values !== false;
  const isKpi = widget.type === "kpi";
  // 旧版 web/app.js:2848-2855：非大屏模式下，待组波行数/金额 KPI 可点击查看待组波明细。
  const pendingClickable =
    isKpi &&
    !editable &&
    data?.kind === "value" &&
    (data.metric === "unregistered_lines" || data.metric === "unregistered_amount");
  const openPendingDetail = () => {
    if (typeof document !== "undefined" && document.body.classList.contains("screen-mode")) return;
    setPendingDate(date);
  };
  const hideHead = appearance?.hideHead === true;
  const chartFontSize = resolveChartFontSize(appearance, fontSize);
  const baseStyle = appearanceVars(appearance) as CSSProperties;
  const rawOrientation = widget.spec?.orientation;
  const orientation: "auto" | "vertical" | "horizontal" =
    rawOrientation === "horizontal" || rawOrientation === "vertical" ? rawOrientation : "auto";

  const body = isLoading ? (
    <Loading />
  ) : error ? (
    <div className="widget-error">{(error as Error).message}</div>
  ) : data ? (
    <WidgetBody
      type={widget.type}
      data={data}
      stacked={widget.spec?.stacked === true}
      palette={palette}
      showValues={showValues}
      title={widget.title}
      fontSize={chartFontSize}
      labelColor={appearance?.textColor}
      valueColor={isKpi ? resolveKpiColor(appearance, palette) : undefined}
      orientation={orientation}
      spec={widget.spec}
    />
  ) : null;

  if (isKpi) {
    const kpiStyle = {
      ...baseStyle,
      "--w-value-size": `${resolveKpiValueSize(appearance, widget.h, rowHeight)}px`,
    } as CSSProperties;
    return (
      <>
        <div
          className={`widget ${appearanceClassName(appearance)} kpi${editable ? " dg-drag" : ""}${
            pendingClickable ? " kpi-clickable" : ""
          }`}
          style={kpiStyle}
          data-type="kpi"
          title={pendingClickable ? "点击查看待组波明细" : undefined}
          role={pendingClickable ? "button" : undefined}
          tabIndex={pendingClickable ? 0 : undefined}
          onClick={pendingClickable ? openPendingDetail : undefined}
          onKeyDown={
            pendingClickable
              ? (event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    openPendingDetail();
                  }
                }
              : undefined
          }
        >
          {editable && <span className="widget-grip" aria-hidden="true" />}
          {editable && actions ? <div className="widget-actions no-drag">{actions}</div> : null}
          <div className="kpi-body">{body}</div>
        </div>
        {pendingDate &&
          createPortal(
            <PendingDetailModal date={pendingDate} onClose={() => setPendingDate(null)} />,
            document.body,
          )}
      </>
    );
  }

  return (
    <section
      className={`widget ${appearanceClassName(appearance)} panel`}
      style={baseStyle}
      data-type={widget.type}
    >
      {!hideHead && (
        <div className={`panel-head${editable ? " dg-drag" : ""}`} title={editable ? "拖动这里移动组件" : undefined}>
          <div className="panel-title">{widget.title}</div>
          {editable && actions ? <div className="widget-actions no-drag">{actions}</div> : null}
        </div>
      )}
      {hideHead && editable && (
        <>
          <span className="widget-grip dg-drag" title="拖动移动组件" aria-hidden="true" />
          {actions ? <div className="widget-actions no-drag">{actions}</div> : null}
        </>
      )}
      <div className="panel-body">
        <div className="widget-body-inner">{body}</div>
      </div>
    </section>
  );
}

export function WidgetCard(props: Parameters<typeof GenericWidgetCard>[0]) {
  if (props.widget.type === "inbound") {
    return (
      <InboundWidgetCard
        widget={props.widget}
        date={props.date}
        actions={props.actions}
        fontSize={props.fontSize}
        rowHeight={props.rowHeight}
        editable={props.editable}
      />
    );
  }
  return <GenericWidgetCard {...props} />;
}

/**
 * 只读渲染：与看板编辑器（react-grid-layout）用同一套几何（lib/grid.ts），
 * 保证「编辑器里长什么样，页面上就是什么样」。不再对 KPI 做单独的数字带排版。
 */
export function WidgetGrid({
  layout,
  date,
  mode = "live",
  rowHeight = GRID_ROW_HEIGHT,
  fontSize,
  context,
}: {
  layout: Layout;
  date: string;
  mode?: "live" | "archive";
  rowHeight?: number;
  /** 图表内文字字号（ECharts 画布渲染，需显式传入才能放大）；组件外观字号优先。 */
  fontSize?: number;
  context?: WidgetContext;
}) {
  const widgets = layout.widgets || [];
  if (!widgets.length) return <Empty text="这个页面还没有组件" />;

  const rows = Math.max(...widgets.map((item) => item.y + item.h), 1);
  return (
    <div className="widget-grid" style={{ position: "relative", height: gridCanvasHeight(rows, rowHeight) }}>
      {widgets.map((widget) => (
        <div key={widget.id} className="widget-slot" style={gridItemStyle(widget, rowHeight)}>
          <WidgetCard widget={widget} date={date} mode={mode} fontSize={fontSize}
            rowHeight={rowHeight} context={context} />
        </div>
      ))}
    </div>
  );
}

export function usePageLayout(pageKey: string) {
  return useQuery({
    queryKey: ["page", pageKey],
    queryFn: () =>
      api<{
        key: string;
        name: string;
        layout: Layout;
        source: string;
        can_edit: boolean;
        can_publish: boolean;
        public_version: number;
        personal_version: number;
      }>(`/api/pages/${pageKey}`),
    // 布局随时可能被编辑/发布改动：页面挂载一定要取最新的，不用 30s 缓存。
    staleTime: 0,
  });
}
