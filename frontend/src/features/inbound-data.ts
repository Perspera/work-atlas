import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num, pct } from "../lib/format";
import { useApp } from "../lib/store";

/* ---------------------------------------------------------------- 类型 */

export interface LiveMetrics {
  receive_lines: number;
  receive_qty: number;
  receive_amount: number;
  putaway_lines: number;
  putaway_qty: number;
  putaway_amount: number;
  receive_orders: number;
  putaway_orders: number;
}

export interface MonthMetrics {
  date_from: string;
  date_to: string;
  receive_lines: number;
  receive_qty: number;
  receive_amount: number;
  putaway_lines: number;
  putaway_qty: number;
  putaway_amount: number;
}

export interface HourlyRow {
  hour: number;
  receive_lines: number;
  receive_qty: number;
  receive_amount: number;
  putaway_lines: number;
  putaway_qty: number;
  putaway_amount: number;
}

export interface PendingZone {
  zone_code: string;
  zone_name: string;
  lines: number;
  qty: number;
  amount: number;
}

export interface PendingDateRow {
  recv_date: string;
  lines: number;
  zones: PendingZone[];
}

export interface PendingSummary {
  lines: number;
  qty: number;
  amount: number;
  by_zone: PendingZone[];
  by_date: PendingDateRow[];
  anchor_date: string;
}

export interface InboundOverview {
  as_of: string;
  today: string;
  anchor_date: string;
  scope: { warehouse_codes: string[]; selected_warehouse: string };
  live: LiveMetrics;
  month: MonthMetrics;
  hourly: HourlyRow[];
  pending?: PendingSummary;
}

export interface LoadKpi {
  loads: number;
  load_groups: number;
  boxes: number;
  qty: number;
  amount: number;
}

export interface CenterRow {
  center_name: string;
  loads: number;
  supplement: number;
  load_groups: number;
  boxes: number;
  skus: number;
  qty: number;
  amount: number;
}

export interface LoadRow {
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

export interface UnshippedSource {
  source_name: string;
  boxes: number;
  lines: number;
  skus: number;
  qty: number;
  amount: number;
  earliest_biz_date: string;
}

export interface UnshippedKpi {
  boxes: number;
  lines: number;
  qty: number;
  amount: number;
  orders: number;
  earliest: string;
}

export interface UnreceivedSource {
  source_name: string;
  orders: number;
  lines: number;
  skus: number;
  qty: number;
  amount: number;
  boxes: number | null;
  loads: number | null;
}

export interface UnreceivedDate {
  entry_date: string;
  orders: number;
  lines: number;
  qty: number;
  amount: number;
  asn_nos: string[];
  overdue: boolean;
}

export interface UnreceivedKpi {
  lines: number;
  orders: number;
  qty: number;
  amount: number;
  boxes: number | null;
  loads: number | null;
}

export interface TomorrowKpi {
  loads: number;
  boxes: number;
  qty: number;
  amount: number;
  eta_date: string;
}

export interface DistributionItem {
  name: string;
  count: number;
}

export interface AlertItem {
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

export interface TransitOverdueRow {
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
  eta_date?: string;
  eta_half?: string;
}

export interface LoadOverdueRow {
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

export interface ArrivedOverdueRow {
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

export interface UnreceivedOverdueRow {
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

export interface PendingOverdueRow {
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

export interface ReceivedBySource {
  source_name: string;
  recv_qty: number;
  put_qty: number;
  pending_qty: number;
  put_rate: number;
  recv_amount: number;
  put_amount: number;
}

export interface AlertDetails {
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

export interface DailyPoint {
  biz_date: string;
  receive_lines: number;
  receive_qty: number;
  receive_amount: number;
  putaway_lines: number;
  putaway_qty: number;
  putaway_amount: number;
}

export interface CoverageItem {
  warehouses: number;
  total: number;
  snapshot_at: string | null;
}

export interface InboundBoard {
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

export const PIE_PALETTE = ["#1d5fbf", "#0f766e", "#b45309", "#7c3aed", "#be123c", "#0e7490", "#64748b"];
export const RECEIVE_COLOR = "#1d5fbf";
export const PUTAWAY_COLOR = "#0f766e";
export const UNKNOWN_CENTER = "其他 / 未知";
export const DEFAULT_ALERT_KEY = "transit_unconfirmed_overdue";
export const EMPTY_LOAD_KPI: LoadKpi = { loads: 0, load_groups: 0, boxes: 0, qty: 0, amount: 0 };
export const EMPTY_UNSHIPPED: UnshippedKpi = { boxes: 0, lines: 0, qty: 0, amount: 0, orders: 0, earliest: "" };
export const EMPTY_UNRECEIVED: UnreceivedKpi = { lines: 0, orders: 0, qty: 0, amount: 0, boxes: null, loads: null };
export const EMPTY_TOMORROW: TomorrowKpi = { loads: 0, boxes: 0, qty: 0, amount: 0, eta_date: "" };

export function wan(yuan: number | null | undefined, digits = 2) {
  return num((Number(yuan) || 0) / 10000, digits);
}

export function wanValue(yuan: number | null | undefined) {
  return Math.round(((Number(yuan) || 0) / 10000) * 100) / 100;
}

export function niceCeil(value: number) {
  if (!Number.isFinite(value) || value <= 0) return 1;
  const pow = Math.pow(10, Math.floor(Math.log10(value)));
  const mantissa = value / pow;
  const step = mantissa <= 1 ? 1 : mantissa <= 2 ? 2 : mantissa <= 5 ? 5 : 10;
  return step * pow;
}

export function qtyText(value: number | null | undefined) {
  const v = Number(value) || 0;
  return Number.isInteger(v) ? num(v) : num(v, 2);
}

export function shortDate(iso: string | null | undefined) {
  const text = String(iso || "");
  return text.length >= 10 ? text.slice(5, 10) : text || "—";
}

export function fmtRange(start: string | null | undefined, end?: string | null) {
  const s = String(start || "");
  if (!s) return "—";
  const base = `${s.slice(5, 10)} ${s.slice(11, 16)}`;
  const e = String(end || "");
  if (!e || e === s) return base;
  return e.slice(0, 10) === s.slice(0, 10) ? `${base}~${e.slice(11, 16)}` : `${base}~${e.slice(5, 10)} ${e.slice(11, 16)}`;
}

export function fmtArrival(anchor: string, start: string | null | undefined, end?: string | null) {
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

export function maskPlate(plate: string | null | undefined) {
  const p = String(plate || "").trim();
  if (!p) return "—";
  if (p.length >= 8) return `${p.slice(0, 3)}****${p.slice(-4)}`;
  return p;
}

export function centerLabel(name: string | null | undefined) {
  const text = String(name || "").trim();
  if (!text || text === UNKNOWN_CENTER) return "—（非中心仓前缀）";
  return text;
}

export function addDays(iso: string, days: number) {
  const base = new Date(`${iso}T00:00:00Z`);
  if (Number.isNaN(base.getTime())) return iso;
  return new Date(base.getTime() + days * 86400000).toISOString().slice(0, 10);
}

export function alertRule(alert: AlertItem) {
  const thr = alert.threshold != null
    ? String(alert.threshold)
    : alert.threshold_values?.length ? alert.threshold_values.join("/") : "—";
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

export function distText(items: DistributionItem[] | undefined) {
  if (!items || items.length === 0) return "";
  return items.map((item) => `${item.name} ${item.count}`).join(" / ");
}

export function alertSub(alert: AlertItem, details: AlertDetails | undefined) {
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

export const ASN_STATUS_LABELS: Record<string, string> = {
  "0": "新记录",
  "5": "收货中",
  "9": "已完成",
  "11": "已关闭",
};

export function asnStatusLabel(value: string | null | undefined) {
  const status = String(value ?? "").trim();
  if (!status) return "—";
  return ASN_STATUS_LABELS[status] || status;
}

export function pctValue(value: number) {
  return pct(value, 2);
}

/* ---------------------------------------------------------------- 共享查询 */

export function useInboundOverview(date: string) {
  const warehouse = useApp((state) => state.warehouse);
  return useQuery({
    queryKey: ["inbound-overview", 7, date, warehouse],
    queryFn: () =>
      api<InboundOverview>("/api/inbound/overview", {
        query: { days: 7, date: date || undefined },
      }),
    staleTime: 30_000,
  });
}

export function useInboundBoard(date: string) {
  const warehouse = useApp((state) => state.warehouse);
  return useQuery({
    queryKey: ["inbound-board", date, warehouse],
    queryFn: () =>
      api<InboundBoard>("/api/inbound/board", {
        query: { date: date || undefined },
      }),
    staleTime: 30_000,
  });
}

export function useInboundEtaMutation() {
  const queryClient = useQueryClient();
  const toast = useApp((state) => state.toast);
  return useMutation({
    mutationFn: (payload: { warehouse_code: string; load_id: string; eta_date: string; eta_half: string }) =>
      api<{ ok: boolean }>("/api/inbound/load-eta", { method: "POST", body: payload }),
    onSuccess: () => {
      toast("预计到货时间已保存", "ok");
      void queryClient.invalidateQueries({ queryKey: ["inbound-board"] });
      void queryClient.invalidateQueries({ queryKey: ["inbound-overview"] });
    },
    onError: (err: Error) => toast(err.message || "预计到货时间保存失败", "err"),
  });
}
