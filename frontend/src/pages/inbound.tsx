import { useState, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num, pct } from "../lib/format";
import { useBizDate } from "../lib/hooks";
import { hasPerm, useApp } from "../lib/store";
import { BarChart, LineChart } from "../components/charts";
import { Empty, Loading } from "../components/ui";
import { InboundAlertConfigModal } from "../features/inbound-alert-config";

/* ---------------------------------------------------------------- 类型 */

interface LiveMetrics {
  receive_lines: number;
  receive_qty: number;
  receive_amount: number;
  putaway_lines: number;
  putaway_qty: number;
  putaway_amount: number;
  receive_orders: number;
  putaway_orders: number;
}

interface MonthMetrics {
  date_from: string;
  date_to: string;
  receive_lines: number;
  receive_qty: number;
  receive_amount: number;
  putaway_lines: number;
  putaway_qty: number;
  putaway_amount: number;
}

interface HourlyRow {
  hour: number;
  receive_lines: number;
  receive_qty: number;
  receive_amount: number;
  putaway_lines: number;
  putaway_qty: number;
  putaway_amount: number;
}

interface PendingZone {
  zone_code: string;
  zone_name: string;
  lines: number;
  qty: number;
  amount: number;
}

interface PendingDateRow {
  recv_date: string;
  lines: number;
  zones: PendingZone[];
}

interface PendingSummary {
  lines: number;
  qty: number;
  amount: number;
  by_zone: PendingZone[];
  by_date: PendingDateRow[];
  anchor_date: string;
}

interface InboundOverview {
  as_of: string;
  today: string;
  anchor_date: string;
  scope: { warehouse_codes: string[]; selected_warehouse: string };
  live: LiveMetrics;
  month: MonthMetrics;
  hourly: HourlyRow[];
  pending?: PendingSummary;
}

interface LoadKpi {
  loads: number;
  load_groups: number;
  boxes: number;
  qty: number;
  amount: number;
}

interface CenterRow {
  center_name: string;
  loads: number;
  supplement: number;
  load_groups: number;
  boxes: number;
  skus: number;
  qty: number;
  amount: number;
}

interface LoadRow {
  warehouse_code: string;
  load_id: string;
  box_no: string;
  single: boolean;
  center_name: string;
  plate_no: string;
  load_time: string;
  load_time_end: string;
  arrival_time: string;
  arrival_time_end: string;
  boxes: number;
  skus: number;
  lines: number;
  qty: number;
  amount: number;
  type: string;
  same_whole: string;
  eta_date: string;
  eta_half: string;
}

interface UnshippedSource {
  source_name: string;
  boxes: number;
  lines: number;
  skus: number;
  qty: number;
  amount: number;
  earliest_biz_date: string;
}

interface UnshippedKpi {
  boxes: number;
  lines: number;
  qty: number;
  amount: number;
  orders: number;
  earliest: string;
}

interface UnreceivedSource {
  source_name: string;
  orders: number;
  lines: number;
  skus: number;
  qty: number;
  amount: number;
  boxes: number | null;
  loads: number | null;
}

interface UnreceivedDate {
  entry_date: string;
  orders: number;
  lines: number;
  qty: number;
  amount: number;
  asn_nos: string[];
  overdue: boolean;
}

interface UnreceivedKpi {
  lines: number;
  orders: number;
  qty: number;
  amount: number;
  boxes: number | null;
  loads: number | null;
}

interface TomorrowKpi {
  loads: number;
  boxes: number;
  qty: number;
  amount: number;
  eta_date: string;
}

interface DistributionItem {
  name: string;
  count: number;
}

interface AlertItem {
  key: string;
  title: string;
  count: number;
  unit: string;
  threshold: number | null;
  threshold_unit: string;
  threshold_values: number[];
  qty: number;
  amount: number;
  distribution: DistributionItem[];
  earliest_date: string;
  max_waited_days?: number | null;
  max_hours?: number | null;
  orders?: number | null;
  lines?: number | null;
}

interface TransitOverdueRow {
  warehouse_code: string;
  load_id: string;
  center_name: string;
  plate_no: string;
  load_time: string;
  load_time_end: string;
  waited_days: number;
  boxes: number;
  qty: number;
  amount: number;
  type: string;
}

interface LoadOverdueRow {
  warehouse_code: string;
  box_no: string;
  source_name: string;
  external_no: string;
  sku: string;
  sku_name: string;
  qty: number;
  amount: number;
  biz_date: string;
  waited_days: number;
}

interface ArrivedOverdueRow {
  warehouse_code: string;
  load_id: string;
  box_no: string;
  center_name: string;
  plate_no: string;
  arrival_time: string;
  sku: string;
  sku_name: string;
  qty: number;
  qty_received: number;
  qty_open: number;
  amount: number;
  waited_hours: number;
}

interface UnreceivedOverdueRow {
  warehouse_code: string;
  entry_date: string;
  waited_days: number;
  asn_no: string;
  ext_prefix: string;
  ext_no: string | null;
  asn_status: string | null;
  asn_type: string;
  source_name: string;
  sku: string;
  sku_name: string;
  qty_open: number;
  amount: number;
  box_count: number | null;
  load_count: number | null;
}

interface PendingOverdueRow {
  warehouse_code: string;
  recv_date: string;
  waited_days: number;
  recv_no: string;
  ext_no: string | null;
  part_code: string;
  part_name: string;
  suggest_loc: string;
  zone_code: string;
  zone_name: string;
  pending_qty: number;
  amount: number;
}

interface ReceivedBySource {
  source_name: string;
  recv_qty: number;
  put_qty: number;
  pending_qty: number;
  put_rate: number;
  recv_amount: number;
  put_amount: number;
}

interface AlertDetails {
  transit_unconfirmed_overdue?: {
    rows: TransitOverdueRow[];
    total: { loads: number; boxes: number };
    distribution: DistributionItem[];
    earliest_date: string;
  };
  box_unshipped_overdue?: {
    rows: LoadOverdueRow[];
    total: { boxes: number; lines: number; qty: number; amount: number; orders: number };
    distribution: DistributionItem[];
    earliest_date: string;
    max_waited_days: number;
  };
  arrived_not_received_overdue?: {
    rows: ArrivedOverdueRow[];
    total: { loads: number; boxes: number; qty: number; amount: number };
    distribution: DistributionItem[];
    earliest_date: string;
    max_hours: number;
  };
  unreceived_overdue?: {
    rows: UnreceivedOverdueRow[];
    total: { orders: number; lines: number; qty: number; amount: number };
    earliest_entry_date: string;
    shown: number;
  };
  pending_putaway_overdue?: {
    rows: PendingOverdueRow[];
    total: { lines: number; orders: number; qty: number; amount: number };
    earliest_recv_date: string;
  };
}

interface DailyPoint {
  biz_date: string;
  receive_lines: number;
  receive_qty: number;
  receive_amount: number;
  putaway_lines: number;
  putaway_qty: number;
  putaway_amount: number;
}

interface CoverageItem {
  warehouses: number;
  total: number;
  snapshot_at: string | null;
}

interface InboundBoard {
  available: boolean;
  snapshot_at: string | null;
  coverage: Partial<Record<"unreceived_balance" | "box_status" | "box_unshipped", CoverageItem>>;
  anchor_date: string;
  thresholds_confirmed: boolean;
  confirmed_warehouses: string[];
  kpi: {
    transit: LoadKpi;
    arrived_today: LoadKpi;
    unshipped: UnshippedKpi;
    unreceived: UnreceivedKpi;
    tomorrow: TomorrowKpi;
  };
  transit: { by_center: CenterRow[]; by_load: LoadRow[] };
  arrived_today: { by_center: CenterRow[]; by_load: LoadRow[] };
  unshipped: { by_source: UnshippedSource[] };
  unreceived: {
    by_source: UnreceivedSource[];
    by_date: UnreceivedDate[];
    oldest_entry_date: string;
  };
  alerts: AlertItem[];
  alert_details: AlertDetails;
  daily: DailyPoint[];
  received_by_source: ReceivedBySource[];
  as_of?: string;
  scope?: { warehouse_codes: string[]; selected_warehouse: string };
}

/* ---------------------------------------------------------------- 常量与格式化 */

const PIE_PALETTE = ["#1d5fbf", "#0f766e", "#b45309", "#7c3aed", "#be123c", "#0e7490", "#64748b"];
const RECEIVE_COLOR = "#1d5fbf";
const PUTAWAY_COLOR = "#0f766e";
const UNKNOWN_CENTER = "其他 / 未知";
const DEFAULT_ALERT_KEY = "transit_unconfirmed_overdue";
const EMPTY_LOAD_KPI: LoadKpi = { loads: 0, load_groups: 0, boxes: 0, qty: 0, amount: 0 };
const EMPTY_UNSHIPPED: UnshippedKpi = { boxes: 0, lines: 0, qty: 0, amount: 0, orders: 0, earliest: "" };
const EMPTY_UNRECEIVED: UnreceivedKpi = { lines: 0, orders: 0, qty: 0, amount: 0, boxes: null, loads: null };
const EMPTY_TOMORROW: TomorrowKpi = { loads: 0, boxes: 0, qty: 0, amount: 0, eta_date: "" };

/** 后端金额单位为元，展示统一用万元。 */
function wan(yuan: number | null | undefined, digits = 2) {
  return num((Number(yuan) || 0) / 10000, digits);
}

function wanValue(yuan: number | null | undefined) {
  return Math.round(((Number(yuan) || 0) / 10000) * 100) / 100;
}

/** 纵轴上限取整到 1/2/5 × 10^n，避免金额图出现 939.81999 这类刻度。 */
function niceCeil(value: number) {
  if (!Number.isFinite(value) || value <= 0) return 1;
  const pow = Math.pow(10, Math.floor(Math.log10(value)));
  const mantissa = value / pow;
  const step = mantissa <= 1 ? 1 : mantissa <= 2 ? 2 : mantissa <= 5 ? 5 : 10;
  return step * pow;
}

function qtyText(value: number | null | undefined) {
  const v = Number(value) || 0;
  return Number.isInteger(v) ? num(v) : num(v, 2);
}

/** ISO 字符串 → MM-DD */
function shortDate(iso: string | null | undefined) {
  const text = String(iso || "");
  return text.length >= 10 ? text.slice(5, 10) : text || "—";
}

/** 时间范围：同日只补 ~HH:mm */
function fmtRange(start: string | null | undefined, end?: string | null) {
  const s = String(start || "");
  if (!s) return "—";
  const base = `${s.slice(5, 10)} ${s.slice(11, 16)}`;
  const e = String(end || "");
  if (!e || e === s) return base;
  return e.slice(0, 10) === s.slice(0, 10) ? `${base}~${e.slice(11, 16)}` : `${base}~${e.slice(5, 10)} ${e.slice(11, 16)}`;
}

/** 到货确认：业务日当天只显示时分，其他日期带 MM-DD */
function fmtArrival(anchor: string, start: string | null | undefined, end?: string | null) {
  const s = String(start || "");
  if (!s) return "—";
  if (anchor && s.slice(0, 10) === anchor) {
    const base = s.slice(11, 16);
    const e = String(end || "");
    if (!e || e === s) return base;
    return e.slice(0, 10) === s.slice(0, 10) ? `${base}~${e.slice(11, 16)}` : `${base}~${e.slice(5, 10)} ${e.slice(11, 16)}`;
  }
  return fmtRange(s, end);
}

/** 车牌脱敏：152****8348 */
function maskPlate(plate: string | null | undefined) {
  const p = String(plate || "").trim();
  if (!p) return "—";
  if (p.length >= 8) return `${p.slice(0, 3)}****${p.slice(-4)}`;
  return p;
}

function centerLabel(name: string | null | undefined) {
  const text = String(name || "").trim();
  if (!text || text === UNKNOWN_CENTER) return "—（非中心仓前缀）";
  return text;
}

function addDays(iso: string, days: number) {
  const base = new Date(`${iso}T00:00:00Z`);
  if (Number.isNaN(base.getTime())) return iso;
  return new Date(base.getTime() + days * 86400000).toISOString().slice(0, 10);
}

function alertRule(alert: AlertItem) {
  const thr =
    alert.threshold != null
      ? String(alert.threshold)
      : alert.threshold_values?.length
        ? alert.threshold_values.join("/")
        : "—";
  switch (alert.key) {
    case "transit_unconfirmed_overdue":
      return `装载 > ${thr} 天仍未到货确认（窗口按仓可配）`;
    case "box_unshipped_overdue":
      return `装箱日期距今 > ${thr} 天仍未装载（无装载号）· 按仓可配`;
    case "arrived_not_received_overdue":
      return `到货确认 > ${thr} 小时仍未收完（箱收货数量 < 箱数量）· 按仓可配`;
    case "unreceived_overdue":
      return `订单日期距今 > ${thr} 天仍未收完（按仓可配）`;
    default:
      return `收货日期距今 > ${thr} 天仍未上架（按仓可配）`;
  }
}

function distText(items: DistributionItem[] | undefined) {
  if (!items || items.length === 0) return "";
  return items.map((item) => `${item.name} ${item.count}`).join(" / ");
}

function alertSub(alert: AlertItem, details: AlertDetails | undefined) {
  const dist = distText(alert.distribution);
  const tail = dist ? ` · ${dist}` : "";
  switch (alert.key) {
    case "transit_unconfirmed_overdue": {
      const boxes = details?.transit_unconfirmed_overdue?.total.boxes ?? 0;
      const earliest = alert.earliest_date ? ` · 最早 ${shortDate(alert.earliest_date)} 装载` : "";
      return `${num(boxes)} 箱${earliest}${tail}`;
    }
    case "box_unshipped_overdue": {
      const orders = alert.orders ? ` · ${num(alert.orders)} 单` : "";
      const earliest = alert.earliest_date ? ` · 最早 ${shortDate(alert.earliest_date)} 装箱` : "";
      const waited = alert.max_waited_days ? `（已等 ${num(alert.max_waited_days)} 天）` : "";
      return `${qtyText(alert.qty)} 件 · ${wan(alert.amount)} 万元${orders}${earliest}${waited}${tail}`;
    }
    case "arrived_not_received_overdue": {
      const earliest = alert.earliest_date ? ` · 最早 ${shortDate(alert.earliest_date)} 到货` : "";
      const waited = alert.max_hours ? `（已到 ${Math.floor((alert.max_hours || 0) / 24)} 天）` : "";
      return `${qtyText(alert.qty)} 件 · ${wan(alert.amount)} 万元${earliest}${waited}${tail}`;
    }
    case "unreceived_overdue": {
      const lines = alert.lines != null ? ` · ${num(alert.lines)} 行` : "";
      const earliest = alert.earliest_date ? ` · 最早订单 ${shortDate(alert.earliest_date)}` : "";
      return `${qtyText(alert.qty)} 件 · ${wan(alert.amount)} 万元${lines}${earliest}`;
    }
    default: {
      const rows = details?.pending_putaway_overdue?.rows || [];
      const dates = Array.from(new Set(rows.map((row) => row.recv_date))).sort();
      let dateText = "";
      if (dates.length === 1) dateText = ` · 全部为 ${shortDate(dates[0])} 收货`;
      else if (dates.length > 1) dateText = ` · 最早 ${shortDate(dates[0])} 收货`;
      return `${qtyText(alert.qty)} 件 · ${wan(alert.amount)} 万元${dateText}`;
    }
  }
}

const ASN_STATUS_LABELS: Record<string, string> = {
  "0": "新记录",
  "5": "收货中",
  "9": "已完成",
  "11": "已关闭",
};

function asnStatusLabel(value: string | null | undefined) {
  const status = String(value ?? "").trim();
  if (!status) return "—";
  return ASN_STATUS_LABELS[status] || status;
}

/* ---------------------------------------------------------------- 小组件 */

function KpiSingle({
  label,
  value,
  unit,
  sub,
}: {
  label: string;
  value: ReactNode;
  unit?: string;
  sub?: ReactNode;
}) {
  return (
    <div className="ob-kpi">
      <div className="ob-kpi-t">{label}</div>
      <div className="ob-kpi-v">
        {value}
        {unit ? <span className="u">{unit}</span> : null}
      </div>
      {sub ? <div className="ob-kpi-s">{sub}</div> : null}
    </div>
  );
}

function KpiDuo({ label, lines, amount, sub }: { label: string; lines: number; amount: number; sub?: ReactNode }) {
  return (
    <div className="ob-kpi">
      <div className="ob-kpi-t">{label}</div>
      <div className="ob-kpi-duo">
        <div className="ob-kd">
          <div className="ob-kd-l">行数(行)</div>
          <div className="ob-kd-v">{num(lines)}</div>
        </div>
        <div className="ob-kd">
          <div className="ob-kd-l">金额(万元)</div>
          <div className="ob-kd-v">{wan(amount)}</div>
        </div>
      </div>
      {sub ? <div className="ob-kpi-s">{sub}</div> : null}
    </div>
  );
}

/** 环形图 + 右侧图例（图稿 v11：大扇区内标 %，小扇区外侧引线 13px 粗体，中心合计）。 */
function PieBlock({
  rows,
  center,
  caption,
  unit,
  decimals = 2,
}: {
  rows: { label: string; value: number }[];
  center: string;
  caption: string;
  unit: string;
  decimals?: number;
}) {
  const positive = rows.filter((row) => row.value > 0).sort((a, b) => b.value - a.value);
  let data = positive;
  if (positive.length > 7) {
    const head = positive.slice(0, 6);
    const rest = positive.slice(6).reduce((sum, row) => sum + row.value, 0);
    data = [...head, { label: `其他 ${positive.length - 6} 项`, value: Math.round(rest * 100) / 100 }];
  }
  const total = data.reduce((sum, row) => sum + row.value, 0);
  if (data.length === 0 || total <= 0) return <div className="ob-empty">暂无数据</div>;

  const cx = 112;
  const cy = 112;
  const ro = 84;
  const ri = 51;
  let angle = -Math.PI / 2;
  const slices = data.map((row, index) => {
    const frac = row.value / total;
    const a0 = angle;
    const a1 = angle + frac * Math.PI * 2;
    angle = a1;
    return { ...row, index, frac, a0, a1, mid: (a0 + a1) / 2, color: PIE_PALETTE[index % PIE_PALETTE.length] };
  });
  const pt = (r: number, a: number) => `${(cx + r * Math.cos(a)).toFixed(1)},${(cy + r * Math.sin(a)).toFixed(1)}`;
  const small = slices
    .filter((s) => s.frac < 0.05)
    .map((s) => {
      const dir = Math.cos(s.mid) >= 0 ? 1 : -1;
      const x1 = cx + (ro + 6) * Math.cos(s.mid);
      const y1 = cy + (ro + 6) * Math.sin(s.mid);
      const x2 = cx + (ro + 18) * Math.cos(s.mid);
      const y2 = cy + (ro + 18) * Math.sin(s.mid);
      return { ...s, dir, x1, y1, x2, y2 };
    });
  // 同侧小扇区标签纵向错开，避免重叠
  for (const side of [-1, 1]) {
    const list = small.filter((item) => item.dir === side).sort((a, b) => a.y2 - b.y2);
    let last = -Infinity;
    for (const item of list) {
      if (item.y2 < last + 14) item.y2 = last + 14;
      last = item.y2;
    }
  }
  return (
    <div className="ob-pie">
      <svg viewBox="0 0 500 224" role="img">
        {slices.map((s) => {
          const large = s.a1 - s.a0 > Math.PI ? 1 : 0;
          const d = `M${pt(ro, s.a0)} A${ro},${ro} 0 ${large} 1 ${pt(ro, s.a1)} L${pt(ri, s.a1)} A${ri},${ri} 0 ${large} 0 ${pt(ri, s.a0)} Z`;
          return (
            <g key={s.label}>
              <path d={d} fill={s.color} stroke="#fff" strokeWidth="1.5">
                <title>{`${s.label} ${num(s.value, decimals)}${unit}（${pct(s.frac)}）`}</title>
              </path>
              {s.frac >= 0.05 ? (
                <text
                  x={(cx + 67.5 * Math.cos(s.mid)).toFixed(1)}
                  y={(cy + 67.5 * Math.sin(s.mid) + 4).toFixed(1)}
                  fontSize="11.5"
                  fontWeight="700"
                  fill="#fff"
                  textAnchor="middle"
                >
                  {pct(s.frac)}
                </text>
              ) : null}
            </g>
          );
        })}
        {small.map((l) => (
          <g key={`small-${l.label}`}>
            <line x1={l.x1.toFixed(1)} y1={l.y1.toFixed(1)} x2={l.x2.toFixed(1)} y2={l.y2.toFixed(1)} stroke={l.color} strokeWidth="1.4" />
            <text
              x={(l.x2 + l.dir * 4).toFixed(1)}
              y={(l.y2 + 4).toFixed(1)}
              fontSize="13"
              fontWeight="700"
              fill={l.color}
              textAnchor={l.dir > 0 ? "start" : "end"}
            >
              {pct(l.frac)}
            </text>
          </g>
        ))}
        <text x={cx} y={cy - 1} fontSize="15" fontWeight="700" fill="#1f2937" textAnchor="middle">
          {center}
        </text>
        <text x={cx} y={cy + 15} fontSize="10" fill="#6b7280" textAnchor="middle">
          {caption}
        </text>
        {slices.map((s, index) => (
          <g key={`legend-${s.label}`}>
            <rect x="236" y={15 + index * 27} width="10" height="10" rx="2" fill={s.color} />
            <text x="251" y={24 + index * 27} fontSize="11" fill="#374151">
              {s.label}
            </text>
            <text x="496" y={24 + index * 27} fontSize="11" fill="#5b6472" textAnchor="end">
              {`${num(s.value, decimals)}${unit} · ${pct(s.frac)}`}
            </text>
          </g>
        ))}
      </svg>
    </div>
  );
}

/** 中心仓汇总表（在途 / 今日已到 共用）。 */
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
    <div className="ob-tw">
      <table className="ob-tbl">
        <thead>
          <tr>
            <th>中心仓</th>
            <th className="r">车次</th>
            <th className="r">单箱补录(单)</th>
            <th className="r">装载单</th>
            <th className="r">箱数</th>
            <th className="r">品种数</th>
            <th className="r">数量(件)</th>
            <th className="r">金额(万元)</th>
          </tr>
        </thead>
        <tbody>
          {rows.length === 0 ? (
            <tr>
              <td colSpan={8} className="ob-empty">
                {emptyText}
              </td>
            </tr>
          ) : (
            rows.map((row) => (
              <tr key={row.center_name}>
                <td>{centerLabel(row.center_name)}</td>
                <td className="r">{num(row.loads)}</td>
                <td className="r">{num(row.supplement)}</td>
                <td className="r">{num(row.load_groups)}</td>
                <td className="r">{num(row.boxes)}</td>
                <td className="r">{num(row.skus)}</td>
                <td className="r">{qtyText(row.qty)}</td>
                <td className="r">{wan(row.amount)}</td>
              </tr>
            ))
          )}
        </tbody>
        {rows.length > 0 ? (
          <tfoot>
            <tr className="foot">
              <td>合计</td>
              <td className="r">{num(sum.loads)}</td>
              <td className="r">{num(sum.supplement)}</td>
              <td className="r">{num(sum.load_groups)}</td>
              <td className="r">{num(sum.boxes)}</td>
              <td className="r">{num(sum.skus)}</td>
              <td className="r">{qtyText(sum.qty)}</td>
              <td className="r">{wan(sum.amount)}</td>
            </tr>
          </tfoot>
        ) : null}
      </table>
    </div>
  );
}

/* ---------------------------------------------------------------- 页面 */

export default function InboundPage() {
  const date = useBizDate();
  const warehouse = useApp((state) => state.warehouse);
  const me = useApp((state) => state.me);
  const toast = useApp((state) => state.toast);
  const queryClient = useQueryClient();
  const canConfigAlerts = hasPerm(me, "action.users.manage");
  const [alertConfigOpen, setAlertConfigOpen] = useState(false);
  const [alertKey, setAlertKey] = useState(DEFAULT_ALERT_KEY);

  const overviewQuery = useQuery({
    queryKey: ["inbound-overview", 7, date, warehouse],
    queryFn: () =>
      api<InboundOverview>("/api/inbound/overview", {
        query: { days: 7, date: date || undefined },
      }),
    staleTime: 30_000,
  });

  const boardQuery = useQuery({
    queryKey: ["inbound-board", date, warehouse],
    queryFn: () =>
      api<InboundBoard>("/api/inbound/board", {
        query: { date: date || undefined },
      }),
    staleTime: 30_000,
  });

  const etaMutation = useMutation({
    mutationFn: (payload: { warehouse_code: string; load_id: string; eta_date: string; eta_half: string }) =>
      api<{ ok: boolean }>("/api/inbound/load-eta", { method: "POST", body: payload }),
    onSuccess: () => {
      toast("预计到货时间已保存");
      void queryClient.invalidateQueries({ queryKey: ["inbound-board"] });
    },
    onError: (err: Error) => toast(err.message || "预计到货时间保存失败", "err"),
  });

  const overview = overviewQuery.data;
  const board = boardQuery.data;
  const isLoading = overviewQuery.isLoading || boardQuery.isLoading;
  const error = overviewQuery.error || boardQuery.error;

  const refresh = () => {
    void overviewQuery.refetch();
    void boardQuery.refetch();
  };

  const anchor = board?.anchor_date || overview?.anchor_date || overview?.today || "";
  const asOf = (overview?.as_of || board?.as_of || "").slice(0, 16);

  const coverage = board?.coverage.box_status;
  const visibleCodes = board?.scope?.warehouse_codes || overview?.scope.warehouse_codes || [];
  const selectedWarehouse = overview?.scope.selected_warehouse || board?.scope?.selected_warehouse || "";
  const scopeLabel = selectedWarehouse
    ? selectedWarehouse
    : coverage
      ? `全部可见仓（${coverage.warehouses} / ${coverage.total} 已接入）`
      : `全部可见仓（${visibleCodes.length} 仓）`;

  const live = overview?.live;
  const month = overview?.month;
  const pending = overview?.pending;

  const transit = board?.kpi.transit || EMPTY_LOAD_KPI;
  const arrivedToday = board?.kpi.arrived_today || EMPTY_LOAD_KPI;
  const tomorrow = board?.kpi.tomorrow || EMPTY_TOMORROW;
  const unshipped = board?.kpi.unshipped || EMPTY_UNSHIPPED;
  const unreceived = board?.kpi.unreceived || EMPTY_UNRECEIVED;
  const alerts = board?.alerts || [];
  const details = board?.alert_details;
  const activeAlert = alerts.find((item) => item.key === alertKey) || alerts[0];
  const activeKey = activeAlert?.key || DEFAULT_ALERT_KEY;
  const confirmedWarehouses = board?.confirmed_warehouses || [];
  const alertsVisible = alerts.length > 0 && confirmedWarehouses.length > 0;

  const supplementOf = (rows: CenterRow[]) => rows.reduce((sum, row) => sum + row.supplement, 0);
  const transitByLoad = board?.transit.by_load || [];
  const arrivedByLoad = board?.arrived_today.by_load || [];
  const transitSkus = transitByLoad.reduce((sum, row) => sum + row.skus, 0);

  // 预计到货时间可选项：业务日起 4 天 × 上午/下午
  const etaOptions: { value: string; label: string }[] = [];
  for (let offset = 0; offset < 4; offset += 1) {
    const day = addDays(anchor, offset);
    for (const half of ["上午", "下午"]) {
      etaOptions.push({ value: `${day}|${half}`, label: `${shortDate(day)} ${half}` });
    }
  }

  const onEtaChange = (row: LoadRow, value: string) => {
    if (!row.load_id) return;
    const [etaDate, etaHalf] = value ? value.split("|") : ["", ""];
    etaMutation.mutate({
      warehouse_code: row.warehouse_code,
      load_id: row.load_id,
      eta_date: etaDate || "",
      eta_half: etaHalf || "",
    });
  };

  const focusEta = (wh: string, loadId: string) => {
    const el = document.getElementById(`ob-eta-${wh}-${loadId}`) as HTMLSelectElement | null;
    if (el && !el.disabled) {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
      el.focus();
    } else {
      toast("该装载单不在「在途车次明细」（近 3 日装载）中，无法在此设置预计到货", "warn");
    }
  };

  const unshippedBySource = board?.unshipped.by_source || [];
  const unshippedSkus = unshippedBySource.reduce((sum, row) => sum + row.skus, 0);
  const unshippedEarliest =
    unshipped.earliest || unshippedBySource.reduce((min, row) => (!min || (row.earliest_biz_date && row.earliest_biz_date < min) ? row.earliest_biz_date : min), "");

  const unreceivedBySource = board?.unreceived.by_source || [];
  const unreceivedByDate = board?.unreceived.by_date || [];
  const unreceivedSkus = unreceivedBySource.reduce((sum, row) => sum + row.skus, 0);
  const unreceivedDonut = unreceivedBySource.map((row) => ({
    label: row.source_name,
    value: wanValue(row.amount),
  }));

  const pendingZones = pending?.by_zone || [];
  const pendingDates = pending?.by_date || [];
  const pendingLineSum = pending?.lines || 0;
  const pendingZoneKey = (zone: Pick<PendingZone, "zone_code" | "zone_name">) =>
    zone.zone_code ? `${zone.zone_code}||${zone.zone_name}` : "__unknown__";
  const zoneFullLabel = (zone: Pick<PendingZone, "zone_code" | "zone_name">) =>
    zone.zone_code ? `${zone.zone_code} ${zone.zone_name}` : "未知（推荐库位 UNKNOWN）";
  const zoneShortLabel = (zone: Pick<PendingZone, "zone_code" | "zone_name">) =>
    zone.zone_code ? `${zone.zone_name}（${zone.zone_code}）` : "未知";
  const pendingDonut = pendingZones.map((zone) => ({ label: zoneShortLabel(zone), value: zone.lines }));
  const pendingZoneMaxLines = Math.max(1, ...pendingZones.map((zone) => zone.lines));

  // 已收货未上架 · 按收货日期 × 库区（最近 3 个收货日，簇状柱）
  const recentPendingDates = pendingDates.slice(-3);
  const pendingBarCategories = pendingZones.map((zone) => (zone.zone_code ? zone.zone_name : "未知"));
  const pendingBarSeries = recentPendingDates.map((row) => ({
    name: row.recv_date.slice(5),
    values: pendingZones.map(
      (zone) => row.zones.find((item) => pendingZoneKey(item) === pendingZoneKey(zone))?.lines || 0,
    ),
  }));

  const receivedBySource = board?.received_by_source || [];
  const receivedTotals = receivedBySource.reduce(
    (acc, row) => ({
      recv_qty: acc.recv_qty + row.recv_qty,
      put_qty: acc.put_qty + row.put_qty,
      pending_qty: acc.pending_qty + row.pending_qty,
      recv_amount: acc.recv_amount + row.recv_amount,
    }),
    { recv_qty: 0, put_qty: 0, pending_qty: 0, recv_amount: 0 },
  );
  const receivedMaxQty = Math.max(1, ...receivedBySource.map((row) => row.recv_qty));

  const hourly = overview?.hourly || [];
  const activeHours = hourly.filter(
    (row) =>
      row.receive_lines ||
      row.putaway_lines ||
      row.receive_qty ||
      row.putaway_qty ||
      row.receive_amount ||
      row.putaway_amount,
  );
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
  const dailyRange = daily.length > 0 ? `${shortDate(daily[0].biz_date)} ~ ${shortDate(daily[daily.length - 1].biz_date)}` : "";
  const dailyLinesSeries = [
    { name: "收货行数", values: daily.map((row) => row.receive_lines) },
    { name: "上架行数", values: daily.map((row) => row.putaway_lines) },
  ];
  const dailyAmountSeries = [
    { name: "收货金额", values: daily.map((row) => wanValue(row.receive_amount)) },
    { name: "上架金额", values: daily.map((row) => wanValue(row.putaway_amount)) },
  ];

  const hourAmountMax = niceCeil(
    Math.max(1, ...hourAmountSeries.flatMap((item) => item.values)) * 1.12,
  );
  const dailyAmountMax = niceCeil(
    Math.max(1, ...dailyAmountSeries.flatMap((item) => item.values)) * 1.12,
  );

  const putawayRate = live && live.receive_qty > 0 ? pct(live.putaway_qty / live.receive_qty, 2) : "—";

  /* -------- 预警明细各表 -------- */

  const renderTransitOverdue = () => {
    const d = details?.transit_unconfirmed_overdue;
    const rows = d?.rows || [];
    return (
      <div className="ob-tw">
        <table className="ob-tbl">
          <thead>
            <tr>
              <th>装载号</th>
              <th>中心仓</th>
              <th>车牌</th>
              <th>装载时间</th>
              <th className="r">已等天数</th>
              <th className="r">箱数</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr>
                <td colSpan={7} className="ob-empty">
                  当前无在途超期未确认的装载单
                </td>
              </tr>
            ) : (
              rows.map((row) => (
                <tr key={`${row.warehouse_code}-${row.load_id}`}>
                  <td>{row.load_id}</td>
                  <td>{centerLabel(row.center_name)}</td>
                  <td>{maskPlate(row.plate_no)}</td>
                  <td>{fmtRange(row.load_time, row.load_time_end)}</td>
                  <td className="r">{num(row.waited_days)}</td>
                  <td className="r">{num(row.boxes)}</td>
                  <td>
                    <button
                      type="button"
                      className="ob-badge btn"
                      onClick={() => toast("到货确认由 WMS 源表同步，总览页暂不支持手工标记", "warn")}
                    >
                      标记到货确认
                    </button>{" "}
                    <button
                      type="button"
                      className="ob-badge btn dark"
                      onClick={() => focusEta(row.warehouse_code, row.load_id)}
                    >
                      设预计到货
                    </button>
                  </td>
                </tr>
              ))
            )}
          </tbody>
          <tfoot>
            <tr className="foot">
              <td>合计 {num(d?.total.loads || 0)} 车</td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td className="r">{num(d?.total.boxes || 0)}</td>
              <td></td>
            </tr>
          </tfoot>
        </table>
      </div>
    );
  };

  const renderLoadOverdue = () => {
    const d = details?.box_unshipped_overdue;
    const rows = d?.rows || [];
    return (
      <div className="ob-tw">
        <table className="ob-tbl">
          <thead>
            <tr>
              <th>箱号</th>
              <th>来源库房</th>
              <th>外部单号</th>
              <th>备件编码</th>
              <th>备件名称</th>
              <th className="r">数量</th>
              <th className="r">金额(万元)</th>
              <th className="r">装箱日期</th>
              <th className="r">已等天数</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr>
                <td colSpan={9} className="ob-empty">
                  当前无超期未装载的箱
                </td>
              </tr>
            ) : (
              rows.map((row, index) => (
                <tr key={`${row.warehouse_code}-${row.box_no}-${row.sku}-${index}`}>
                  <td>{row.box_no}</td>
                  <td>{row.source_name}</td>
                  <td>{row.external_no || "—"}</td>
                  <td>{row.sku}</td>
                  <td title={row.sku_name}>{row.sku_name || "—"}</td>
                  <td className="r">{qtyText(row.qty)}</td>
                  <td className="r">{wan(row.amount)}</td>
                  <td className="r">{shortDate(row.biz_date)}</td>
                  <td className="r">{num(row.waited_days)}</td>
                </tr>
              ))
            )}
          </tbody>
          <tfoot>
            <tr className="foot">
              <td>合计 {num(d?.total.boxes || 0)} 箱</td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td className="r">{qtyText(d?.total.qty || 0)}</td>
              <td className="r">{wan(d?.total.amount || 0)}</td>
              <td></td>
              <td></td>
            </tr>
          </tfoot>
        </table>
      </div>
    );
  };

  const renderArrivedOverdue = () => {
    const d = details?.arrived_not_received_overdue;
    const rows = d?.rows || [];
    return (
      <div className="ob-tw">
        <table className="ob-tbl">
          <thead>
            <tr>
              <th>装载号</th>
              <th>箱号</th>
              <th>中心仓</th>
              <th>到货确认</th>
              <th>备件编码</th>
              <th>备件名称</th>
              <th className="r">数量</th>
              <th className="r">未收</th>
              <th className="r">金额(万元)</th>
              <th className="r">已到小时</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr>
                <td colSpan={10} className="ob-empty">
                  当前无到货超 48 小时仍未收完的箱
                </td>
              </tr>
            ) : (
              rows.map((row, index) => (
                <tr key={`${row.warehouse_code}-${row.load_id}-${row.box_no}-${row.sku}-${index}`}>
                  <td>{row.load_id || "—"}</td>
                  <td>{row.box_no}</td>
                  <td>{centerLabel(row.center_name)}</td>
                  <td>{fmtArrival(anchor, row.arrival_time)}</td>
                  <td>{row.sku}</td>
                  <td title={row.sku_name}>{row.sku_name || "—"}</td>
                  <td className="r">{qtyText(row.qty)}</td>
                  <td className="r">{qtyText(row.qty_open)}</td>
                  <td className="r">{wan(row.amount)}</td>
                  <td className="r">{num(row.waited_hours)}</td>
                </tr>
              ))
            )}
          </tbody>
          <tfoot>
            <tr className="foot">
              <td>
                合计 {num(d?.total.loads || 0)} 车 / {num(d?.total.boxes || 0)} 箱
              </td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td className="r">{qtyText(d?.total.qty || 0)}</td>
              <td className="r">{qtyText(d?.total.qty || 0)}</td>
              <td className="r">{wan(d?.total.amount || 0)}</td>
              <td></td>
            </tr>
          </tfoot>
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
      <div className="ob-tw">
        <table className="ob-tbl ob-open-tbl" style={{ minWidth: "1140px" }}>
          <colgroup>
            <col style={{ width: "60px" }} />
            <col style={{ width: "54px" }} />
            <col style={{ width: "84px" }} />
            <col style={{ width: "128px" }} />
            <col style={{ width: "42px" }} />
            <col style={{ width: "104px" }} />
            <col style={{ width: "150px" }} />
            <col style={{ width: "170px" }} />
            <col style={{ width: "70px" }} />
            <col style={{ width: "62px" }} />
            <col style={{ width: "56px" }} />
            <col style={{ width: "70px" }} />
            <col style={{ width: "60px" }} />
          </colgroup>
          <thead>
            <tr>
              <th>订单日期</th>
              <th className="r">已等天数</th>
              <th>收货单号</th>
              <th>外部单号</th>
              <th>类型</th>
              <th>来源库房</th>
              <th>备件编码</th>
              <th>备件名称</th>
              <th className="r">未收量(件)</th>
              <th className="r">金额(元)</th>
              <th className="r">未收箱</th>
              <th className="r">未收装载单</th>
              <th>状态</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr>
                <td colSpan={13} className="ob-empty">
                  当前无未收超期的订单
                </td>
              </tr>
            ) : (
              rows.map((row, index) => (
                <tr key={`${row.warehouse_code}-${row.asn_no}-${row.sku}-${index}`}>
                  <td>{shortDate(row.entry_date)}</td>
                  <td className="r">{num(row.waited_days)}</td>
                  <td>{row.asn_no}</td>
                  <td title={!row.ext_no && row.ext_prefix ? "快照仅存外部单号前 2 位" : undefined}>
                    {row.ext_no || row.ext_prefix || "—"}
                  </td>
                  <td>{typeLabel(row.asn_type)}</td>
                  <td title={row.source_name}>{row.source_name}</td>
                  <td>{row.sku}</td>
                  <td title={row.sku_name}>{row.sku_name || "—"}</td>
                  <td className="r">{qtyText(row.qty_open)}</td>
                  <td className="r">{num(row.amount, 0)}</td>
                  <td className="r">{row.box_count != null ? num(row.box_count) : "—"}</td>
                  <td className="r">{row.load_count != null ? num(row.load_count) : "—"}</td>
                  <td>{asnStatusLabel(row.asn_status)}</td>
                </tr>
              ))
            )}
          </tbody>
          <tfoot>
            <tr className="foot">
              <td>
                共 {num(d?.total.orders || 0)} 单 / {num(d?.total.lines || 0)} 行（展示前 {num(shown)} 行）
              </td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td className="r">{qtyText(d?.total.qty || 0)}</td>
              <td className="r">{num(d?.total.amount || 0, 0)}</td>
              <td></td>
              <td></td>
              <td></td>
            </tr>
          </tfoot>
        </table>
      </div>
    );
  };

  const renderPutawayOverdue = () => {
    const d = details?.pending_putaway_overdue;
    const rows = d?.rows || [];
    return (
      <div className="ob-tw">
        <table className="ob-tbl">
          <thead>
            <tr>
              <th>收货日期</th>
              <th className="r">已等天数</th>
              <th>收货单号</th>
              <th>外部单号</th>
              <th>备件编码</th>
              <th>备件名称</th>
              <th>推荐库位</th>
              <th>库区</th>
              <th className="r">未上架量(件)</th>
              <th className="r">金额(万元)</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr>
                <td colSpan={10} className="ob-empty">
                  当前无已收货超期未上架的明细
                </td>
              </tr>
            ) : (
              rows.map((row, index) => (
                <tr key={`${row.warehouse_code}-${row.recv_no}-${row.part_code}-${index}`}>
                  <td>{shortDate(row.recv_date)}</td>
                  <td className="r">{num(row.waited_days)}</td>
                  <td>{row.recv_no || "—"}</td>
                  <td>{row.ext_no || "—"}</td>
                  <td>{row.part_code}</td>
                  <td title={row.part_name}>{row.part_name || "—"}</td>
                  <td>{row.suggest_loc || "—"}</td>
                  <td>{row.zone_name || "未知"}</td>
                  <td className="r">{qtyText(row.pending_qty)}</td>
                  <td className="r">{wan(row.amount, 3)}</td>
                </tr>
              ))
            )}
          </tbody>
          <tfoot>
            <tr className="foot">
              <td>
                合计 {num(d?.total.lines || 0)} 行 / {num(d?.total.orders || 0)} 单
              </td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td></td>
              <td className="r">{qtyText(d?.total.qty || 0)}</td>
              <td className="r">{wan(d?.total.amount || 0, 3)}</td>
            </tr>
          </tfoot>
        </table>
      </div>
    );
  };

  const renderAlertDetail = () => {
    switch (activeKey) {
      case "transit_unconfirmed_overdue":
        return renderTransitOverdue();
      case "box_unshipped_overdue":
        return renderLoadOverdue();
      case "arrived_not_received_overdue":
        return renderArrivedOverdue();
      case "unreceived_overdue":
        return renderOpenOverdue();
      default:
        return renderPutawayOverdue();
    }
  };

  /* -------- 预设 ETA 选项：当前值不在默认 4 天列表时补一个 -------- */
  const etaOptionsFor = (row: LoadRow) => {
    if (!row.eta_date) return etaOptions;
    const current = `${row.eta_date}|${row.eta_half || ""}`;
    if (etaOptions.some((opt) => opt.value === current)) return etaOptions;
    return [{ value: current, label: `${shortDate(row.eta_date)} ${row.eta_half}` }, ...etaOptions];
  };

  const renderEtaSelect = (row: LoadRow) => {
    const current = row.eta_date ? `${row.eta_date}|${row.eta_half || ""}` : "";
    return (
      <select
        id={row.load_id ? `ob-eta-${row.warehouse_code}-${row.load_id}` : undefined}
        className="ob-eta"
        aria-label={`预计到货时间 ${row.load_id || row.box_no}`}
        disabled={!row.load_id || row.single || etaMutation.isPending}
        value={current}
        onChange={(event) => onEtaChange(row, event.target.value)}
      >
        <option value="">未设置</option>
        {etaOptionsFor(row).map((opt) => (
          <option key={opt.value} value={opt.value}>
            {opt.label}
          </option>
        ))}
      </select>
    );
  };

  const typeBadge = (type: string) => (
    <span className={`ob-badge${type === "整车" ? "" : " dark"}`}>{type || "—"}</span>
  );

  return (
    <div className="inbound-board">
      <div className="ob-top">
        <div className="ob-brand">
          <span className="brand">work-atlas</span>
          <h1>入库总览</h1>
        </div>
        <div className="ob-wh">
          仓库：<b>{scopeLabel}</b>
        </div>
        <div className="ob-stamp">数据时点 {asOf || "—"}</div>
        {canConfigAlerts ? (
          <button type="button" className="btn" onClick={() => setAlertConfigOpen(true)}>
            预警阈值
          </button>
        ) : null}
        <button type="button" className="btn" onClick={refresh}>
          刷新
        </button>
      </div>

      {isLoading && (
        <div className="ob-state">
          <Loading />
        </div>
      )}
      {error && (
        <div className="ob-state">
          <Empty text={(error as Error).message} />
        </div>
      )}

      {overview ? (
        <>
          <div className="ob-kpis">
            <KpiSingle
              label="在途车次"
              value={num(transit.loads)}
              unit="车"
              sub={`${num(transit.boxes)} 箱 · ${qtyText(transit.qty)} 件 · ${wan(transit.amount)} 万元`}
            />
            <KpiSingle
              label="已装箱未发运"
              value={num(unshipped.boxes)}
              unit="箱"
              sub={`${qtyText(unshipped.qty)} 件 · ${wan(unshipped.amount)} 万元${unshippedEarliest ? ` · 最早 ${shortDate(unshippedEarliest)} 装箱` : ""}`}
            />
            <KpiSingle
              label="明天到货车次"
              value={num(tomorrow.loads)}
              unit="车"
              sub={
                tomorrow.loads > 0 || tomorrow.boxes > 0
                  ? `${num(tomorrow.boxes)} 箱 · ${qtyText(tomorrow.qty)} 件 · ${wan(tomorrow.amount)} 万元 · 预计 ${shortDate(tomorrow.eta_date)} 到货`
                  : `暂无设置预计 ${shortDate(tomorrow.eta_date)} 到货的在途车次`
              }
            />
            <KpiSingle
              label="今日已到车次"
              value={num(arrivedToday.loads)}
              unit="车"
              sub={`${num(arrivedToday.boxes)} 箱 · ${qtyText(arrivedToday.qty)} 件 · ${wan(arrivedToday.amount)} 万元`}
            />
            <KpiDuo
              label="今日已收"
              lines={live?.receive_lines || 0}
              amount={live?.receive_amount || 0}
              sub={`${qtyText(live?.receive_qty || 0)} 件`}
            />
            <KpiDuo
              label="今日已上架"
              lines={live?.putaway_lines || 0}
              amount={live?.putaway_amount || 0}
              sub={
                <>
                  {qtyText(live?.putaway_qty || 0)} 件 · 上架率 <b>{putawayRate}</b>
                </>
              }
            />
            <KpiDuo
              label="本月已收"
              lines={month?.receive_lines || 0}
              amount={month?.receive_amount || 0}
              sub={`${qtyText(month?.receive_qty || 0)} 件`}
            />
            <KpiDuo
              label="本月未收"
              lines={unreceived.lines}
              amount={unreceived.amount}
              sub={`${qtyText(unreceived.qty)} 件`}
            />
          </div>

          {board && !board.available ? (
            <div className="ob-panel" style={{ fontSize: 12, color: "#6b7280" }}>
              状态快照尚未接入（dm_snapshots.db 无数据）：在途 / 已装箱未发运 / 未收 / 预警暂显示为 0，今日与本月实时指标不受影响。
            </div>
          ) : null}

          {alertsVisible ? (
            <div className="ob-alerts">
              {alerts.map((alert) => (
                <button
                  type="button"
                  key={alert.key}
                  className={`ob-alert${alert.count === 0 ? " zero" : ""}${alert.key === activeKey ? " active" : ""}`}
                  onClick={() => setAlertKey(alert.key)}
                >
                  <div className="ob-al-head">
                    <span className="ob-al-t">{alert.title}</span>
                    <span className="ob-al-v">
                      {num(alert.count)}
                      <span className="u">{alert.unit}</span>
                    </span>
                  </div>
                  <div className="ob-al-s">{alertSub(alert, details)}</div>
                  <div className="ob-al-f">
                    规则：{alertRule(alert)}　<b className="ob-al-link">查看明细 →</b>
                  </div>
                </button>
              ))}
            </div>
          ) : null}

          {board && alertsVisible ? (
            <section className="ob-panel ob-alert-panel">
              <div className="ob-ph">
                <span className="t">预警明细 · {activeAlert?.title || "—"}</span>
                <span className="src">
                  {board.thresholds_confirmed
                    ? "阈值：已确认生效"
                    : `阈值：仅已确认仓生效（${confirmedWarehouses.length}/${visibleCodes.length || confirmedWarehouses.length} 仓）`}
                </span>
              </div>
              {renderAlertDetail()}
            </section>
          ) : null}

          <div className="ob-row">
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">在途 · 按中心仓</span>
              </div>
              <CenterTable rows={board?.transit.by_center || []} emptyText="暂无在途车次（近 3 日装载未到货）" />
            </section>
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">今日已到 · 按中心仓</span>
              </div>
              <CenterTable rows={board?.arrived_today.by_center || []} emptyText="今日暂无到货车次" />
            </section>
          </div>

          <div className="ob-row full">
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">未发 · 按来源库房</span>
              </div>
              <div className="ob-tw">
                <table className="ob-tbl">
                  <thead>
                    <tr>
                      <th>来源库房</th>
                      <th className="r">未发箱数</th>
                      <th className="r">未发行数</th>
                      <th className="r">未发品种</th>
                      <th className="r">未发数量(件)</th>
                      <th className="r">未发金额(万元)</th>
                      <th>最早装箱日期</th>
                    </tr>
                  </thead>
                  <tbody>
                    {unshippedBySource.length === 0 ? (
                      <tr>
                        <td colSpan={7} className="ob-empty">
                          当前无已装箱未发运的箱
                        </td>
                      </tr>
                    ) : (
                      unshippedBySource.map((row) => (
                        <tr key={row.source_name}>
                          <td>{row.source_name}</td>
                          <td className="r">{num(row.boxes)}</td>
                          <td className="r">{num(row.lines)}</td>
                          <td className="r">{num(row.skus)}</td>
                          <td className="r">{qtyText(row.qty)}</td>
                          <td className="r">{wan(row.amount)}</td>
                          <td>{row.earliest_biz_date ? shortDate(row.earliest_biz_date) : "—"}</td>
                        </tr>
                      ))
                    )}
                  </tbody>
                  <tfoot>
                    <tr className="foot">
                      <td>合计</td>
                      <td className="r">{num(unshipped.boxes)}</td>
                      <td className="r">{num(unshipped.lines)}</td>
                      <td className="r">{num(unshippedSkus)}</td>
                      <td className="r">{qtyText(unshipped.qty)}</td>
                      <td className="r">{wan(unshipped.amount)}</td>
                      <td>{unshippedEarliest ? shortDate(unshippedEarliest) : "—"}</td>
                    </tr>
                  </tfoot>
                </table>
              </div>
            </section>
          </div>

          <div className="ob-row full">
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">在途车次明细</span>
              </div>
              <div className="ob-tw">
                <table className="ob-tbl">
                  <thead>
                    <tr>
                      <th>装载号</th>
                      <th>中心仓</th>
                      <th>车牌</th>
                      <th>装载时间</th>
                      <th>预计到货时间 ▾</th>
                      <th className="r">箱数</th>
                      <th className="r">品种数</th>
                      <th className="r">数量(件)</th>
                      <th className="r">金额(万元)</th>
                      <th>类型</th>
                      <th className="ob-same">同车整车单</th>
                    </tr>
                  </thead>
                  <tbody>
                    {transitByLoad.length === 0 ? (
                      <tr>
                        <td colSpan={11} className="ob-empty">
                          近 3 日无在途车次
                        </td>
                      </tr>
                    ) : (
                      transitByLoad.map((row) => (
                        <tr key={`${row.warehouse_code}-${row.load_id || row.box_no}`}>
                          <td>{row.load_id || row.box_no}</td>
                          <td>{centerLabel(row.center_name)}</td>
                          <td>{maskPlate(row.plate_no)}</td>
                          <td>{fmtRange(row.load_time, row.load_time_end)}</td>
                          <td>{renderEtaSelect(row)}</td>
                          <td className="r">{num(row.boxes)}</td>
                          <td className="r">{num(row.skus)}</td>
                          <td className="r">{qtyText(row.qty)}</td>
                          <td className="r">{wan(row.amount)}</td>
                          <td>{typeBadge(row.type)}</td>
                          <td className="ob-same">{row.same_whole || ""}</td>
                        </tr>
                      ))
                    )}
                  </tbody>
                  <tfoot>
                    <tr className="foot">
                      <td>合计</td>
                      <td></td>
                      <td></td>
                      <td></td>
                      <td></td>
                      <td className="r">{num(transit.boxes)}</td>
                      <td className="r">{num(transitSkus)}</td>
                      <td className="r">{qtyText(transit.qty)}</td>
                      <td className="r">{wan(transit.amount)}</td>
                      <td></td>
                      <td></td>
                    </tr>
                  </tfoot>
                </table>
              </div>
            </section>
          </div>

          <div className="ob-row full">
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">今日已到车次明细</span>
              </div>
              <div className="ob-tw">
                <table className="ob-tbl">
                  <thead>
                    <tr>
                      <th>装载号</th>
                      <th>中心仓</th>
                      <th>车牌</th>
                      <th>装载时间</th>
                      <th>到货确认</th>
                      <th className="r">箱数</th>
                      <th className="r">数量(件)</th>
                      <th className="r">金额(万元)</th>
                      <th className="r">类型</th>
                      <th className="ob-same">同车整车单</th>
                    </tr>
                  </thead>
                  <tbody>
                    {arrivedByLoad.length === 0 ? (
                      <tr>
                        <td colSpan={10} className="ob-empty">
                          今日暂无到货车次
                        </td>
                      </tr>
                    ) : (
                      arrivedByLoad.map((row) => (
                        <tr key={`${row.warehouse_code}-${row.load_id || row.box_no}`}>
                          <td>{row.load_id || row.box_no}</td>
                          <td>{centerLabel(row.center_name)}</td>
                          <td>{maskPlate(row.plate_no)}</td>
                          <td>{fmtRange(row.load_time, row.load_time_end)}</td>
                          <td>{fmtArrival(anchor, row.arrival_time, row.arrival_time_end)}</td>
                          <td className="r">{num(row.boxes)}</td>
                          <td className="r">{qtyText(row.qty)}</td>
                          <td className="r">{wan(row.amount)}</td>
                          <td className="r">{typeBadge(row.type)}</td>
                          <td className="ob-same">{row.same_whole || ""}</td>
                        </tr>
                      ))
                    )}
                  </tbody>
                  <tfoot>
                    <tr className="foot">
                      <td>合计</td>
                      <td></td>
                      <td></td>
                      <td></td>
                      <td></td>
                      <td className="r">{num(arrivedToday.boxes)}</td>
                      <td className="r">{qtyText(arrivedToday.qty)}</td>
                      <td className="r">{wan(arrivedToday.amount)}</td>
                      <td></td>
                      <td></td>
                    </tr>
                  </tfoot>
                </table>
              </div>
            </section>
          </div>

          <div className="ob-row full">
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">未收 · 按来源库房</span>
              </div>
              <div className="ob-split">
                <div className="ob-tw">
                  <table className="ob-tbl">
                    <thead>
                      <tr>
                        <th>来源库房</th>
                        <th className="r">未收单数</th>
                        <th className="r">未收行数</th>
                        <th className="r">品种数</th>
                        <th className="r">未收量(件)</th>
                        <th className="r">金额(万元)</th>
                        <th className="r">未收箱</th>
                        <th className="r">未收装载单</th>
                      </tr>
                    </thead>
                    <tbody>
                      {unreceivedBySource.length === 0 ? (
                        <tr>
                          <td colSpan={8} className="ob-empty">
                            当前无未收结余
                          </td>
                        </tr>
                      ) : (
                        unreceivedBySource.map((row) => (
                          <tr key={row.source_name}>
                            <td>{row.source_name}</td>
                            <td className="r">{num(row.orders)}</td>
                            <td className="r">{num(row.lines)}</td>
                            <td className="r">{num(row.skus)}</td>
                            <td className="r">{qtyText(row.qty)}</td>
                            <td className="r">{wan(row.amount)}</td>
                            <td className={`r${row.boxes == null ? " ob-dash" : ""}`}>
                              {row.boxes != null ? num(row.boxes) : "—"}
                            </td>
                            <td className={`r${row.loads == null ? " ob-dash" : ""}`}>
                              {row.loads != null ? num(row.loads) : "—"}
                            </td>
                          </tr>
                        ))
                      )}
                    </tbody>
                    <tfoot>
                      <tr className="foot">
                        <td>合计</td>
                        <td className="r">{num(unreceived.orders)}</td>
                        <td className="r">{num(unreceived.lines)}</td>
                        <td className="r">{num(unreceivedSkus)}</td>
                        <td className="r">{qtyText(unreceived.qty)}</td>
                        <td className="r">{wan(unreceived.amount)}</td>
                        <td className={`r${unreceived.boxes == null ? " ob-dash" : ""}`}>
                          {unreceived.boxes != null ? num(unreceived.boxes) : "—"}
                        </td>
                        <td className={`r${unreceived.loads == null ? " ob-dash" : ""}`}>
                          {unreceived.loads != null ? num(unreceived.loads) : "—"}
                        </td>
                      </tr>
                    </tfoot>
                  </table>
                </div>
                <PieBlock
                  rows={unreceivedDonut}
                  center={wan(unreceived.amount)}
                  caption="未收金额（万元）"
                  unit="万元"
                  decimals={2}
                />
              </div>
            </section>
          </div>

          <div className="ob-row full">
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">未收 · 按订单日期</span>
              </div>
              <div className="ob-tw">
                <table className="ob-tbl">
                  <thead>
                    <tr>
                      <th>订单日期</th>
                      <th>订单号</th>
                      <th className="r">未收单数</th>
                      <th className="r">未收行数</th>
                      <th className="r">未收量(件)</th>
                      <th className="r">金额(万元)</th>
                    </tr>
                  </thead>
                  <tbody>
                    {unreceivedByDate.length === 0 ? (
                      <tr>
                        <td colSpan={6} className="ob-empty">
                          当前无未收结余
                        </td>
                      </tr>
                    ) : (
                      unreceivedByDate.map((row) => (
                        <tr key={row.entry_date || "未知"}>
                          <td>
                            {row.entry_date ? shortDate(row.entry_date) : "—"}{" "}
                            {row.overdue ? <span className="ob-badge bad">超期</span> : null}
                          </td>
                          <td className="ob-ord" title={row.asn_nos.join(", ")}>
                            {row.asn_nos.join(", ")}
                          </td>
                          <td className="r">{num(row.orders)}</td>
                          <td className="r">{num(row.lines)}</td>
                          <td className="r">{qtyText(row.qty)}</td>
                          <td className="r">{wan(row.amount)}</td>
                        </tr>
                      ))
                    )}
                  </tbody>
                  <tfoot>
                    <tr className="foot">
                      <td>合计</td>
                      <td></td>
                      <td className="r">{num(unreceived.orders)}</td>
                      <td className="r">{num(unreceived.lines)}</td>
                      <td className="r">{qtyText(unreceived.qty)}</td>
                      <td className="r">{wan(unreceived.amount)}</td>
                    </tr>
                  </tfoot>
                </table>
              </div>
            </section>
          </div>

          <div className="ob-row full">
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">已收 vs 上架 · 按来源库房</span>
              </div>
              <div className="ob-tw">
                <table className="ob-tbl">
                  <thead>
                    <tr>
                      <th>来源库房</th>
                      <th className="r">收货量(件)</th>
                      <th className="r">已上架量(件)</th>
                      <th className="r">未上架量(件)</th>
                      <th className="r">上架率</th>
                      <th className="r">金额(万元)</th>
                    </tr>
                  </thead>
                  <tbody>
                    {receivedBySource.length === 0 ? (
                      <tr>
                        <td colSpan={6} className="ob-empty">
                          当前无本月已收货记录
                        </td>
                      </tr>
                    ) : (
                      receivedBySource.map((row) => (
                        <tr key={row.source_name}>
                          <td>{row.source_name}</td>
                          <td className="r">
                            <span className="ob-bw">
                              {qtyText(row.recv_qty)}
                              <span className="ob-dbar" aria-hidden="true">
                                <i style={{ width: `${Math.max(2, Math.round((row.recv_qty / receivedMaxQty) * 100))}%` }} />
                              </span>
                            </span>
                          </td>
                          <td className="r">{qtyText(row.put_qty)}</td>
                          <td className="r">{qtyText(row.pending_qty)}</td>
                          <td>{pct(row.put_rate / 100, 2)}</td>
                          <td className="r">{wan(row.recv_amount)}</td>
                        </tr>
                      ))
                    )}
                  </tbody>
                  <tfoot>
                    <tr className="foot">
                      <td>合计</td>
                      <td className="r">{qtyText(receivedTotals.recv_qty)}</td>
                      <td className="r">{qtyText(receivedTotals.put_qty)}</td>
                      <td className="r">{qtyText(receivedTotals.pending_qty)}</td>
                      <td>
                        {receivedTotals.recv_qty > 0
                          ? pct(receivedTotals.put_qty / receivedTotals.recv_qty, 2)
                          : "—"}
                      </td>
                      <td className="r">{wan(receivedTotals.recv_amount)}</td>
                    </tr>
                  </tfoot>
                </table>
              </div>
            </section>
          </div>

          <div className="ob-row full">
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">已收货未上架 · 按库区</span>
              </div>
              <div className="ob-split">
                <div className="ob-tw">
                  <table className="ob-tbl">
                    <thead>
                      <tr>
                        <th>库区</th>
                        <th className="r">行数</th>
                        <th className="r">未上架量(件)</th>
                        <th className="r">金额(万元)</th>
                      </tr>
                    </thead>
                    <tbody>
                      {pendingZones.length === 0 ? (
                        <tr>
                          <td colSpan={4} className="ob-empty">
                            当前无已收货未上架记录
                          </td>
                        </tr>
                      ) : (
                        pendingZones.map((zone) => (
                          <tr key={pendingZoneKey(zone)}>
                            <td>{zoneFullLabel(zone)}</td>
                            <td className="r">{num(zone.lines)}</td>
                            <td className="r">
                              <span className="ob-bw">
                                {qtyText(zone.qty)}
                                <span className="ob-dbar" aria-hidden="true">
                                  <i style={{ width: `${Math.max(2, Math.round((zone.lines / pendingZoneMaxLines) * 100))}%` }} />
                                </span>
                              </span>
                            </td>
                            <td className="r">{wan(zone.amount)}</td>
                          </tr>
                        ))
                      )}
                    </tbody>
                    <tfoot>
                      <tr className="foot">
                        <td>合计</td>
                        <td className="r">{num(pendingLineSum)}</td>
                        <td className="r">{qtyText(pending?.qty || 0)}</td>
                        <td className="r">{wan(pending?.amount || 0)}</td>
                      </tr>
                    </tfoot>
                  </table>
                </div>
                <PieBlock
                  rows={pendingDonut}
                  center={num(pendingLineSum)}
                  caption="未上架行数（行）"
                  unit="行"
                  decimals={0}
                />
              </div>
            </section>
          </div>

          <div className="ob-row full">
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">已收货未上架 · 按收货日期 × 库区（行数）</span>
              </div>
              {pendingBarCategories.length > 0 && recentPendingDates.length > 0 ? (
                <BarChart
                  categories={pendingBarCategories}
                  series={pendingBarSeries}
                  height={260}
                  palette={["#1d5fbf", "#0f766e", "#b45309"]}
                  showValues
                  fontSize={11}
                />
              ) : (
                <Empty text="当前无已收货未上架记录" />
              )}
            </section>
          </div>

          <div className="ob-row">
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">当天每小时收货 / 上架 · 行数</span>
              </div>
              {activeHours.length > 0 ? (
                <LineChart
                  categories={hourCategories}
                  series={hourLinesSeries}
                  height={250}
                  palette={[RECEIVE_COLOR, PUTAWAY_COLOR]}
                  showValues
                  fontSize={11}
                />
              ) : (
                <Empty text="当日尚无收货 / 上架记录" />
              )}
            </section>
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">当天每小时收货 / 上架 · 金额</span>
              </div>
              {activeHours.length > 0 ? (
                <LineChart
                  categories={hourCategories}
                  series={hourAmountSeries}
                  height={250}
                  palette={[RECEIVE_COLOR, PUTAWAY_COLOR]}
                  showValues
                  fontSize={11}
                  yMin={0}
                  yMax={hourAmountMax}
                />
              ) : (
                <Empty text="当日尚无收货 / 上架记录" />
              )}
            </section>
          </div>

          <div className="ob-row">
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">每日收货 / 上架 · 行数（{dailyRange || "—"}）</span>
              </div>
              {daily.length > 0 ? (
                <LineChart
                  categories={dailyCategories}
                  series={dailyLinesSeries}
                  height={300}
                  palette={[RECEIVE_COLOR, PUTAWAY_COLOR]}
                  showValues
                  fontSize={10}
                />
              ) : (
                <Empty text="本月暂无每日入库数据" />
              )}
            </section>
            <section className="ob-panel">
              <div className="ob-ph">
                <span className="t">每日收货 / 上架 · 金额（万元）</span>
              </div>
              {daily.length > 0 ? (
                <LineChart
                  categories={dailyCategories}
                  series={dailyAmountSeries}
                  height={300}
                  palette={[RECEIVE_COLOR, PUTAWAY_COLOR]}
                  showValues
                  fontSize={10}
                  yMin={0}
                  yMax={dailyAmountMax}
                />
              ) : (
                <Empty text="本月暂无每日入库数据" />
              )}
            </section>
          </div>

          <section className="ob-panel">
            <div className="ob-ph">
              <span className="t">明细下钻（列表）</span>
            </div>
            <div className="ob-detail-list">
              <div>
                <b>未收货明细</b> · {num(unreceived.lines)} 行
                <br />
                <span className="note">订单日期 / 收货单号 / 外部单号 / 类型 / 状态 / 来源库房 / 备件 / 未收量 / 金额</span>
              </div>
              <div>
                <b>已收货明细</b> · {num(month?.receive_lines || 0)} 行
                <br />
                <span className="note">收货单号 × 备件：收货量 / 已上架 / 未上架 / 上架率 / 金额</span>
              </div>
              <div>
                <b>在途车次明细</b> · {num(transit.load_groups)} 装载单（车次 {num(transit.loads)} + 单箱补录{" "}
                {num(supplementOf(board?.transit.by_center || []))}）
                <br />
                <span className="note">装载号 / 中心仓 / 车牌 / 装载时间 / 预计到货时间 / 箱数 / 数量 / 金额 / 类型 / 同车整车单</span>
              </div>
              <div>
                <b>今日已到车次明细</b> · {num(arrivedToday.load_groups)} 装载单（车次 {num(arrivedToday.loads)} + 单箱补录{" "}
                {num(supplementOf(board?.arrived_today.by_center || []))}）
                <br />
                <span className="note">装载号 / 中心仓 / 车牌 / 装载时间 / 到货确认时间 / 箱数 / 数量 / 金额 / 类型 / 同车整车单</span>
              </div>
              {alertsVisible ? (
                <>
                  <div>
                    <b>预警明细 · 超期未装载</b> · {num(details?.box_unshipped_overdue?.total.boxes || 0)} 箱{" "}
                    {qtyText(details?.box_unshipped_overdue?.total.qty || 0)} 件{" "}
                    {wan(details?.box_unshipped_overdue?.total.amount || 0)} 万元
                    <br />
                    <span className="note">箱号 / 来源库房 / 外部单号 / 备件 / 数量 / 金额 / 装箱日期 / 已等天数 / 操作</span>
                  </div>
                  <div>
                    <b>预警明细 · 在途超期未确认</b> · {num(details?.transit_unconfirmed_overdue?.total.loads || 0)} 车{" "}
                    {num(details?.transit_unconfirmed_overdue?.total.boxes || 0)} 箱
                    <br />
                    <span className="note">装载号 / 中心仓 / 车牌 / 装载时间 / 已等天数 / 箱数 / 操作</span>
                  </div>
                </>
              ) : null}
              <div>
                <b>已装箱未发运明细</b> · {num(unshipped.orders)} 单 {num(unshipped.boxes)} 箱 {qtyText(unshipped.qty)} 件
                <br />
                <span className="note">箱号 / 来源库房 / 外部单号 / 备件 / 数量 / 金额 / 装箱日期</span>
              </div>
              {alertsVisible ? (
                <>
                  <div>
                    <b>预警明细 · 已到未收</b> · {num(details?.arrived_not_received_overdue?.total.loads || 0)} 车{" "}
                    {num(details?.arrived_not_received_overdue?.total.boxes || 0)} 箱{" "}
                    {qtyText(details?.arrived_not_received_overdue?.total.qty || 0)} 件{" "}
                    {wan(details?.arrived_not_received_overdue?.total.amount || 0)} 万元
                    <br />
                    <span className="note">装载号 / 箱号 / 中心仓 / 到货确认 / 备件编码 / 备件名称 / 数量 / 未收 / 金额 / 已到小时</span>
                  </div>
                  <div>
                    <b>预警明细 · 未收超期</b> · {num(details?.unreceived_overdue?.total.orders || 0)} 单{" "}
                    {num(details?.unreceived_overdue?.total.lines || 0)} 行{" "}
                    {qtyText(details?.unreceived_overdue?.total.qty || 0)} 件
                    <br />
                    <span className="note">订单日期 / 已等天数 / 收货单号 / 外部单号 / 来源库房 / 备件 / 未收量 / 金额 / 状态</span>
                  </div>
                  <div>
                    <b>预警明细 · 已收未上架超期</b> · {num(details?.pending_putaway_overdue?.total.lines || 0)} 行{" "}
                    {qtyText(details?.pending_putaway_overdue?.total.qty || 0)} 件
                    <br />
                    <span className="note">收货日期 / 已等天数 / 收货单号 / 备件 / 推荐库位 / 库区 / 未上架量 / 金额</span>
                  </div>
                </>
              ) : null}
              <div>
                <b>已收货未上架明细</b> · {num(pendingLineSum)} 行 {qtyText(pending?.qty || 0)} 件
                <br />
                <span className="note">收货单号 / 备件 / 收货日期 / 推荐库位 / 库区 / 未上架量 / 金额</span>
              </div>
            </div>
          </section>
        </>
      ) : null}

      {alertConfigOpen ? (
        <InboundAlertConfigModal
          initialWarehouse={warehouse || undefined}
          onClose={() => setAlertConfigOpen(false)}
        />
      ) : null}
    </div>
  );
}
