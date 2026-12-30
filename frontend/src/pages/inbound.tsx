import { useEffect, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num, pct } from "../lib/format";
import { useBizDate } from "../lib/hooks";
import { useApp } from "../lib/store";
import { BarChart, DonutChart } from "../components/charts";
import { Empty, Loading, Seg } from "../components/ui";
import {
  InboundFlowAlerts,
  InboundFlowDetails,
  InboundFlowKpiCards,
  InboundFlowUnreceivedCard,
  type InboundFlow,
} from "./inbound_flow_parts";

type Days = "7" | "14" | "30";

interface InboundMetrics {
  receive_lines: number;
  receive_qty: number;
  receive_amount: number;
  putaway_lines: number;
  putaway_qty: number;
  putaway_amount: number;
  receive_orders: number;
  putaway_orders: number;
  suppliers?: number;
  parts?: number;
}

interface DailyRow extends InboundMetrics {
  biz_date: string;
  warehouses: number;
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

interface MonthMetrics {
  date_from: string;
  date_to: string;
  receive_lines: number;
  receive_qty: number;
  receive_amount: number;
  receive_orders: number;
  putaway_lines: number;
  putaway_qty: number;
  putaway_amount: number;
  putaway_orders: number;
}

interface WarehouseRow {
  warehouse_code: string;
  warehouse_name: string;
  live: InboundMetrics;
  fact: InboundMetrics | null;
  fact_revision: number | null;
  fact_status: string;
  fact_computed_at: string | null;
}

interface PersonRow {
  warehouse_code: string;
  warehouse_name: string;
  person: string;
  role: string;
  rows: number;
  hours_auto: number;
  hours_used: number;
  amount: number;
  revision: number;
}

interface PendingZone {
  zone_code: string;
  zone_name: string;
  lines: number;
  qty: number;
  amount: number;
  oldest_recv_date?: string;
  max_wait_days?: number;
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
  authority: string;
  snapshot_at: string;
  anchor_date: string;
}

interface PendingRow {
  warehouse_code: string;
  warehouse_name: string;
  recv_date: string;
  wait_days: number;
  recv_no: string;
  part_code: string;
  part_name: string;
  suggest_loc: string;
  zone_code: string;
  zone_name: string;
  supplier: string;
  qty_recv: number;
  qty_put: number;
  pending_qty: number;
  amount: number;
}

interface PendingRowsResponse {
  anchor_date: string;
  zone: string;
  recv_date: string;
  limit: number;
  offset: number;
  total: number;
  has_more: boolean;
  rows: PendingRow[];
  as_of: string;
  authority: string;
}

interface InboundOverview {
  as_of: string;
  today: string;
  anchor_date: string;
  date_from: string;
  date_to: string;
  days: number;
  scope: { warehouse_codes: string[]; selected_warehouse: string };
  live: InboundMetrics;
  month: MonthMetrics;
  hourly: HourlyRow[];
  pending?: PendingSummary;
  fact_today: (InboundMetrics & { warehouses: number; provisional: number; finalized: number }) | null;
  daily: DailyRow[];
  period: InboundMetrics;
  warehouses: WarehouseRow[];
  people: PersonRow[];
  people_summary: Record<string, { rows: number; hours_used: number; amount: number }>;
  flow?: InboundFlow;
  amount_unit: string;
  source_note?: string;
}

const ROLE_LABEL: Record<string, string> = { receive: "收货", putaway: "上架" };
const RECEIVE_COLOR = "#1d4ed8";
const PUTAWAY_COLOR = "#0f766e";
const SHARE_PALETTE = [
  "#1d4ed8",
  "#0f766e",
  "#c2410c",
  "#7c3aed",
  "#be123c",
  "#0e7490",
  "#4d7c0f",
  "#64748b",
];
const ZONE_COLORS: Record<string, string> = {
  B: "#1d4ed8",
  C: "#7c3aed",
  D: "#c2410c",
  E: "#0e7490",
  F: "#0f766e",
};
const ZONE_FALLBACK = ["#be123c", "#4d7c0f", "#0369a1", "#a16207", "#64748b"];
const UNKNOWN_ZONE_KEY = "__unknown__";
const PENDING_PAGE_SIZE = 20;
type HourlyMetric = "lines" | "qty" | "amount";
type DailyMetric = "amount" | "lines" | "qty";

function zoneKey(zone: Pick<PendingZone, "zone_code" | "zone_name">) {
  return zone.zone_code || UNKNOWN_ZONE_KEY;
}

function zoneColor(zones: PendingZone[], key: string) {
  if (key !== UNKNOWN_ZONE_KEY && ZONE_COLORS[key]) return ZONE_COLORS[key];
  if (key === UNKNOWN_ZONE_KEY) return "#94a3b8";
  const index = zones.findIndex((zone) => zoneKey(zone) === key);
  return ZONE_FALLBACK[Math.max(0, index) % ZONE_FALLBACK.length];
}

/** 后端金额单位为元，展示统一用万元。 */
function wan(yuan: number | null | undefined) {
  return num((Number(yuan) || 0) / 10000, 2);
}

function wanValue(yuan: number | null | undefined) {
  return Math.round(((Number(yuan) || 0) / 10000) * 100) / 100;
}

function ratioText(numer: number, denom: number) {
  if (!denom) return "—";
  return pct(numer / denom);
}

const FACT_STATUS_LABEL: Record<string, string> = {
  finalized: "已定稿",
  settled: "已结算",
  provisional: "暂定",
  reopened: "重算中",
};

function factLabel(row: Pick<WarehouseRow, "fact_status" | "fact_revision">) {
  if (row.fact_revision === null) return "未结算";
  const text = FACT_STATUS_LABEL[row.fact_status] || row.fact_status || "—";
  return `${text} · r${row.fact_revision}`;
}

function BoardKpi({
  label,
  lines,
  amount,
  foot,
}: {
  label: string;
  lines: number;
  amount: number;
  foot: ReactNode;
}) {
  return (
    <div className="ib-kpi">
      <div className="ib-kpi-title">
        <span>{label}</span>
        <span className="ib-kpi-tag">实时</span>
      </div>
      <div className="ib-kpi-main">
        <div className="ib-kpi-big">
          <b>{num(lines)}</b>
          <em>行</em>
        </div>
        <div className="ib-kpi-amount">
          <span>金额</span>
          <b>{wan(amount)}</b>
          <em>万元</em>
        </div>
      </div>
      <div className="ib-kpi-foot">{foot}</div>
    </div>
  );
}

function BarCell({ value, max, text }: { value: number; max: number; text: string }) {
  const width = max > 0 && value > 0 ? Math.max(2, Math.round((value / max) * 100)) : 0;
  return (
    <td className="num ib-barcell">
      <span>{text}</span>
      <span className="ib-bar" aria-hidden="true">
        <span style={{ width: `${width}%` }} />
      </span>
    </td>
  );
}

function ZoneLabel({ zone }: { zone: Pick<PendingZone, "zone_code" | "zone_name"> }) {
  if (!zone.zone_code) {
    return (
      <span className="ib-zone">
        <span className="ib-zone-badge unk">未知</span>
      </span>
    );
  }
  return (
    <span className="ib-zone">
      <span className="ib-zone-badge">{zone.zone_code}</span>
      <span>{zone.zone_name}</span>
    </span>
  );
}

/** 仓库占比取前 7 名，其余并入“其他仓”，避免图例过多挤在一起。 */
function shareRows(rows: { label: string; value: number }[], max = 7) {
  const positive = rows.filter((row) => row.value > 0).sort((a, b) => b.value - a.value);
  if (positive.length <= max) return positive;
  const head = positive.slice(0, max - 1);
  const rest = positive.slice(max - 1).reduce((sum, row) => sum + row.value, 0);
  return [...head, { label: `其他 ${positive.length - (max - 1)} 仓`, value: Math.round(rest * 100) / 100 }];
}

export default function InboundPage() {
  const date = useBizDate();
  const warehouse = useApp((state) => state.warehouse);
  const [days, setDays] = useState<Days>("14");
  const [hourlyMetric, setHourlyMetric] = useState<HourlyMetric>("lines");
  const [dailyMetric, setDailyMetric] = useState<DailyMetric>("amount");
  const [pendingZone, setPendingZone] = useState("");
  const [pendingDate, setPendingDate] = useState("");
  const [pendingPage, setPendingPage] = useState(0);

  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["inbound-overview", days, date, warehouse],
    queryFn: () =>
      api<InboundOverview>("/api/inbound/overview", {
        query: { days: Number(days), date: date || undefined },
      }),
    staleTime: 30_000,
  });

  const pending = data?.pending;
  const pendingTotal = pending?.lines || 0;
  const anchorKey = data?.anchor_date || "";
  useEffect(() => {
    setPendingZone("");
    setPendingDate("");
    setPendingPage(0);
  }, [anchorKey, warehouse, date]);

  const detailsQuery = useQuery({
    queryKey: ["inbound-pending-rows", days, date, warehouse, pendingZone, pendingDate, pendingPage],
    queryFn: () =>
      api<PendingRowsResponse>("/api/inbound/pending-rows", {
        query: {
          date: date || undefined,
          zone: pendingZone || undefined,
          recv_date: pendingDate || undefined,
          limit: PENDING_PAGE_SIZE,
          offset: pendingPage * PENDING_PAGE_SIZE,
        },
      }),
    enabled: Boolean(data && pendingTotal > 0),
    staleTime: 30_000,
  });

  const live = data?.live;
  const people = data?.people || [];
  const scopeCount = data ? data.scope.warehouse_codes.length : 0;
  const scopeLabel = data
    ? data.scope.selected_warehouse
      ? `${data.scope.selected_warehouse} · ${data.warehouses[0]?.warehouse_name || data.scope.selected_warehouse}`
      : `全部可见仓（${scopeCount} 仓）`
    : "—";

  const hourly = data?.hourly || [];
  const dataMaxHour = hourly.reduce(
    (max, row) =>
      row.receive_lines || row.receive_qty || row.receive_amount || row.putaway_lines || row.putaway_qty || row.putaway_amount
        ? Math.max(max, row.hour)
        : max,
    0,
  );
  const asOfHour = data ? Number(data.as_of.slice(11, 13)) : 23;
  const lastHour = data
    ? data.anchor_date === data.today
      ? Math.min(23, Math.max(Number.isFinite(asOfHour) ? asOfHour : 23, dataMaxHour))
      : 23
    : 23;
  const hourRows = hourly.filter((row) => row.hour <= lastHour);
  const hasHourly = hourRows.some(
    (row) =>
      row.receive_lines > 0 || row.receive_qty > 0 || row.receive_amount > 0 ||
      row.putaway_lines > 0 || row.putaway_qty > 0 || row.putaway_amount > 0,
  );
  const hourlyCategories = hourRows.map((row) => `${String(row.hour).padStart(2, "0")}时`);
  const hourlySeries =
    hourlyMetric === "lines"
      ? [
          { name: "收货行数", values: hourRows.map((row) => row.receive_lines) },
          { name: "上架行数", values: hourRows.map((row) => row.putaway_lines) },
        ]
      : hourlyMetric === "amount"
        ? [
            { name: "收货金额", values: hourRows.map((row) => wanValue(row.receive_amount)) },
            { name: "上架金额", values: hourRows.map((row) => wanValue(row.putaway_amount)) },
          ]
        : [
            { name: "收货数量", values: hourRows.map((row) => row.receive_qty) },
            { name: "上架数量", values: hourRows.map((row) => row.putaway_qty) },
          ];
  const hourlySub =
    hourlyMetric === "lines"
      ? "收货按收货时间、上架按上架时间 · 行数"
      : hourlyMetric === "amount"
        ? "收货按收货时间、上架按上架时间 · 金额(万元)"
        : "收货按收货时间、上架按上架时间 · 数量(件)";

  const receiveShare = data
    ? shareRows(
        data.warehouses.map((row) => ({
          label: row.warehouse_name,
          value: wanValue(row.live.receive_amount),
        })),
      )
    : [];

  const settledDays = data ? data.daily.filter((row) => row.warehouses > 0) : [];
  const settledNewestFirst = [...settledDays].reverse();
  const dailyCategories = settledDays.map((row) => row.biz_date.slice(5));
  const dailySeries =
    dailyMetric === "lines"
      ? [
          { name: "收货行数", values: settledDays.map((row) => row.receive_lines) },
          { name: "上架行数", values: settledDays.map((row) => row.putaway_lines) },
        ]
      : dailyMetric === "qty"
        ? [
            { name: "收货数量", values: settledDays.map((row) => row.receive_qty) },
            { name: "上架数量", values: settledDays.map((row) => row.putaway_qty) },
          ]
        : [
            { name: "收货金额", values: settledDays.map((row) => wanValue(row.receive_amount)) },
            { name: "上架金额", values: settledDays.map((row) => wanValue(row.putaway_amount)) },
          ];
  const dailyPalette = ["#c2410c", PUTAWAY_COLOR];
  const dailySub =
    dailyMetric === "lines"
      ? "已结算日 · 每仓每日最新 revision 跨仓合计 · 行数；尚未结算的当日不包含"
      : dailyMetric === "qty"
        ? "已结算日 · 每仓每日最新 revision 跨仓合计 · 数量(件)；尚未结算的当日不包含"
        : "已结算日 · 每仓每日最新 revision 跨仓合计 · 金额(万元)；尚未结算的当日不包含";

  const pendingZones = pending?.by_zone || [];
  const pendingDates = pending?.by_date || [];
  const pendingShare = pendingZones
    .filter((zone) => zone.amount > 0)
    .map((zone) => ({ label: zone.zone_name, value: wanValue(zone.amount) }));
  const pendingDonutPalette = pendingShare.map((item) => {
    const zone = pendingZones.find((z) => z.zone_name === item.label);
    return zone ? zoneColor(pendingZones, zoneKey(zone)) : "#94a3b8";
  });
  const pendingDateOptions = pendingDates.map((row) => row.recv_date);
  const details = detailsQuery.data;
  const detailTotal = details?.total || 0;
  const detailPageCount = Math.max(1, Math.ceil(detailTotal / PENDING_PAGE_SIZE));

  const receiveRows = data
    ? data.warehouses
        .filter((row) => row.live.receive_lines > 0 || row.live.receive_qty > 0 || row.live.receive_amount > 0)
        .sort((a, b) => b.live.receive_amount - a.live.receive_amount)
    : [];
  const putawayRows = data
    ? data.warehouses
        .filter((row) => row.live.putaway_lines > 0 || row.live.putaway_qty > 0 || row.live.putaway_amount > 0)
        .sort((a, b) => b.live.putaway_amount - a.live.putaway_amount)
    : [];
  const recvMaxQty = Math.max(0, ...receiveRows.map((row) => row.live.receive_qty));
  const recvMaxAmount = Math.max(0, ...receiveRows.map((row) => row.live.receive_amount));
  const putMaxQty = Math.max(0, ...putawayRows.map((row) => row.live.putaway_qty));
  const putMaxAmount = Math.max(0, ...putawayRows.map((row) => row.live.putaway_amount));

  return (
    <div className="inbound-board">
      <div className="ib-topbar">
        <div className="ib-brand">
          <span className="ib-brand-name">work-atlas</span>
          <span className="ib-sep">/</span>
          <h1 className="ib-title">入库总览</h1>
        </div>
        <div className="ib-topmeta">
          <span className="ib-pill">仓库：{scopeLabel}</span>
          <span className="ib-asof">数据时点 {data ? data.as_of.slice(0, 16) : "—"}</span>
        </div>
      </div>

      <div className="ib-subbar">
        <div className="ib-subnote">
          今日 / 本月实时值取自入库源表；每日趋势、结算状态、人效取自日结事实
          {data ? ` · 业务日 ${data.anchor_date}` : ""}
        </div>
        <div className="ib-actions">
          <Seg<Days>
            items={[
              { key: "7", label: "近 7 天" },
              { key: "14", label: "近 14 天" },
              { key: "30", label: "近 30 天" },
            ]}
            value={days}
            onChange={setDays}
          />
          <button className="btn ib-refresh" onClick={() => void refetch()}>
            刷新
          </button>
        </div>
      </div>

      {isLoading && (
        <div className="ib-state">
          <Loading />
        </div>
      )}
      {error && (
        <div className="ib-state">
          <Empty text={(error as Error).message} />
        </div>
      )}

      {data && live && (
        <>
          <div className="ib-kpicards">
            <InboundFlowKpiCards flow={data.flow} />
            <BoardKpi
              label="今日已收"
              lines={live.receive_lines}
              amount={live.receive_amount}
              foot={`${num(live.receive_qty)} 件 · ${num(live.receive_orders)} 单 · ${num(live.parts || 0)} 个品种`}
            />
            <BoardKpi
              label="今日已上架"
              lines={live.putaway_lines}
              amount={live.putaway_amount}
              foot={`${num(live.putaway_qty)} 件 · 上架率 ${ratioText(live.putaway_qty, live.receive_qty)}`}
            />
            <BoardKpi
              label="本月已收"
              lines={data.month.receive_lines}
              amount={data.month.receive_amount}
              foot={`${num(data.month.receive_qty)} 件 · ${data.month.date_from.slice(5)} 至 ${data.month.date_to.slice(5)}`}
            />
            <InboundFlowUnreceivedCard flow={data.flow} />
          </div>

          <InboundFlowAlerts flow={data.flow} />
          {data.flow?.available ? (
            <div className="ib-flow-note">
              {data.flow.thresholds_note || "预警阈值为设计图稿默认草案，待业务确认；按仓可配。"}
              {data.flow.snapshot_at ? ` 快照时点 ${data.flow.snapshot_at.slice(0, 16)}。` : ""}
            </div>
          ) : null}

          <div className="ib-two ib-charts">
            <section className="panel ib-panel">
              <div className="panel-head">
                <div>
                  <div className="panel-title">今日作业 · 分时</div>
                  <div className="panel-sub">{hourlySub}</div>
                </div>
                <div className="ib-head-tools">
                  <Seg<HourlyMetric>
                    items={[
                      { key: "lines", label: "行数" },
                      { key: "qty", label: "数量" },
                      { key: "amount", label: "金额" },
                    ]}
                    value={hourlyMetric}
                    onChange={setHourlyMetric}
                  />
                  <span className="ib-mini-tag">实时</span>
                </div>
              </div>
              <div className="ib-panel-body">
                {hasHourly ? (
                  <BarChart
                    categories={hourlyCategories}
                    series={hourlySeries}
                    height={260}
                    palette={[RECEIVE_COLOR, PUTAWAY_COLOR]}
                    fontSize={12}
                  />
                ) : (
                  <Empty text="当日尚无收货/上架记录" />
                )}
              </div>
            </section>

            <section className="panel ib-panel">
              <div className="panel-head">
                <div>
                  <div className="panel-title">今日收货金额 · 仓库占比</div>
                  <div className="panel-sub">实时 · 金额(万元)</div>
                </div>
                <span className="ib-mini-tag">实时</span>
              </div>
              <div className="ib-panel-body">
                {receiveShare.length > 0 ? (
                  <div className="ib-donut-wrap">
                    <DonutChart
                      rows={receiveShare}
                      height={260}
                      palette={SHARE_PALETTE}
                      fontSize={12}
                      showValues
                      percentLabels
                    />
                    <div className="ib-donut-center">
                      <b>{wan(live.receive_amount)}</b>
                      <span>今日收货金额(万元)</span>
                    </div>
                  </div>
                ) : (
                  <Empty text="今日暂无收货金额" />
                )}
              </div>
            </section>
          </div>

          <div className="ib-two">
            <section className="panel ib-panel">
              <div className="panel-head">
                <div>
                  <div className="panel-title">今日已收 · 按仓库</div>
                  <div className="panel-sub">{data.anchor_date} · 实时值；无作业的仓库不列出</div>
                </div>
                <span className="ib-mini-tag">{receiveRows.length} 仓有收货</span>
              </div>
              {receiveRows.length === 0 ? (
                <Empty text="今日暂无收货实时记录" />
              ) : (
                <div className="ib-tablewrap">
                  <table className="tbl ib-tbl">
                    <thead>
                      <tr>
                        <th>仓库</th>
                        <th className="num">收货单数</th>
                        <th className="num">行数</th>
                        <th className="num">品种数</th>
                        <th className="num">数量(件)</th>
                        <th className="num">金额(万元)</th>
                      </tr>
                    </thead>
                    <tbody>
                      {receiveRows.map((row) => (
                        <tr key={row.warehouse_code}>
                          <td>
                            <div className="ib-wh">
                              <b>{row.warehouse_name}</b>
                              <span>
                                {row.warehouse_code} · {factLabel(row)}
                              </span>
                            </div>
                          </td>
                          <td className="num">{num(row.live.receive_orders)}</td>
                          <td className="num">{num(row.live.receive_lines)}</td>
                          <td className="num">{num(row.live.parts || 0)}</td>
                          <BarCell
                            value={row.live.receive_qty}
                            max={recvMaxQty}
                            text={num(row.live.receive_qty)}
                          />
                          <BarCell
                            value={row.live.receive_amount}
                            max={recvMaxAmount}
                            text={wan(row.live.receive_amount)}
                          />
                        </tr>
                      ))}
                    </tbody>
                    <tfoot>
                      <tr>
                        <td>合计</td>
                        <td className="num">{num(live.receive_orders)}</td>
                        <td className="num">{num(live.receive_lines)}</td>
                        <td className="num">{num(live.parts || 0)}</td>
                        <td className="num">{num(live.receive_qty)}</td>
                        <td className="num">{wan(live.receive_amount)}</td>
                      </tr>
                    </tfoot>
                  </table>
                </div>
              )}
            </section>

            <section className="panel ib-panel">
              <div className="panel-head">
                <div>
                  <div className="panel-title">今日已上架 · 按仓库</div>
                  <div className="panel-sub">{data.anchor_date} · 实时值；无作业的仓库不列出</div>
                </div>
                <span className="ib-mini-tag">{putawayRows.length} 仓有上架</span>
              </div>
              {putawayRows.length === 0 ? (
                <Empty text="今日暂无上架实时记录" />
              ) : (
                <div className="ib-tablewrap">
                  <table className="tbl ib-tbl">
                    <thead>
                      <tr>
                        <th>仓库</th>
                        <th className="num">上架单数</th>
                        <th className="num">行数</th>
                        <th className="num">数量(件)</th>
                        <th className="num">金额(万元)</th>
                      </tr>
                    </thead>
                    <tbody>
                      {putawayRows.map((row) => (
                        <tr key={row.warehouse_code}>
                          <td>
                            <div className="ib-wh">
                              <b>{row.warehouse_name}</b>
                              <span>
                                {row.warehouse_code} · {factLabel(row)}
                              </span>
                            </div>
                          </td>
                          <td className="num">{num(row.live.putaway_orders)}</td>
                          <td className="num">{num(row.live.putaway_lines)}</td>
                          <BarCell
                            value={row.live.putaway_qty}
                            max={putMaxQty}
                            text={num(row.live.putaway_qty)}
                          />
                          <BarCell
                            value={row.live.putaway_amount}
                            max={putMaxAmount}
                            text={wan(row.live.putaway_amount)}
                          />
                        </tr>
                      ))}
                    </tbody>
                    <tfoot>
                      <tr>
                        <td>合计</td>
                        <td className="num">{num(live.putaway_orders)}</td>
                        <td className="num">{num(live.putaway_lines)}</td>
                        <td className="num">{num(live.putaway_qty)}</td>
                        <td className="num">{wan(live.putaway_amount)}</td>
                      </tr>
                    </tfoot>
                  </table>
                </div>
              )}
            </section>
          </div>

          <InboundFlowDetails flow={data.flow} />

          <section className="panel ib-panel">
            <div className="panel-head">
              <div>
                  <div className="panel-title">每日结算趋势</div>
                <div className="panel-sub">{dailySub}</div>
              </div>
              <div className="ib-head-tools">
                <Seg<DailyMetric>
                  items={[
                    { key: "amount", label: "金额" },
                    { key: "lines", label: "行数" },
                    { key: "qty", label: "数量" },
                  ]}
                  value={dailyMetric}
                  onChange={setDailyMetric}
                />
                <span className="ib-mini-tag">{settledDays.length} 天已结算</span>
              </div>
            </div>
            <div className="ib-panel-body">
              {settledDays.length > 0 ? (
                <BarChart
                  categories={dailyCategories}
                  series={dailySeries}
                  height={270}
                  palette={dailyPalette}
                  fontSize={12}
                />
              ) : (
                <Empty text={`近 ${data.days} 天尚无已结算的入库事实`} />
              )}
            </div>
          </section>

          {pending && pending.lines > 0 ? (
            <>
              <div className="ib-pending-top">
                <section className="panel ib-panel">
                  <div className="panel-head">
                    <div>
                      <div className="panel-title">已收货未上架 · 按库区</div>
                      <div className="panel-sub">
                        源表实时快照 · DataDrive 行 · 未上架量 = 收货量 − 累计上架量（截零）
                      </div>
                    </div>
                    <span className="ib-mini-tag">
                      {num(pending.lines)} 行 · {num(pending.qty)} 件
                    </span>
                  </div>
                  <div className="ib-panel-body ib-pending-body">
                    <div className="ib-pending-split">
                      <div className="ib-tablewrap ib-pending-table">
                        <table className="tbl ib-tbl">
                          <thead>
                            <tr>
                              <th>库区</th>
                              <th className="num">行数</th>
                              <th className="num">未上架量(件)</th>
                              <th className="num">金额(万元)</th>
                            </tr>
                          </thead>
                          <tbody>
                            {pendingZones.map((zone) => (
                              <tr key={zoneKey(zone)}>
                                <td>
                                  <ZoneLabel zone={zone} />
                                </td>
                                <td className="num">{num(zone.lines)}</td>
                                <BarCell
                                  value={zone.qty}
                                  max={Math.max(0, ...pendingZones.map((item) => item.qty))}
                                  text={num(zone.qty)}
                                />
                                <BarCell
                                  value={zone.amount}
                                  max={Math.max(0, ...pendingZones.map((item) => item.amount))}
                                  text={wan(zone.amount)}
                                />
                              </tr>
                            ))}
                          </tbody>
                          <tfoot>
                            <tr>
                              <td>合计</td>
                              <td className="num">{num(pending.lines)}</td>
                              <td className="num">{num(pending.qty)}</td>
                              <td className="num">{wan(pending.amount)}</td>
                            </tr>
                          </tfoot>
                        </table>
                      </div>
                      {pendingShare.length > 0 && (
                        <div className="ib-donut-wrap ib-pending-donut">
                          <DonutChart
                            rows={pendingShare}
                            height={220}
                            palette={pendingDonutPalette}
                            fontSize={11}
                            showValues
                            percentLabels
                          />
                          <div className="ib-donut-center">
                            <b>{wan(pending.amount)}</b>
                            <span>待上架金额(万元)</span>
                          </div>
                        </div>
                      )}
                    </div>
                    <div className="ib-note">
                      库区取推荐库位（suggest_loc）首字符，匹配「数据源 → 库区名称」中的单字符代码（如 F = 散件区）；UNKNOWN、空值或未登记前缀归为“未知”。明细见下方，点击库区筛选可查看。
                    </div>
                  </div>
                </section>

                <section className="panel ib-panel">
                  <div className="panel-head">
                    <div>
                      <div className="panel-title">已收货未上架 · 按收货日期 × 库区（行数）</div>
                      <div className="panel-sub">当前待上架明细按收货日期与库区分布 · 堆叠行数</div>
                    </div>
                    <span className="ib-mini-tag">{pendingDates.length} 个收货日</span>
                  </div>
                  <div className="ib-panel-body">
                    <BarChart
                      categories={pendingDates.map((row) => row.recv_date.slice(5))}
                      series={pendingZones.map((zone) => ({
                        name: zone.zone_name,
                        values: pendingDates.map(
                          (row) => row.zones.find((item) => zoneKey(item) === zoneKey(zone))?.lines || 0,
                        ),
                      }))}
                      height={260}
                      stacked
                      palette={pendingZones.map((zone) => zoneColor(pendingZones, zoneKey(zone)))}
                      fontSize={11}
                    />
                  </div>
                </section>
              </div>

              <section className="panel ib-panel">
                <div className="panel-head ib-detail-head">
                  <div>
                    <div className="panel-title">已收货未上架 · 明细</div>
                    <div className="panel-sub">
                      当前账本实时快照 · 收货日期截至 {pending.anchor_date} · 仅 DataDrive 行 · 待上架 = 收货量 &gt; 累计上架量
                    </div>
                  </div>
                  <div className="ib-head-tools ib-detail-tools">
                    <select
                      className="ib-select"
                      aria-label="按库区筛选待上架明细"
                      value={pendingZone}
                      onChange={(event) => {
                        setPendingZone(event.target.value);
                        setPendingPage(0);
                      }}
                    >
                      <option value="">全部库区</option>
                      {pendingZones.map((zone) => (
                        <option key={zoneKey(zone)} value={zoneKey(zone)}>
                          {zone.zone_name}
                        </option>
                      ))}
                    </select>
                    <select
                      className="ib-select"
                      aria-label="按收货日期筛选待上架明细"
                      value={pendingDate}
                      onChange={(event) => {
                        setPendingDate(event.target.value);
                        setPendingPage(0);
                      }}
                    >
                      <option value="">全部收货日期</option>
                      {pendingDateOptions.map((item) => (
                        <option key={item} value={item}>
                          {item}
                        </option>
                      ))}
                    </select>
                    <span className="ib-mini-tag">
                      {num(detailTotal)} 行 · 第 {Math.min(pendingPage + 1, detailPageCount)} / {detailPageCount} 页
                    </span>
                  </div>
                </div>
                {detailsQuery.isLoading ? (
                  <div className="ib-state">
                    <Loading />
                  </div>
                ) : detailsQuery.error ? (
                  <Empty text={(detailsQuery.error as Error).message} />
                ) : !details || details.rows.length === 0 ? (
                  <Empty text="当前筛选下无待上架明细" />
                ) : (
                  <>
                    <div className="ib-tablewrap">
                      <table className="tbl ib-tbl ib-detail-tbl">
                        <thead>
                          <tr>
                            <th>仓库</th>
                            <th>收货日期</th>
                            <th className="num">已等天数</th>
                            <th>收货单号</th>
                            <th>备件编码</th>
                            <th>备件名称</th>
                            <th>推荐库位</th>
                            <th>库区</th>
                            <th className="num">未上架量(件)</th>
                            <th className="num">金额(万元)</th>
                          </tr>
                        </thead>
                        <tbody>
                          {details.rows.map((row, index) => (
                            <tr key={`${row.warehouse_code}-${row.recv_no}-${row.part_code}-${index}`}>
                              <td className="ib-nowrap">{row.warehouse_name}</td>
                              <td className="ib-nowrap">{row.recv_date}</td>
                              <td className="num">{num(row.wait_days)}</td>
                              <td className="ib-nowrap">{row.recv_no || "—"}</td>
                              <td className="ib-nowrap">{row.part_code || "—"}</td>
                              <td className="ib-partname" title={row.part_name}>{row.part_name || "—"}</td>
                              <td className="ib-loc">{row.suggest_loc || "—"}</td>
                              <td>
                                <ZoneLabel zone={row} />
                              </td>
                              <td className="num">{num(row.pending_qty)}</td>
                              <td className="num">{wan(row.amount)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                    <div className="ib-pager">
                      <span>
                        第 {pendingPage + 1} / {detailPageCount} 页 · 每页 {PENDING_PAGE_SIZE} 行 · 共 {num(detailTotal)} 行
                      </span>
                      <div className="ib-pager-btns">
                        <button
                          className="btn"
                          disabled={pendingPage <= 0}
                          onClick={() => setPendingPage((value) => Math.max(0, value - 1))}
                        >
                          上一页
                        </button>
                        <button
                          className="btn"
                          disabled={!detailsQuery.data?.has_more}
                          onClick={() => setPendingPage((value) => value + 1)}
                        >
                          下一页
                        </button>
                      </div>
                    </div>
                  </>
                )}
              </section>
            </>
          ) : (
            <section className="panel ib-panel">
              <div className="panel-head">
                <div>
                  <div className="panel-title">已收货未上架</div>
                  <div className="panel-sub">源表实时快照 · 仅 DataDrive 行</div>
                </div>
              </div>
              <Empty text="当前范围暂无待上架记录" />
            </section>
          )}

          <section className="panel ib-panel">
            <div className="panel-head">
              <div>
                <div className="panel-title">每日入库明细</div>
                <div className="panel-sub">结算事实 · 每仓每日最新 revision 跨仓合计</div>
              </div>
              <span className="ib-mini-tag">近 {data.days} 天 · {settledDays.length} 天已结算</span>
            </div>
            {settledNewestFirst.length === 0 ? (
              <Empty text={`近 ${data.days} 天内尚无已结算的入库事实`} />
            ) : (
              <div className="ib-tablewrap">
                <table className="tbl ib-tbl ib-daily-tbl">
                  <thead>
                    <tr>
                      <th>日期</th>
                      <th className="num">收货行数</th>
                      <th className="num">收货数量</th>
                      <th className="num">收货金额(万元)</th>
                      <th className="num">上架行数</th>
                      <th className="num">上架数量</th>
                      <th className="num">上架金额(万元)</th>
                      <th className="num">覆盖仓数</th>
                    </tr>
                  </thead>
                  <tbody>
                    {settledNewestFirst.map((row) => (
                      <tr key={row.biz_date}>
                        <td>{row.biz_date}</td>
                        <td className="num">{num(row.receive_lines)}</td>
                        <td className="num">{num(row.receive_qty)}</td>
                        <td className="num">{wan(row.receive_amount)}</td>
                        <td className="num">{num(row.putaway_lines)}</td>
                        <td className="num">{num(row.putaway_qty)}</td>
                        <td className="num">{wan(row.putaway_amount)}</td>
                        <td className="num">{num(row.warehouses)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <section className="panel ib-panel">
            <div className="panel-head">
              <div>
                <div className="panel-title">入库人效</div>
                <div className="panel-sub">{data.anchor_date} · 结算事实 · 收货与上架</div>
              </div>
              <span className="ib-mini-tag">
                收货 {data.people_summary.receive?.rows ?? 0} 行 · 上架 {data.people_summary.putaway?.rows ?? 0} 行
              </span>
            </div>
            {people.length === 0 ? (
              <Empty text="当日尚无入库人效结算事实" />
            ) : (
              <div className={`ib-tablewrap${people.length > 12 ? " ib-peoplewrap" : ""}`}>
                <table className="tbl ib-tbl">
                  <thead>
                    <tr>
                      <th>仓库</th>
                      <th>人员</th>
                      <th>角色</th>
                      <th className="num">行数</th>
                      <th className="num">工时(小时)</th>
                      <th className="num">金额(万元)</th>
                    </tr>
                  </thead>
                  <tbody>
                    {people.map((row) => (
                      <tr key={`${row.warehouse_code}-${row.role}-${row.person}`}>
                        <td>{row.warehouse_name}</td>
                        <td>{row.person}</td>
                        <td>{ROLE_LABEL[row.role] || row.role}</td>
                        <td className="num">{num(row.rows)}</td>
                        <td className="num">{num(row.hours_used, 2)}</td>
                        <td className="num">{num(row.amount, 2)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <div className="ib-foot">
            {data.source_note ||
              "今日/本月实时 KPI 与分时取自源表；日趋势、结算状态、人效取自每日结算事实（每仓每日最新 revision）。"}
          </div>
        </>
      )}
    </div>
  );
}
