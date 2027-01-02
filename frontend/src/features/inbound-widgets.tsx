import { useState, type CSSProperties, type ReactNode } from "react";

import { DonutChart, LineChart } from "../components/charts";
import { Empty, Loading } from "../components/ui";
import { num, pct } from "../lib/format";
import {
  appearanceClassName,
  appearanceVars,
  paletteFor,
  resolveChartFontSize,
  resolveKpiColor,
  sanitizeAppearance,
} from "../lib/widget-appearance";
import {
  DEFAULT_ALERT_KEY,
  EMPTY_LOAD_KPI,
  EMPTY_TOMORROW,
  EMPTY_UNRECEIVED,
  EMPTY_UNSHIPPED,
  PIE_PALETTE,
  PUTAWAY_COLOR,
  RECEIVE_COLOR,
  addDays,
  alertRule,
  alertSub,
  asnStatusLabel,
  centerLabel,
  fmtArrival,
  fmtRange,
  maskPlate,
  niceCeil,
  pctValue,
  qtyText,
  shortDate,
  useInboundBoard,
  useInboundEtaMutation,
  useInboundOverview,
  wan,
  wanValue,
  type AlertDetails,
  type AlertItem,
  type CenterRow,
  type LoadRow,
  type PendingZone,
} from "./inbound-data";

export const INBOUND_KPI_BLOCKS = new Set([
  "kpi_transit",
  "kpi_unshipped",
  "kpi_tomorrow",
  "kpi_arrived_today",
  "kpi_today_received",
  "kpi_today_putaway",
  "kpi_month_received",
  "kpi_month_unreceived",
]);

/** 图表板块（柱状 / 折线）：支持「配色」与「显示数值」。 */
export const INBOUND_CHART_BLOCKS = new Set([
  "pending_by_date_zone",
  "hourly_lines",
  "hourly_amount",
  "daily_lines",
  "daily_amount",
]);

/** 表格旁带环形图的板块：配色与「显示数值」作用于环形图。 */
export const INBOUND_DONUT_BLOCKS = new Set([
  "unreceived_by_source",
  "received_vs_putaway",
  "pending_by_zone",
]);

/** 消费组件「配色」的板块（KPI 数字 / 图表 / 环形图）。 */
export const INBOUND_COLOR_BLOCKS = new Set([
  ...INBOUND_KPI_BLOCKS,
  ...INBOUND_CHART_BLOCKS,
  ...INBOUND_DONUT_BLOCKS,
]);

export interface InboundWidgetLike {
  id: string;
  type: string;
  title: string;
  spec?: Record<string, unknown>;
  appearance?: unknown;
  x: number;
  y: number;
  w: number;
  h: number;
}

function useModel(date: string) {
  const overviewQuery = useInboundOverview(date);
  const boardQuery = useInboundBoard(date);
  const overview = overviewQuery.data;
  const board = boardQuery.data;
  const live = overview?.live;
  const month = overview?.month;
  const pending = overview?.pending;
  const transit = board?.kpi.transit || EMPTY_LOAD_KPI;
  const arrivedToday = board?.kpi.arrived_today || EMPTY_LOAD_KPI;
  const tomorrow = board?.kpi.tomorrow || EMPTY_TOMORROW;
  const unshipped = board?.kpi.unshipped || EMPTY_UNSHIPPED;
  const unreceived = board?.kpi.unreceived || EMPTY_UNRECEIVED;
  return {
    overview,
    board,
    live,
    month,
    pending,
    transit,
    arrivedToday,
    tomorrow,
    unshipped,
    unreceived,
    alerts: board?.alerts || [],
    details: board?.alert_details,
    isLoading: overviewQuery.isLoading || boardQuery.isLoading,
    error: overviewQuery.error || boardQuery.error,
  };
}

function StateGate({
  loading,
  error,
  children,
}: {
  loading: boolean;
  error: unknown;
  children: ReactNode;
}) {
  if (loading) return <Loading />;
  if (error) return <Empty text={(error as Error).message} />;
  return <>{children}</>;
}

function KpiValue({ label, value, unit, sub }: { label?: string; value: ReactNode; unit?: string; sub?: ReactNode }) {
  return (
    <>
      {label ? <div className="kpi-label">{label}</div> : null}
      <div className="kpi-value">
        {value}
        {unit ? <span className="kpi-unit">{unit}</span> : null}
      </div>
      {sub ? <div className="kpi-sub">{sub}</div> : null}
    </>
  );
}

function KpiDuo({ label, lines, amount, sub }: { label: string; lines: number; amount: number; sub?: ReactNode }) {
  return (
    <>
      <div className="kpi-label">{label}</div>
      <div className="in-kpi-duo">
        <div>
          <div className="in-kpi-duo-label">行数(行)</div>
          <div className="kpi-value">{num(lines)}</div>
        </div>
        <div>
          <div className="in-kpi-duo-label">金额(万元)</div>
          <div className="kpi-value">{wan(amount)}</div>
        </div>
      </div>
      {sub ? <div className="kpi-sub">{sub}</div> : null}
    </>
  );
}

function CenterTable({ rows, emptyText }: { rows: CenterRow[]; emptyText: string }) {
  const sum = rows.reduce(
    (acc, row) => ({
      loads: acc.loads + row.loads,
      supplement: acc.supplement + row.supplement,
      load_groups: acc.load_groups + row.load_groups,
      boxes: acc.boxes + row.boxes,
      skus: acc.skus + row.skus,
      qty: acc.qty + row.qty,
      amount: acc.amount + row.amount,
    }),
    { loads: 0, supplement: 0, load_groups: 0, boxes: 0, skus: 0, qty: 0, amount: 0 },
  );
  return (
    <div className="table-wrap">
      <table className="tbl">
        <thead>
          <tr>
            <th>中心仓</th>
            <th className="num">车次</th>
            <th className="num">单箱补录(单)</th>
            <th className="num">装载单</th>
            <th className="num">箱数</th>
            <th className="num">品种数</th>
            <th className="num">数量(件)</th>
            <th className="num">金额(万元)</th>
          </tr>
        </thead>
        <tbody>
          {rows.length === 0 ? (
            <tr>
              <td colSpan={8} className="empty-cell">{emptyText}</td>
            </tr>
          ) : (
            rows.map((row) => (
              <tr key={row.center_name}>
                <td>{centerLabel(row.center_name)}</td>
                <td className="num">{num(row.loads)}</td>
                <td className="num">{num(row.supplement)}</td>
                <td className="num">{num(row.load_groups)}</td>
                <td className="num">{num(row.boxes)}</td>
                <td className="num">{num(row.skus)}</td>
                <td className="num">{qtyText(row.qty)}</td>
                <td className="num">{wan(row.amount)}</td>
              </tr>
            ))
          )}
        </tbody>
        {rows.length > 0 ? (
          <tfoot>
            <tr>
              <td>合计</td>
              <td className="num">{num(sum.loads)}</td>
              <td className="num">{num(sum.supplement)}</td>
              <td className="num">{num(sum.load_groups)}</td>
              <td className="num">{num(sum.boxes)}</td>
              <td className="num">{num(sum.skus)}</td>
              <td className="num">{qtyText(sum.qty)}</td>
              <td className="num">{wan(sum.amount)}</td>
            </tr>
          </tfoot>
        ) : null}
      </table>
    </div>
  );
}

function DonutBlock({
  rows,
  percentLabels,
  palette,
  showValues = true,
  fontSize,
  labelColor,
}: {
  rows: { label: string; value: number }[];
  unit: string;
  decimals?: number;
  percentLabels?: boolean;
  palette?: string[] | null;
  showValues?: boolean;
  fontSize?: number;
  labelColor?: string;
}) {
  if (!rows.length) return <div className="in-chart"><Empty text="暂无数据" /></div>;
  return (
    <div className="in-chart">
      <DonutChart
        rows={rows}
        height="100%"
        palette={palette || PIE_PALETTE}
        showValues={showValues}
        percentLabels={percentLabels}
        fontSize={fontSize}
        labelColor={labelColor}
      />
    </div>
  );
}

function heatBackground(color: string, ratio: number): string {
  const raw = String(color || "").trim();
  const match = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(raw);
  if (!match) return raw || "rgba(37, 99, 235, 0.12)";
  const hex = match[1].length === 3 ? match[1].split("").map((ch) => ch + ch).join("") : match[1];
  const value = parseInt(hex, 16);
  const r = (value >> 16) & 255;
  const g = (value >> 8) & 255;
  const b = value & 255;
  const alpha = Math.min(0.5, 0.08 + Math.max(0, Math.min(1, ratio)) * 0.34);
  return `rgba(${r}, ${g}, ${b}, ${alpha.toFixed(2)})`;
}

function InboundAlertsBlock({ date }: { date: string }) {
  const m = useModel(date);
  const etaMutation = useInboundEtaMutation();
  const [alertKey, setAlertKey] = useState(DEFAULT_ALERT_KEY);
  if (m.isLoading || m.error) {
    return <StateGate loading={m.isLoading} error={m.error}>{null}</StateGate>;
  }
  const board = m.board;
  const alerts = m.alerts;
  const details = m.details as AlertDetails | undefined;
  const confirmedWarehouses = board?.confirmed_warehouses || [];
  const alertsVisible = alerts.length > 0 && confirmedWarehouses.length > 0;
  const activeAlert = alerts.find((item) => item.key === alertKey) || alerts[0];
  const activeKey = activeAlert?.key || DEFAULT_ALERT_KEY;
  const anchor = board?.anchor_date || m.overview?.anchor_date || "";
  const visibleCodes = board?.scope?.warehouse_codes || m.overview?.scope.warehouse_codes || [];

  if (!board || !alertsVisible) {
    return <Empty text={board?.available ? "当前仓库未确认预警阈值或无预警数据" : "状态快照尚未接入"} />;
  }

  const etaOptions: { value: string; label: string }[] = [];
  for (let offset = 0; offset < 4; offset += 1) {
    const day = addDays(anchor, offset);
    for (const half of ["上午", "下午"]) etaOptions.push({ value: `${day}|${half}`, label: `${shortDate(day)} ${half}` });
  }
  const etaOptionsFor = (row: { eta_date?: string; eta_half?: string }) => {
    if (!row.eta_date) return etaOptions;
    const current = `${row.eta_date}|${row.eta_half || ""}`;
    if (etaOptions.some((opt) => opt.value === current)) return etaOptions;
    return [{ value: current, label: `${shortDate(row.eta_date)} ${row.eta_half}` }, ...etaOptions];
  };
  const onEtaChange = (row: { warehouse_code: string; load_id: string }, value: string) => {
    if (!row.load_id) return;
    const [etaDate, etaHalf] = value ? value.split("|") : ["", ""];
    etaMutation.mutate({ warehouse_code: row.warehouse_code, load_id: row.load_id, eta_date: etaDate || "", eta_half: etaHalf || "" });
  };
  const renderEta = (row: { warehouse_code: string; load_id: string; eta_date?: string; eta_half?: string; single?: boolean }, prefix = "in-eta") => (
    <select
      id={row.load_id ? `${prefix}-${row.warehouse_code}-${row.load_id}` : undefined}
      className="select in-eta"
      aria-label={`预计到货时间 ${row.load_id}`}
      disabled={!row.load_id || row.single || etaMutation.isPending}
      value={row.eta_date ? `${row.eta_date}|${row.eta_half || ""}` : ""}
      onChange={(event) => onEtaChange(row, event.target.value)}
    >
      <option value="">未设置</option>
      {etaOptionsFor(row).map((opt) => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
    </select>
  );
  const focusEta = (wh: string, loadId: string) => {
    const el = document.getElementById(`in-eta-${wh}-${loadId}`) as HTMLSelectElement | null;
    if (el && !el.disabled) {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
      el.focus();
    }
  };

  const renderTransitOverdue = () => {
    const d = details?.transit_unconfirmed_overdue;
    const rows = d?.rows || [];
    return (
      <div className="table-wrap in-alert-table">
        <table className="tbl in-alert-tbl" style={{ minWidth: 900 }}>
          <colgroup>
            <col style={{ width: 136 }} /><col style={{ width: 112 }} /><col style={{ width: 112 }} />
            <col style={{ width: 190 }} /><col style={{ width: 74 }} /><col style={{ width: 58 }} /><col />
          </colgroup>
          <thead>
            <tr><th>装载号</th><th>中心仓</th><th>车牌</th><th>装载时间</th><th className="num">已等天数</th><th className="num">箱数</th><th>操作</th></tr>
          </thead>
          <tbody>
            {rows.length === 0 ? <tr><td colSpan={7} className="empty-cell">当前无在途超期未确认的装载单</td></tr> : rows.map((row) => (
              <tr key={`${row.warehouse_code}-${row.load_id}`}>
                <td title={row.load_id}>{row.load_id}</td>
                <td title={centerLabel(row.center_name)}>{centerLabel(row.center_name)}</td>
                <td>{maskPlate(row.plate_no)}</td>
                <td>{fmtRange(row.load_time, row.load_time_end)}</td>
                <td className="num">{num(row.waited_days)}</td>
                <td className="num">{num(row.boxes)}</td>
                <td className="nowrap">
                  {renderEta(row, "in-eta-overdue")}{" "}
                  <button type="button" className="btn btn-sm btn-ghost" onClick={() => focusEta(row.warehouse_code, row.load_id)}>设预计到货</button>
                </td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr><td>合计 {num(d?.total.loads || 0)} 车</td><td /><td /><td /><td /><td className="num">{num(d?.total.boxes || 0)}</td><td /></tr>
          </tfoot>
        </table>
      </div>
    );
  };
  const renderLoadOverdue = () => {
    const d = details?.box_unshipped_overdue;
    const rows = d?.rows || [];
    return (
      <div className="table-wrap in-alert-table">
        <table className="tbl in-alert-tbl" style={{ minWidth: 1090 }}>
          <colgroup>
            <col style={{ width: 190 }} /><col style={{ width: 112 }} /><col style={{ width: 132 }} />
            <col style={{ width: 122 }} /><col /><col style={{ width: 62 }} /><col style={{ width: 92 }} />
            <col style={{ width: 98 }} /><col style={{ width: 74 }} />
          </colgroup>
          <thead><tr><th>箱号</th><th>来源库房</th><th>外部单号</th><th>备件编码</th><th>备件名称</th><th className="num">数量</th><th className="num">金额(万元)</th><th className="num">装箱日期</th><th className="num">已等天数</th></tr></thead>
          <tbody>
            {rows.length === 0 ? <tr><td colSpan={9} className="empty-cell">当前无超期未装载的箱</td></tr> : rows.map((row, index) => (
              <tr key={`${row.warehouse_code}-${row.box_no}-${row.sku}-${index}`}>
                <td title={row.box_no}>{row.box_no}</td><td title={row.source_name}>{row.source_name}</td><td title={row.external_no || undefined}>{row.external_no || "—"}</td><td title={row.sku}>{row.sku}</td>
                <td title={row.sku_name}>{row.sku_name || "—"}</td><td className="num">{qtyText(row.qty)}</td>
                <td className="num">{wan(row.amount)}</td><td className="num">{shortDate(row.biz_date)}</td><td className="num">{num(row.waited_days)}</td>
              </tr>
            ))}
          </tbody>
          <tfoot><tr><td>合计 {num(d?.total.boxes || 0)} 箱</td><td /><td /><td /><td /><td className="num">{qtyText(d?.total.qty || 0)}</td><td className="num">{wan(d?.total.amount || 0)}</td><td /><td /></tr></tfoot>
        </table>
      </div>
    );
  };
  const renderArrivedOverdue = () => {
    const d = details?.arrived_not_received_overdue;
    const rows = d?.rows || [];
    const totalQty = rows.reduce((sum, row) => sum + row.qty, 0);
    return (
      <div className="table-wrap in-alert-table">
        <table className="tbl in-alert-tbl" style={{ minWidth: 1130 }}>
          <colgroup>
            <col style={{ width: 128 }} /><col style={{ width: 180 }} /><col style={{ width: 110 }} />
            <col style={{ width: 154 }} /><col style={{ width: 118 }} /><col /><col style={{ width: 60 }} />
            <col style={{ width: 60 }} /><col style={{ width: 88 }} /><col style={{ width: 74 }} />
          </colgroup>
          <thead><tr><th>装载号</th><th>箱号</th><th>中心仓</th><th>到货确认</th><th>备件编码</th><th>备件名称</th><th className="num">数量</th><th className="num">未收</th><th className="num">金额(万元)</th><th className="num">已到小时</th></tr></thead>
          <tbody>
            {rows.length === 0 ? <tr><td colSpan={10} className="empty-cell">当前无到货超 48 小时仍未收完的箱</td></tr> : rows.map((row, index) => (
              <tr key={`${row.warehouse_code}-${row.load_id}-${row.box_no}-${row.sku}-${index}`}>
                <td title={row.load_id || undefined}>{row.load_id || "—"}</td><td title={row.box_no}>{row.box_no}</td><td title={centerLabel(row.center_name)}>{centerLabel(row.center_name)}</td>
                <td>{fmtArrival(anchor, row.arrival_time)}</td><td title={row.sku}>{row.sku}</td><td title={row.sku_name}>{row.sku_name || "—"}</td>
                <td className="num">{qtyText(row.qty)}</td><td className="num">{qtyText(row.qty_open)}</td>
                <td className="num">{wan(row.amount)}</td><td className="num">{num(row.waited_hours)}</td>
              </tr>
            ))}
          </tbody>
          <tfoot><tr><td>合计 {num(d?.total.loads || 0)} 车 / {num(d?.total.boxes || 0)} 箱</td><td /><td /><td /><td /><td /><td className="num">{qtyText(totalQty)}</td><td className="num">{qtyText(d?.total.qty || 0)}</td><td className="num">{wan(d?.total.amount || 0)}</td><td /></tr></tfoot>
        </table>
      </div>
    );
  };
  const renderOpenOverdue = () => {
    const d = details?.unreceived_overdue;
    const shown = d?.shown || 20;
    const rows = (d?.rows || []).slice(0, shown);
    const typeLabel = (value: string) => (value === "01" ? "常规" : value === "04" ? "SR" : value || "—");
    return (
      <div className="table-wrap in-alert-table">
        <table className="tbl in-alert-tbl in-open-tbl" style={{ minWidth: 1280 }}>
          <colgroup>
            <col style={{ width: 88 }} /><col style={{ width: 68 }} /><col style={{ width: 112 }} />
            <col style={{ width: 136 }} /><col style={{ width: 46 }} /><col style={{ width: 104 }} />
            <col style={{ width: 118 }} /><col /><col style={{ width: 72 }} /><col style={{ width: 82 }} />
            <col style={{ width: 58 }} /><col style={{ width: 76 }} /><col style={{ width: 54 }} />
          </colgroup>
          <thead><tr><th>订单日期</th><th className="num">已等天数</th><th>收货单号</th><th>外部单号</th><th>类型</th><th>来源库房</th><th>备件编码</th><th>备件名称</th><th className="num">未收量(件)</th><th className="num">金额(元)</th><th className="num">未收箱</th><th className="num">未收装载单</th><th>状态</th></tr></thead>
          <tbody>
            {rows.length === 0 ? <tr><td colSpan={13} className="empty-cell">当前无未收超期的订单</td></tr> : rows.map((row, index) => (
              <tr key={`${row.warehouse_code}-${row.asn_no}-${row.sku}-${index}`}>
                <td>{shortDate(row.entry_date)}</td><td className="num">{num(row.waited_days)}</td><td title={row.asn_no}>{row.asn_no}</td>
                <td title={row.ext_no || (!row.ext_prefix ? undefined : "快照仅存外部单号前 2 位")}>{row.ext_no || row.ext_prefix || "—"}</td>
                <td>{typeLabel(row.asn_type)}</td><td title={row.source_name}>{row.source_name}</td><td title={row.sku}>{row.sku}</td>
                <td title={row.sku_name}>{row.sku_name || "—"}</td><td className="num">{qtyText(row.qty_open)}</td>
                <td className="num">{num(row.amount, 0)}</td>
                <td className="num">{row.box_count != null ? num(row.box_count) : "—"}</td>
                <td className="num">{row.load_count != null ? num(row.load_count) : "—"}</td>
                <td>{asnStatusLabel(row.asn_status)}</td>
              </tr>
            ))}
          </tbody>
          <tfoot><tr><td>共 {num(d?.total.orders || 0)} 单 / {num(d?.total.lines || 0)} 行（展示前 {num(shown)} 行）</td><td /><td /><td /><td /><td /><td /><td /><td className="num">{qtyText(d?.total.qty || 0)}</td><td className="num">{num(d?.total.amount || 0, 0)}</td><td /><td /><td /></tr></tfoot>
        </table>
      </div>
    );
  };
  const renderPutawayOverdue = () => {
    const d = details?.pending_putaway_overdue;
    const rows = d?.rows || [];
    return (
      <div className="table-wrap in-alert-table">
        <table className="tbl in-alert-tbl" style={{ minWidth: 1080 }}>
          <colgroup>
            <col style={{ width: 88 }} /><col style={{ width: 68 }} /><col style={{ width: 112 }} />
            <col style={{ width: 136 }} /><col style={{ width: 118 }} /><col /><col style={{ width: 108 }} />
            <col style={{ width: 90 }} /><col style={{ width: 78 }} /><col style={{ width: 90 }} />
          </colgroup>
          <thead><tr><th>收货日期</th><th className="num">已等天数</th><th>收货单号</th><th>外部单号</th><th>备件编码</th><th>备件名称</th><th>推荐库位</th><th>库区</th><th className="num">未上架量(件)</th><th className="num">金额(万元)</th></tr></thead>
          <tbody>
            {rows.length === 0 ? <tr><td colSpan={10} className="empty-cell">当前无已收货超期未上架的明细</td></tr> : rows.map((row, index) => (
              <tr key={`${row.warehouse_code}-${row.recv_no}-${row.part_code}-${index}`}>
                <td>{shortDate(row.recv_date)}</td><td className="num">{num(row.waited_days)}</td><td title={row.recv_no || undefined}>{row.recv_no || "—"}</td>
                <td title={row.ext_no || undefined}>{row.ext_no || "—"}</td><td title={row.part_code}>{row.part_code}</td><td title={row.part_name}>{row.part_name || "—"}</td>
                <td title={row.suggest_loc || undefined}>{row.suggest_loc || "—"}</td><td title={row.zone_name || "未知"}>{row.zone_name || "未知"}</td><td className="num">{qtyText(row.pending_qty)}</td><td className="num">{wan(row.amount, 3)}</td>
              </tr>
            ))}
          </tbody>
          <tfoot><tr><td>合计 {num(d?.total.lines || 0)} 行 / {num(d?.total.orders || 0)} 单</td><td /><td /><td /><td /><td /><td /><td /><td className="num">{qtyText(d?.total.qty || 0)}</td><td className="num">{wan(d?.total.amount || 0, 3)}</td></tr></tfoot>
        </table>
      </div>
    );
  };

  return (
    <div className="in-alerts-wrap">
      <div className="in-alert-cards">
        {alerts.map((alert: AlertItem) => (
          <button
            type="button"
            key={alert.key}
            className={`in-alert-card${alert.count === 0 ? " zero" : ""}${alert.key === activeKey ? " active" : ""}`}
            onClick={() => setAlertKey(alert.key)}
          >
            <div className="in-alert-head"><span className="in-alert-title">{alert.title}</span><span className="in-alert-value">{num(alert.count)}<span className="in-alert-unit">{alert.unit}</span></span></div>
            <div className="in-alert-sub">{alertSub(alert, details)}</div>
            <div className="in-alert-rule">规则：{alertRule(alert)}　<b>查看明细 →</b></div>
          </button>
        ))}
      </div>
      <div className="in-alert-detail-head">
        <b>预警明细 · {activeAlert?.title || "—"}</b>
        <span className="muted">
          {board.thresholds_confirmed ? "阈值：已确认生效" : `阈值：仅已确认仓生效（${confirmedWarehouses.length}/${visibleCodes.length || confirmedWarehouses.length} 仓）`}
        </span>
      </div>
      {activeKey === "transit_unconfirmed_overdue" ? renderTransitOverdue()
        : activeKey === "box_unshipped_overdue" ? renderLoadOverdue()
          : activeKey === "arrived_not_received_overdue" ? renderArrivedOverdue()
            : activeKey === "unreceived_overdue" ? renderOpenOverdue()
              : renderPutawayOverdue()}
    </div>
  );
}

function InboundPanelBody({
  block,
  date,
  title,
  fontSize,
  palette,
  showValues = true,
  labelColor,
}: {
  block: string;
  date: string;
  title?: string;
  fontSize?: number;
  palette?: string[] | null;
  showValues?: boolean;
  labelColor?: string;
}) {
  const m = useModel(date);
  const etaMutation = useInboundEtaMutation();
  if (block === "inbound_alerts") return <InboundAlertsBlock date={date} />;
  if (m.isLoading || m.error) return <StateGate loading={m.isLoading} error={m.error}>{null}</StateGate>;
  const overview = m.overview;
  const board = m.board;
  const live = m.live;
  const month = m.month;
  const pending = m.pending;
  const transit = m.transit;
  const arrivedToday = m.arrivedToday;
  const unshipped = m.unshipped;
  const unreceived = m.unreceived;
  const anchor = board?.anchor_date || overview?.anchor_date || "";
  const unshippedBySource = board?.unshipped.by_source || [];
  const unshippedSkus = unshippedBySource.reduce((sum, row) => sum + row.skus, 0);
  const unshippedEarliest = unshipped.earliest || unshippedBySource.reduce((min, row) => (!min || (row.earliest_biz_date && row.earliest_biz_date < min) ? row.earliest_biz_date : min), "");
  const unreceivedBySource = board?.unreceived.by_source || [];
  const unreceivedByDate = board?.unreceived.by_date || [];
  const unreceivedSkus = unreceivedBySource.reduce((sum, row) => sum + row.skus, 0);
  const pendingZones = pending?.by_zone || [];
  const pendingDates = pending?.by_date || [];
  const pendingLineSum = pending?.lines || 0;
  const pendingZoneKey = (zone: Pick<PendingZone, "zone_code" | "zone_name">) => (zone.zone_code ? `${zone.zone_code}||${zone.zone_name}` : "__unknown__");
  const zoneFullLabel = (zone: Pick<PendingZone, "zone_code" | "zone_name">) => (zone.zone_code ? `${zone.zone_code} ${zone.zone_name}` : "未知（推荐库位 UNKNOWN）");
  const zoneShortLabel = (zone: Pick<PendingZone, "zone_code" | "zone_name">) => (zone.zone_code ? `${zone.zone_name}（${zone.zone_code}）` : "未知");
  const receivedBySource = board?.received_by_source || [];
  const receivedTotals = receivedBySource.reduce((acc, row) => ({
    recv_qty: acc.recv_qty + row.recv_qty, put_qty: acc.put_qty + row.put_qty,
    pending_qty: acc.pending_qty + row.pending_qty, recv_amount: acc.recv_amount + row.recv_amount,
  }), { recv_qty: 0, put_qty: 0, pending_qty: 0, recv_amount: 0 });
  const receivedMaxQty = Math.max(1, ...receivedBySource.map((row) => row.recv_qty));
  const hourly = overview?.hourly || [];
  const activeHours = hourly.filter((row) => row.receive_lines || row.putaway_lines || row.receive_qty || row.putaway_qty || row.receive_amount || row.putaway_amount);
  const hourCategories = activeHours.map((row) => `${String(row.hour).padStart(2, "0")}时`);
  const hourLinesSeries = [
    { name: "收货行数", values: activeHours.map((row) => row.receive_lines) },
    { name: "上架行数", values: activeHours.map((row) => row.putaway_lines) },
  ];
  const hourAmountSeries = [
    { name: "收货金额", values: activeHours.map((row) => wanValue(row.receive_amount)) },
    { name: "上架金额", values: activeHours.map((row) => wanValue(row.putaway_amount)) },
  ];
  const daily = board?.daily || [];
  const dailyCategories = daily.map((row) => row.biz_date.slice(5));
  const dailyLinesSeries = [
    { name: "收货行数", values: daily.map((row) => row.receive_lines) },
    { name: "上架行数", values: daily.map((row) => row.putaway_lines) },
  ];
  const dailyAmountSeries = [
    { name: "收货金额", values: daily.map((row) => wanValue(row.receive_amount)) },
    { name: "上架金额", values: daily.map((row) => wanValue(row.putaway_amount)) },
  ];
  const hourAmountMax = niceCeil(Math.max(1, ...hourAmountSeries.flatMap((item) => item.values)) * 1.12);
  const dailyAmountMax = niceCeil(Math.max(1, ...dailyAmountSeries.flatMap((item) => item.values)) * 1.12);

  const renderEta = (row: { warehouse_code: string; load_id: string; eta_date?: string; eta_half?: string; box_no?: string; single?: boolean }) => {
    const etaOptions: { value: string; label: string }[] = [];
    for (let offset = 0; offset < 4; offset += 1) {
      const day = addDays(anchor, offset);
      for (const half of ["上午", "下午"]) etaOptions.push({ value: `${day}|${half}`, label: `${shortDate(day)} ${half}` });
    }
    const current = row.eta_date ? `${row.eta_date}|${row.eta_half || ""}` : "";
    const options = row.eta_date && !etaOptions.some((opt) => opt.value === current)
      ? [{ value: current, label: `${shortDate(row.eta_date)} ${row.eta_half}` }, ...etaOptions]
      : etaOptions;
    return (
      <select
        className="select in-eta"
        aria-label={`预计到货时间 ${row.load_id || row.box_no}`}
        disabled={!row.load_id || row.single || etaMutation.isPending}
        value={current}
        onChange={(event) => {
          const [etaDate, etaHalf] = event.target.value ? event.target.value.split("|") : ["", ""];
          if (!row.load_id) return;
          etaMutation.mutate({ warehouse_code: row.warehouse_code, load_id: row.load_id, eta_date: etaDate || "", eta_half: etaHalf || "" });
        }}
      >
        <option value="">未设置</option>
        {options.map((opt) => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
      </select>
    );
  };
  const typeBadge = (type: string) => <span className={`badge${type === "整车" ? "" : " dark"}`}>{type || "—"}</span>;

  if (block === "kpi_transit") {
    return <div className="inbound-kpi-state"><KpiValue label={title || "在途车次"} value={num(transit.loads)} unit="车" sub={`${num(transit.boxes)} 箱 · ${qtyText(transit.qty)} 件 · ${wan(transit.amount)} 万元`} /></div>;
  }
  if (block === "kpi_unshipped") {
    return <div className="inbound-kpi-state"><KpiValue label={title || "已装箱未发运"} value={num(unshipped.boxes)} unit="箱" sub={`${qtyText(unshipped.qty)} 件 · ${wan(unshipped.amount)} 万元${unshippedEarliest ? ` · 最早 ${shortDate(unshippedEarliest)} 装箱` : ""}`} /></div>;
  }
  if (block === "kpi_tomorrow") {
    return <div className="inbound-kpi-state"><KpiValue label={title || "明天到货车次"} value={num(m.tomorrow.loads)} unit="车" sub={m.tomorrow.loads > 0 || m.tomorrow.boxes > 0 ? `${num(m.tomorrow.boxes)} 箱 · ${qtyText(m.tomorrow.qty)} 件 · ${wan(m.tomorrow.amount)} 万元 · 预计 ${shortDate(m.tomorrow.eta_date)} 到货` : `暂无设置预计 ${shortDate(m.tomorrow.eta_date)} 到货的在途车次`} /></div>;
  }
  if (block === "kpi_arrived_today") {
    return <div className="inbound-kpi-state"><KpiValue label={title || "今日已到车次"} value={num(arrivedToday.loads)} unit="车" sub={`${num(arrivedToday.boxes)} 箱 · ${qtyText(arrivedToday.qty)} 件 · ${wan(arrivedToday.amount)} 万元`} /></div>;
  }
  if (block === "kpi_today_received") {
    return <div className="inbound-kpi-state"><KpiDuo label={title || "今日已收"} lines={live?.receive_lines || 0} amount={live?.receive_amount || 0} sub={`${qtyText(live?.receive_qty || 0)} 件`} /></div>;
  }
  if (block === "kpi_today_putaway") {
    const putawayRate = live && live.receive_qty > 0 ? pct(live.putaway_qty / live.receive_qty, 2) : "—";
    return <div className="inbound-kpi-state"><KpiDuo label={title || "今日已上架"} lines={live?.putaway_lines || 0} amount={live?.putaway_amount || 0} sub={<>{qtyText(live?.putaway_qty || 0)} 件 · 上架率 <b>{putawayRate}</b></>} /></div>;
  }
  if (block === "kpi_month_received") {
    return <div className="inbound-kpi-state"><KpiDuo label={title || "本月已收"} lines={month?.receive_lines || 0} amount={month?.receive_amount || 0} sub={`${qtyText(month?.receive_qty || 0)} 件`} /></div>;
  }
  if (block === "kpi_month_unreceived") {
    return <div className="inbound-kpi-state"><KpiDuo label={title || "本月未收"} lines={unreceived.lines} amount={unreceived.amount} sub={`${qtyText(unreceived.qty)} 件`} /></div>;
  }
  if (block === "transit_by_center") return <CenterTable rows={board?.transit.by_center || []} emptyText="暂无在途车次（近 3 日装载未到货）" />;
  if (block === "arrived_by_center") return <CenterTable rows={board?.arrived_today.by_center || []} emptyText="今日暂无到货车次" />;
  if (block === "transit_by_load") {
    const rows: LoadRow[] = board?.transit.by_load || [];
    return (
      <div className="table-wrap">
        <table className="tbl">
          <thead><tr><th>装载号</th><th>中心仓</th><th>车牌</th><th>装载时间</th><th>预计到货时间</th><th className="num">箱数</th><th className="num">品种数</th><th className="num">数量(件)</th><th className="num">金额(万元)</th><th>类型</th><th>同车整车单</th></tr></thead>
          <tbody>
            {rows.length === 0 ? <tr><td colSpan={11} className="empty-cell">近 3 日无在途车次</td></tr> : rows.map((row) => (
              <tr key={`${row.warehouse_code}-${row.load_id || row.box_no}`}>
                <td>{row.load_id || row.box_no}</td><td>{centerLabel(row.center_name)}</td><td>{maskPlate(row.plate_no)}</td>
                <td>{fmtRange(row.load_time, row.load_time_end)}</td><td>{renderEta(row)}</td>
                <td className="num">{num(row.boxes)}</td><td className="num">{num(row.skus)}</td><td className="num">{qtyText(row.qty)}</td>
                <td className="num">{wan(row.amount)}</td><td>{typeBadge(row.type)}</td><td className="in-same">{row.same_whole || ""}</td>
              </tr>
            ))}
          </tbody>
          <tfoot><tr><td>合计</td><td /><td /><td /><td /><td className="num">{num(transit.boxes)}</td><td className="num">{num(rows.reduce((s, r) => s + r.skus, 0))}</td><td className="num">{qtyText(transit.qty)}</td><td className="num">{wan(transit.amount)}</td><td /><td /></tr></tfoot>
        </table>
      </div>
    );
  }
  if (block === "arrived_by_load") {
    const rows = board?.arrived_today.by_load || [];
    return (
      <div className="table-wrap">
        <table className="tbl">
          <thead><tr><th>装载号</th><th>中心仓</th><th>车牌</th><th>装载时间</th><th>到货确认</th><th className="num">箱数</th><th className="num">数量(件)</th><th className="num">金额(万元)</th><th>类型</th><th>同车整车单</th></tr></thead>
          <tbody>
            {rows.length === 0 ? <tr><td colSpan={10} className="empty-cell">今日暂无到货车次</td></tr> : rows.map((row) => (
              <tr key={`${row.warehouse_code}-${row.load_id || row.box_no}`}>
                <td>{row.load_id || row.box_no}</td><td>{centerLabel(row.center_name)}</td><td>{maskPlate(row.plate_no)}</td>
                <td>{fmtRange(row.load_time, row.load_time_end)}</td><td>{fmtArrival(anchor, row.arrival_time, row.arrival_time_end)}</td>
                <td className="num">{num(row.boxes)}</td><td className="num">{qtyText(row.qty)}</td><td className="num">{wan(row.amount)}</td>
                <td>{typeBadge(row.type)}</td><td className="in-same">{row.same_whole || ""}</td>
              </tr>
            ))}
          </tbody>
          <tfoot><tr><td>合计</td><td /><td /><td /><td /><td className="num">{num(arrivedToday.boxes)}</td><td className="num">{qtyText(arrivedToday.qty)}</td><td className="num">{wan(arrivedToday.amount)}</td><td /><td /></tr></tfoot>
        </table>
      </div>
    );
  }
  if (block === "unshipped_by_source") {
    return (
      <div className="table-wrap">
        <table className="tbl">
          <thead><tr><th>来源库房</th><th className="num">未发箱数</th><th className="num">未发行数</th><th className="num">未发品种</th><th className="num">未发数量(件)</th><th className="num">未发金额(万元)</th><th>最早装箱日期</th></tr></thead>
          <tbody>
            {unshippedBySource.length === 0 ? <tr><td colSpan={7} className="empty-cell">当前无已装箱未发运的箱</td></tr> : unshippedBySource.map((row) => (
              <tr key={row.source_name}><td>{row.source_name}</td><td className="num">{num(row.boxes)}</td><td className="num">{num(row.lines)}</td><td className="num">{num(row.skus)}</td><td className="num">{qtyText(row.qty)}</td><td className="num">{wan(row.amount)}</td><td>{row.earliest_biz_date ? shortDate(row.earliest_biz_date) : "—"}</td></tr>
            ))}
          </tbody>
          <tfoot><tr><td>合计</td><td className="num">{num(unshipped.boxes)}</td><td className="num">{num(unshipped.lines)}</td><td className="num">{num(unshippedSkus)}</td><td className="num">{qtyText(unshipped.qty)}</td><td className="num">{wan(unshipped.amount)}</td><td>{unshippedEarliest ? shortDate(unshippedEarliest) : "—"}</td></tr></tfoot>
        </table>
      </div>
    );
  }
  if (block === "unreceived_by_source") {
    return (
      <div className="in-split">
        <div className="table-wrap">
          <table className="tbl">
            <thead><tr><th>来源库房</th><th className="num">未收单数</th><th className="num">未收行数</th><th className="num">品种数</th><th className="num">未收量(件)</th><th className="num">金额(万元)</th><th className="num">未收箱</th><th className="num">未收装载单</th></tr></thead>
            <tbody>
              {unreceivedBySource.length === 0 ? <tr><td colSpan={8} className="empty-cell">当前无未收结余</td></tr> : unreceivedBySource.map((row) => (
                <tr key={row.source_name}><td>{row.source_name}</td><td className="num">{num(row.orders)}</td><td className="num">{num(row.lines)}</td><td className="num">{num(row.skus)}</td><td className="num">{qtyText(row.qty)}</td><td className="num">{wan(row.amount)}</td><td className="num">{row.boxes != null ? num(row.boxes) : "—"}</td><td className="num">{row.loads != null ? num(row.loads) : "—"}</td></tr>
              ))}
            </tbody>
            <tfoot><tr><td>合计</td><td className="num">{num(unreceived.orders)}</td><td className="num">{num(unreceived.lines)}</td><td className="num">{num(unreceivedSkus)}</td><td className="num">{qtyText(unreceived.qty)}</td><td className="num">{wan(unreceived.amount)}</td><td className="num">{unreceived.boxes != null ? num(unreceived.boxes) : "—"}</td><td className="num">{unreceived.loads != null ? num(unreceived.loads) : "—"}</td></tr></tfoot>
          </table>
        </div>
        <DonutBlock
          rows={unreceivedBySource.map((row) => ({ label: row.source_name, value: wanValue(row.amount) }))}
          unit="万元"
          palette={palette}
          showValues={showValues}
          fontSize={fontSize}
          labelColor={labelColor}
        />
      </div>
    );
  }
  if (block === "unreceived_by_date") {
    return (
      <div className="table-wrap">
        <table className="tbl">
          <thead><tr><th>订单日期</th><th>订单号</th><th className="num">未收单数</th><th className="num">未收行数</th><th className="num">未收量(件)</th><th className="num">金额(万元)</th></tr></thead>
          <tbody>
            {unreceivedByDate.length === 0 ? <tr><td colSpan={6} className="empty-cell">当前无未收结余</td></tr> : unreceivedByDate.map((row) => (
              <tr key={row.entry_date || "未知"}>
                <td className="nowrap">{row.entry_date ? shortDate(row.entry_date) : "—"} {row.overdue ? <span className="badge bad">超期</span> : null}</td>
                <td className="in-ord" title={row.asn_nos.join(", ")}>{row.asn_nos.join(", ")}</td>
                <td className="num">{num(row.orders)}</td><td className="num">{num(row.lines)}</td><td className="num">{qtyText(row.qty)}</td><td className="num">{wan(row.amount)}</td>
              </tr>
            ))}
          </tbody>
          <tfoot><tr><td>合计</td><td /><td className="num">{num(unreceived.orders)}</td><td className="num">{num(unreceived.lines)}</td><td className="num">{qtyText(unreceived.qty)}</td><td className="num">{wan(unreceived.amount)}</td></tr></tfoot>
        </table>
      </div>
    );
  }
  if (block === "received_vs_putaway") {
    return (
      <div className="in-split">
        <div className="table-wrap">
          <table className="tbl">
            <thead><tr><th>来源库房</th><th className="num">收货量(件)</th><th className="num">已上架量(件)</th><th className="num">未上架量(件)</th><th className="num">上架率</th><th className="num">金额(万元)</th></tr></thead>
            <tbody>
              {receivedBySource.length === 0 ? <tr><td colSpan={6} className="empty-cell">当前无本月已收货记录</td></tr> : receivedBySource.map((row) => (
                <tr key={row.source_name}>
                  <td>{row.source_name}</td>
                  <td className="num"><span className="in-bw">{qtyText(row.recv_qty)}<span className="in-dbar"><i style={{ width: `${Math.max(2, Math.round((row.recv_qty / receivedMaxQty) * 100))}%` }} /></span></span></td>
                  <td className="num">{qtyText(row.put_qty)}</td><td className="num">{qtyText(row.pending_qty)}</td>
                  <td>{pctValue(row.put_rate / 100)}</td><td className="num">{wan(row.recv_amount)}</td>
                </tr>
              ))}
            </tbody>
            <tfoot><tr><td>合计</td><td className="num">{qtyText(receivedTotals.recv_qty)}</td><td className="num">{qtyText(receivedTotals.put_qty)}</td><td className="num">{qtyText(receivedTotals.pending_qty)}</td><td>{receivedTotals.recv_qty > 0 ? pct(receivedTotals.put_qty / receivedTotals.recv_qty, 2) : "—"}</td><td className="num">{wan(receivedTotals.recv_amount)}</td></tr></tfoot>
          </table>
        </div>
        <DonutBlock
          rows={receivedBySource.map((row) => ({ label: row.source_name, value: wanValue(row.recv_amount) }))}
          unit="万元"
          palette={palette}
          showValues={showValues}
          fontSize={fontSize}
          labelColor={labelColor}
        />
      </div>
    );
  }
  if (block === "pending_by_zone") {
    const maxLines = Math.max(1, ...pendingZones.map((zone) => zone.lines));
    return (
      <div className="in-split">
        <div className="table-wrap">
          <table className="tbl">
            <thead><tr><th>库区</th><th className="num">行数</th><th className="num">未上架量(件)</th><th className="num">金额(万元)</th></tr></thead>
            <tbody>
              {pendingZones.length === 0 ? <tr><td colSpan={4} className="empty-cell">当前无已收货未上架记录</td></tr> : pendingZones.map((zone) => (
                <tr key={pendingZoneKey(zone)}><td>{zoneFullLabel(zone)}</td><td className="num">{num(zone.lines)}</td><td className="num"><span className="in-bw">{qtyText(zone.qty)}<span className="in-dbar"><i style={{ width: `${Math.max(2, Math.round((zone.lines / maxLines) * 100))}%` }} /></span></span></td><td className="num">{wan(zone.amount)}</td></tr>
              ))}
            </tbody>
            <tfoot><tr><td>合计</td><td className="num">{num(pendingLineSum)}</td><td className="num">{qtyText(pending?.qty || 0)}</td><td className="num">{wan(pending?.amount || 0)}</td></tr></tfoot>
          </table>
        </div>
        <DonutBlock
          rows={pendingZones.map((zone) => ({ label: zoneShortLabel(zone), value: zone.lines }))}
          unit="行"
          decimals={0}
          percentLabels
          palette={palette}
          showValues={showValues}
          fontSize={fontSize}
          labelColor={labelColor}
        />
      </div>
    );
  }
  if (block === "pending_by_date_zone") {
    const rows = [...pendingDates].reverse();
    const zones = pendingZones;
    if (!zones.length || !rows.length) return <Empty text="当前无已收货未上架记录" />;
    const maxLines = Math.max(1, ...rows.flatMap((row) => zones.map((zone) => row.zones.find((item) => pendingZoneKey(item) === pendingZoneKey(zone))?.lines || 0)));
    const colors = palette && palette.length ? palette : PIE_PALETTE;
    return (
      <div className="table-wrap in-matrix-wrap">
        <table className="tbl in-matrix-tbl" style={{ minWidth: 100 + zones.length * 80 + 72 }}>
          <colgroup>
            <col style={{ width: 100 }} />
            {zones.map((zone) => <col key={pendingZoneKey(zone)} style={{ width: 80 }} />)}
            <col style={{ width: 72 }} />
          </colgroup>
          <thead>
            <tr>
              <th>收货日期</th>
              {zones.map((zone) => <th key={pendingZoneKey(zone)} className="num" title={zoneFullLabel(zone)}>{zoneShortLabel(zone)}</th>)}
              <th className="num">合计</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.recv_date}>
                <td>{shortDate(row.recv_date)}</td>
                {zones.map((zone, index) => {
                  const item = row.zones.find((cell) => pendingZoneKey(cell) === pendingZoneKey(zone));
                  const value = item?.lines || 0;
                  const color = colors[index % colors.length] || "#2563eb";
                  return (
                    <td
                      key={pendingZoneKey(zone)}
                      className="num"
                      title={`${shortDate(row.recv_date)} · ${zoneFullLabel(zone)} · ${num(value)} 行 · ${qtyText(item?.qty || 0)} 件 · ${wan(item?.amount || 0)} 万元`}
                    >
                      <span
                        className={`in-matrix-cell${value > 0 ? "" : " zero"}`}
                        style={value > 0 ? { backgroundColor: heatBackground(color, value / maxLines) } : undefined}
                      >
                        {value > 0 ? (showValues ? num(value) : "\u00a0") : "—"}
                      </span>
                    </td>
                  );
                })}
                <td className="num in-matrix-total">{num(row.lines)}</td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr>
              <td>合计</td>
              {zones.map((zone) => <td key={pendingZoneKey(zone)} className="num">{num(zone.lines)}</td>)}
              <td className="num">{num(pendingLineSum)}</td>
            </tr>
          </tfoot>
        </table>
      </div>
    );
  }
  if (block === "hourly_lines" || block === "hourly_amount") {
    if (!activeHours.length) return <Empty text="当日尚无收货 / 上架记录" />;
    return (
      <div className="in-chart">
        {block === "hourly_lines"
          ? <LineChart categories={hourCategories} series={hourLinesSeries} height="100%" palette={palette || [RECEIVE_COLOR, PUTAWAY_COLOR]} showValues={showValues} fontSize={fontSize ?? 11} labelColor={labelColor} />
          : <LineChart categories={hourCategories} series={hourAmountSeries} height="100%" palette={palette || [RECEIVE_COLOR, PUTAWAY_COLOR]} showValues={showValues} fontSize={fontSize ?? 11} labelColor={labelColor} yMin={0} yMax={hourAmountMax} />}
      </div>
    );
  }
  if (block === "daily_lines" || block === "daily_amount") {
    if (!daily.length) return <Empty text="本月暂无每日入库数据" />;
    return (
      <div className="in-chart">
        {block === "daily_lines"
          ? <LineChart categories={dailyCategories} series={dailyLinesSeries} height="100%" palette={palette || [RECEIVE_COLOR, PUTAWAY_COLOR]} showValues={showValues} fontSize={fontSize ?? 10} labelColor={labelColor} />
          : <LineChart categories={dailyCategories} series={dailyAmountSeries} height="100%" palette={palette || [RECEIVE_COLOR, PUTAWAY_COLOR]} showValues={showValues} fontSize={fontSize ?? 10} labelColor={labelColor} yMin={0} yMax={dailyAmountMax} />}
      </div>
    );
  }
  if (block === "detail_links") {
    const details = board?.alert_details;
    return (
      <div className="in-detail-list">
        <div><b>未收货明细</b> · {num(unreceived.lines)} 行<br /><span className="muted">订单日期 / 收货单号 / 外部单号 / 类型 / 状态 / 来源库房 / 备件 / 未收量 / 金额</span></div>
        <div><b>已收货明细</b> · {num(month?.receive_lines || 0)} 行<br /><span className="muted">收货单号 × 备件：收货量 / 已上架 / 未上架 / 上架率 / 金额</span></div>
        <div><b>在途车次明细</b> · {num(transit.load_groups)} 装载单（车次 {num(transit.loads)} + 单箱补录 {num((board?.transit.by_center || []).reduce((s, r) => s + r.supplement, 0))}）<br /><span className="muted">装载号 / 中心仓 / 车牌 / 装载时间 / 预计到货时间 / 箱数 / 数量 / 金额 / 类型 / 同车整车单</span></div>
        <div><b>今日已到车次明细</b> · {num(arrivedToday.load_groups)} 装载单（车次 {num(arrivedToday.loads)} + 单箱补录 {num((board?.arrived_today.by_center || []).reduce((s, r) => s + r.supplement, 0))}）<br /><span className="muted">装载号 / 中心仓 / 车牌 / 装载时间 / 到货确认时间 / 箱数 / 数量 / 金额 / 类型 / 同车整车单</span></div>
        <div><b>已装箱未发运明细</b> · {num(unshipped.orders)} 单 {num(unshipped.boxes)} 箱 {qtyText(unshipped.qty)} 件<br /><span className="muted">箱号 / 来源库房 / 外部单号 / 备件 / 数量 / 金额 / 装箱日期</span></div>
        <div><b>已收货未上架明细</b> · {num(pendingLineSum)} 行 {qtyText(pending?.qty || 0)} 件<br /><span className="muted">收货单号 / 备件 / 收货日期 / 推荐库位 / 库区 / 未上架量 / 金额</span></div>
        {details?.box_unshipped_overdue ? <div><b>预警明细 · 超期未装载</b> · {num(details.box_unshipped_overdue.total.boxes)} 箱<br /><span className="muted">箱号 / 来源库房 / 外部单号 / 备件 / 数量 / 金额 / 装箱日期 / 已等天数</span></div> : null}
        {details?.transit_unconfirmed_overdue ? <div><b>预警明细 · 在途超期未确认</b> · {num(details.transit_unconfirmed_overdue.total.loads)} 车 {num(details.transit_unconfirmed_overdue.total.boxes)} 箱<br /><span className="muted">装载号 / 中心仓 / 车牌 / 装载时间 / 已等天数 / 箱数 / 操作</span></div> : null}
        {details?.arrived_not_received_overdue ? <div><b>预警明细 · 已到未收</b> · {num(details.arrived_not_received_overdue.total.loads)} 车 {num(details.arrived_not_received_overdue.total.boxes)} 箱<br /><span className="muted">装载号 / 箱号 / 中心仓 / 到货确认 / 备件编码 / 备件名称 / 数量 / 未收 / 金额 / 已到小时</span></div> : null}
        {details?.unreceived_overdue ? <div><b>预警明细 · 未收超期</b> · {num(details.unreceived_overdue.total.orders)} 单 {num(details.unreceived_overdue.total.lines)} 行<br /><span className="muted">订单日期 / 已等天数 / 收货单号 / 外部单号 / 来源库房 / 备件 / 未收量 / 金额 / 状态</span></div> : null}
        {details?.pending_putaway_overdue ? <div><b>预警明细 · 已收未上架超期</b> · {num(details.pending_putaway_overdue.total.lines)} 行<br /><span className="muted">收货日期 / 已等天数 / 收货单号 / 备件 / 推荐库位 / 库区 / 未上架量 / 金额</span></div> : null}
      </div>
    );
  }
  return <Empty text="未知入库组件" />;
}

export function InboundWidgetCard({
  widget,
  date,
  actions,
  fontSize,
  rowHeight,
  editable = false,
}: {
  widget: InboundWidgetLike;
  date: string;
  actions?: ReactNode;
  fontSize?: number;
  rowHeight?: number;
  editable?: boolean;
}) {
  const block = String(widget.spec?.block || "");
  const spec = widget.spec || {};
  const isKpi = INBOUND_KPI_BLOCKS.has(block);
  const appearance = sanitizeAppearance(widget.appearance as never);
  const palette = paletteFor(spec);
  const showValues = spec.show_values !== false;
  const hideHead = appearance?.hideHead === true;
  const chartFontSize = resolveChartFontSize(appearance, fontSize);
  const baseStyle = appearanceVars(appearance) as CSSProperties;
  const autoValueSize = Math.max(18, Math.min(34, Math.round((rowHeight || 60) * ((widget.h || 3) / 3) * 0.6)));
  const valueSize = isKpi ? (appearance?.valueSize || autoValueSize) : undefined;
  const kpiColor = isKpi ? resolveKpiColor(appearance, palette) : undefined;
  const body = (
    <InboundPanelBody
      block={block}
      date={date}
      title={widget.title}
      fontSize={appearance?.baseSize}
      palette={palette}
      showValues={showValues}
      labelColor={appearance?.textColor}
    />
  );
  if (isKpi) {
    const kpiStyle = {
      ...baseStyle,
      "--w-value-size": `${valueSize}px`,
      ...(kpiColor ? { "--w-value-color": kpiColor } : {}),
    } as CSSProperties;
    return (
      <div className={`widget ${appearanceClassName(appearance)} kpi${editable ? " dg-drag" : ""}`} style={kpiStyle} data-type="inbound">
        {editable && <span className="widget-grip" aria-hidden="true" />}
        {editable && actions ? <div className="widget-actions no-drag">{actions}</div> : null}
        <div className="kpi-body">{body}</div>
      </div>
    );
  }
  return (
    <section className={`widget ${appearanceClassName(appearance)} panel`} style={baseStyle} data-type="inbound">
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
        <div className="widget-body-inner" style={chartFontSize ? { fontSize: chartFontSize } : undefined}>{body}</div>
      </div>
    </section>
  );
}
