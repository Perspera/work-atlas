import { useEffect, useState } from "react";
import type { ReactNode } from "react";

import { DonutChart } from "../components/charts";
import { Empty } from "../components/ui";
import { num } from "../lib/format";

export interface FlowKpi {
  loads?: number;
  load_groups?: number;
  boxes?: number;
  lines?: number;
  orders?: number;
  qty: number;
  amount: number;
  earliest_biz_date?: string;
  overdue_orders?: number;
}
export interface FlowCoverage {
  warehouses: number;
  total: number;
  snapshot_at: string | null;
}
export interface FlowAlertDetail {
  boxes?: number;
  lines?: number;
  orders?: number;
  load_groups?: number;
  max_hours?: number;
}
export interface FlowAlert {
  key: string;
  title: string;
  count: number;
  unit: string;
  qty: number;
  amount: number;
  threshold: number;
  threshold_unit: string;
  details?: FlowAlertDetail;
}
export interface FlowLoad {
  load_id: string;
  box_no?: string;
  single: boolean;
  warehouse_codes: string[];
  center_name: string;
  plate_no: string;
  load_time: string;
  arrival_time: string;
  boxes: number;
  skus: number;
  lines: number;
  qty: number;
  amount: number;
}
export interface FlowCenterRow {
  center_name: string;
  loads: number;
  load_groups: number;
  boxes: number;
  qty: number;
  amount: number;
}
export interface FlowSourceRow {
  source_name: string;
  orders?: number;
  boxes?: number;
  lines: number;
  qty: number;
  amount: number;
  earliest_biz_date?: string;
}
export interface FlowDateRow {
  entry_date?: string;
  biz_date?: string;
  orders?: number;
  boxes?: number;
  lines: number;
  qty: number;
  amount: number;
  overdue_orders?: number;
}
export interface InboundFlow {
  available: boolean;
  snapshot_at: string | null;
  coverage: Record<string, FlowCoverage>;
  kpi: {
    transit: FlowKpi;
    arrived_today: FlowKpi;
    unshipped: FlowKpi;
    unreceived: FlowKpi;
  };
  alerts: FlowAlert[];
  transit: { by_load: FlowLoad[]; by_center: FlowCenterRow[] };
  arrived_today: { by_load: FlowLoad[]; by_center: FlowCenterRow[] };
  unshipped: { by_source: FlowSourceRow[]; by_date: FlowDateRow[]; overdue_boxes: number };
  unreceived: { by_source: FlowSourceRow[]; by_date: FlowDateRow[]; oldest_entry_date: string };
  thresholds_confirmed?: boolean;
  thresholds_note?: string;
}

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

function wan(yuan: number | null | undefined) {
  return num((Number(yuan) || 0) / 10000, 2);
}

function shortDate(text: string | undefined) {
  return text ? text.slice(5, 10) : "—";
}

function shortTime(text: string | undefined) {
  return text ? text.slice(5, 16) : "—";
}

function shareRows(items: { label: string; value: number }[], max = 7) {
  const rows = items.filter((row) => row.value > 0).sort((a, b) => b.value - a.value);
  if (rows.length <= max) return rows;
  const head = rows.slice(0, max - 1);
  const rest = rows.slice(max - 1);
  return [...head, { label: `其他 ${rest.length} 类`, value: rest.reduce((sum, row) => sum + row.value, 0) }];
}

function CoverageTag({ flow, dataset }: { flow: InboundFlow; dataset: string }) {
  const cov = flow.coverage[dataset];
  if (!flow.available || !cov) return <span className="ib-mini-tag">待接入</span>;
  return (
    <span className="ib-mini-tag" title={cov.snapshot_at ? `快照时点 ${cov.snapshot_at}` : ""}>
      {cov.warehouses === cov.total ? `${cov.warehouses} 仓快照` : `${cov.warehouses}/${cov.total} 仓快照`}
    </span>
  );
}

function FlowCard({
  label,
  value,
  unit,
  foot,
  tag,
  muted,
}: {
  label: string;
  value: string;
  unit?: string;
  foot: ReactNode;
  tag?: string;
  muted?: boolean;
}) {
  return (
    <div className="ib-kpi ib-flow-kpi">
      <div className="ib-kpi-title">
        <span>{label}</span>
        <span className={muted ? "ib-kpi-tag ib-kpi-tag-off" : "ib-kpi-tag"}>{tag || "快照"}</span>
      </div>
      <div className="ib-kpi-main">
        <div className={muted ? "ib-kpi-big ib-kpi-muted" : "ib-kpi-big"}>
          <b>{value}</b>
          {unit ? <em>{unit}</em> : null}
        </div>
      </div>
      <div className="ib-kpi-foot">{foot}</div>
    </div>
  );
}

/** 第一排 4 张状态快照 KPI 卡（直接放入 .ib-kpicards 网格）。 */
export function InboundFlowKpiCards({ flow }: { flow?: InboundFlow }) {
  const available = !!flow?.available;
  const k = flow?.kpi;
  if (!available || !k) {
    return (
      <>
        <FlowCard label="在途车次" value="—" foot="待状态快照接入" tag="待接入" muted />
        <FlowCard label="已装箱未发运" value="—" foot="待状态快照接入" tag="待接入" muted />
        <FlowCard label="明天到货车次" value="—" foot="预计到货时间字段尚未接入" tag="未接入" muted />
        <FlowCard label="今日已到车次" value="—" foot="待状态快照接入" tag="待接入" muted />
      </>
    );
  }
  return (
    <>
      <FlowCard
        label="在途车次"
        value={num(k.transit.loads || 0)}
        unit="车"
        foot={`${num(k.transit.boxes || 0)} 箱 · ${num(k.transit.qty)} 件 · ${wan(k.transit.amount)} 万元`}
      />
      <FlowCard
        label="已装箱未发运"
        value={num(k.unshipped.boxes || 0)}
        unit="箱"
        foot={`${num(k.unshipped.qty)} 件 · ${wan(k.unshipped.amount)} 万元${k.unshipped.earliest_biz_date ? ` · 最早 ${shortDate(k.unshipped.earliest_biz_date)} 装箱` : ""}`}
      />
      <FlowCard
        label="明天到货车次"
        value="—"
        foot="预计到货时间字段尚未接入 DataDrive 状态数据集"
        tag="未接入"
        muted
      />
      <FlowCard
        label="今日已到车次"
        value={num(k.arrived_today.loads || 0)}
        unit="车"
        foot={`${num(k.arrived_today.boxes || 0)} 箱 · ${num(k.arrived_today.qty)} 件 · ${wan(k.arrived_today.amount)} 万元`}
      />
    </>
  );
}

/** 第二排第 4 张卡：未收结余（替代“本月已上架”，对齐设计图稿“本月未收”位）。 */
export function InboundFlowUnreceivedCard({ flow }: { flow?: InboundFlow }) {
  const available = !!flow?.available;
  const k = flow?.kpi.unreceived;
  if (!available || !k) {
    return <FlowCard label="未收结余" value="—" foot="未收结余快照接入后展示" tag="待接入" muted />;
  }
  return (
    <div className="ib-kpi ib-flow-kpi">
      <div className="ib-kpi-title">
        <span>未收结余</span>
        <span className="ib-kpi-tag">快照</span>
      </div>
      <div className="ib-kpi-main">
        <div className="ib-kpi-big">
          <b>{num(k.orders || 0)}</b>
          <em>单</em>
        </div>
        <div className="ib-kpi-amount">
          <span>金额</span>
          <b>{wan(k.amount)}</b>
          <em>万元</em>
        </div>
      </div>
      <div className="ib-kpi-foot">
        {num(k.lines)} 行 · {num(k.qty)} 件
        {flow?.unreceived.oldest_entry_date ? ` · 最早 ${shortDate(flow.unreceived.oldest_entry_date)} 订单` : ""}
      </div>
    </div>
  );
}

const ALERT_RULES: Record<string, string> = {
  transit_unconfirmed_overdue: "装载 > {v}{u} 仍未到货确认",
  box_unshipped_overdue: "装箱日期距今 > {v}{u} 仍未装载",
  arrived_not_received_overdue: "到货确认 > {v}{u} 仍未收完",
  unreceived_overdue: "订单日期距今 > {v}{u} 仍未收完",
  pending_putaway_overdue: "收货日期距今 > {v}{u} 仍未上架",
};

function alertBody(alert: FlowAlert) {
  const d = alert.details || {};
  if (alert.key === "transit_unconfirmed_overdue") {
    return `${num(alert.qty)} 件 · ${wan(alert.amount)} 万元 · ${num(d.boxes || 0)} 箱`;
  }
  if (alert.key === "arrived_not_received_overdue") {
    return `${num(alert.qty)} 件 · ${wan(alert.amount)} 万元 · 最长 ${d.max_hours ?? 0} 小时`;
  }
  if (alert.key === "unreceived_overdue") {
    return `${num(alert.qty)} 件 · ${wan(alert.amount)} 万元 · ${num(d.lines || 0)} 行`;
  }
  if (alert.key === "pending_putaway_overdue") {
    return `${num(alert.qty)} 件 · ${wan(alert.amount)} 万元 · ${num(d.lines || 0)} 行`;
  }
  return `${num(alert.qty)} 件 · ${wan(alert.amount)} 万元 · ${num(d.lines || 0)} 行`;
}

/** 5 类阈值预警卡；阈值来自设计图稿默认草案（待业务确认，按仓可配）。 */
export function InboundFlowAlerts({ flow }: { flow?: InboundFlow }) {
  const available = !!flow?.available && Array.isArray(flow.alerts) && flow.alerts.length > 0;
  if (!available) {
    return (
      <div className="ib-alerts">
        {["在途超期未确认", "超期未装载", "已到未收", "未收超期", "已收未上架超期"].map((title) => (
          <div className="ib-alert zero" key={title}>
            <div className="ib-alert-head">
              <span className="ib-alert-title">{title}</span>
              <span className="ib-alert-count"><b>—</b></span>
            </div>
            <div className="ib-alert-body">状态快照待接入</div>
          </div>
        ))}
      </div>
    );
  }
  return (
    <div className="ib-alerts">
      {flow!.alerts.map((alert) => {
        const zero = !alert.count;
        const v = Number.isInteger(alert.threshold) ? alert.threshold : alert.threshold.toFixed(1);
        const rule = (ALERT_RULES[alert.key] || "").replace("{v}", String(v)).replace("{u}", alert.threshold_unit);
        return (
          <div className={zero ? "ib-alert zero" : "ib-alert"} key={alert.key}>
            <div className="ib-alert-head">
              <span className="ib-alert-title">{alert.title}</span>
              <span className="ib-alert-count">
                <b>{num(alert.count)}</b> {alert.unit}
              </span>
            </div>
            <div className="ib-alert-body">{alertBody(alert)}</div>
            <div className="ib-alert-rule">规则：{rule}（按仓可配）</div>
          </div>
        );
      })}
    </div>
  );
}

const LOAD_ROWS_FIRST = 8;
const LOAD_ROWS_STEP = 20;

function LoadRows({ loads, arrived, totals }: { loads: FlowLoad[]; arrived?: boolean; totals?: FlowKpi }) {
  const [visible, setVisible] = useState(LOAD_ROWS_FIRST);
  useEffect(() => {
    setVisible(LOAD_ROWS_FIRST);
  }, [loads]);
  if (!loads.length) {
    return <Empty text={arrived ? "今日暂无到货记录" : "当前无在途装载"} />;
  }
  const shown = loads.slice(0, visible);
  const sum = totals || loads.reduce(
    (acc, row) => ({ boxes: acc.boxes + (row.boxes || 0), qty: acc.qty + row.qty, amount: acc.amount + row.amount }),
    { boxes: 0, qty: 0, amount: 0 },
  );
  return (
    <div className="ib-tablewrap">
      <table className="tbl ib-tbl ib-flow-detail-tbl">
        <thead>
          <tr>
            <th>装载号</th>
            <th>中心仓</th>
            <th>车牌</th>
            <th>装载时间</th>
            {arrived ? <th>到货时间</th> : null}
            <th className="num">箱数</th>
            <th className="num">品种数</th>
            <th className="num">件数</th>
            <th className="num">金额(万元)</th>
            <th>类型</th>
          </tr>
        </thead>
        <tbody>
          {shown.map((row) => (
            <tr key={`${row.single ? "s" : "l"}-${row.load_id || row.box_no || row.load_time}`}>
              <td className="ib-nowrap ib-mono">{row.load_id || row.box_no || "—"}</td>
              <td className="ib-nowrap">{row.center_name}</td>
              <td className="ib-nowrap">{row.plate_no || "—"}</td>
              <td className="ib-nowrap">{shortTime(row.load_time)}</td>
              {arrived ? <td className="ib-nowrap">{shortTime(row.arrival_time)}</td> : null}
              <td className="num">{num(row.boxes)}</td>
              <td className="num">{num(row.skus)}</td>
              <td className="num">{num(row.qty)}</td>
              <td className="num">{wan(row.amount)}</td>
              <td>
                <span className={row.single ? "ib-type-tag single" : "ib-type-tag"}>{row.single ? "单箱补录" : "整车"}</span>
              </td>
            </tr>
          ))}
        </tbody>
        <tfoot>
          <tr>
            <td colSpan={arrived ? 5 : 4}>合计（全部 {num(loads.length)} 车次）</td>
            <td className="num">{num(sum.boxes || 0)}</td>
            <td className="num ib-flow-total-muted">—</td>
            <td className="num">{num(sum.qty)}</td>
            <td className="num">{wan(sum.amount)}</td>
            <td />
          </tr>
        </tfoot>
      </table>
      {loads.length > LOAD_ROWS_FIRST ? (
        <div className="ib-pager">
          <span>
            显示 {shown.length} / {num(loads.length)} 车次
          </span>
          <div className="ib-pager-btns">
            {visible < loads.length ? (
              <button
                type="button"
                className="btn"
                onClick={() => setVisible((value) => Math.min(value + LOAD_ROWS_STEP, loads.length))}
              >
                再显示 {Math.min(LOAD_ROWS_STEP, loads.length - visible)} 车次
              </button>
            ) : null}
            {visible > LOAD_ROWS_FIRST ? (
              <button type="button" className="btn" onClick={() => setVisible(LOAD_ROWS_FIRST)}>
                收起
              </button>
            ) : null}
          </div>
        </div>
      ) : null}
    </div>
  );
}

function CenterTable({ rows, arrived }: { rows: FlowCenterRow[]; arrived?: boolean }) {
  if (!rows.length) return <Empty text={arrived ? "今日暂无到货车次" : "当前无在途车次"} />;
  const total = rows.reduce(
    (acc, row) => ({
      loads: acc.loads + row.loads,
      load_groups: acc.load_groups + row.load_groups,
      boxes: acc.boxes + row.boxes,
      qty: acc.qty + row.qty,
      amount: acc.amount + row.amount,
    }),
    { loads: 0, load_groups: 0, boxes: 0, qty: 0, amount: 0 },
  );
  return (
    <div className="ib-tablewrap">
      <table className="tbl ib-tbl ib-flow-compact">
        <thead>
          <tr>
            <th>中心仓</th>
            <th className="num">车次</th>
            <th className="num">装载单</th>
            <th className="num">箱数</th>
            <th className="num">数量(件)</th>
            <th className="num">金额(万元)</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.center_name}>
              <td>{row.center_name}</td>
              <td className="num">{num(row.loads)}</td>
              <td className="num">{num(row.load_groups)}</td>
              <td className="num">{num(row.boxes)}</td>
              <td className="num">{num(row.qty)}</td>
              <td className="num">{wan(row.amount)}</td>
            </tr>
          ))}
        </tbody>
        <tfoot>
          <tr>
            <td>合计</td>
            <td className="num">{num(total.loads)}</td>
            <td className="num">{num(total.load_groups)}</td>
            <td className="num">{num(total.boxes)}</td>
            <td className="num">{num(total.qty)}</td>
            <td className="num">{wan(total.amount)}</td>
          </tr>
        </tfoot>
      </table>
    </div>
  );
}

/** 快照版块主体：在途/今日已到按中心仓与车次明细、已装箱未发运、未收结余。 */
export function InboundFlowDetails({ flow }: { flow?: InboundFlow }) {
  if (!flow?.available) return null;
  const transit = flow.transit;
  const arrived = flow.arrived_today;
  const un = flow.unreceived;
  const us = flow.unshipped;
  const sourceShare = shareRows(un.by_source.map((row) => ({ label: row.source_name, value: row.amount })));
  const byDate = un.by_date.slice(0, 12);
  return (
    <>
      <div className="ib-two">
        <section className="panel ib-panel">
          <div className="panel-head">
            <div>
              <div className="panel-title">在途 · 按中心仓</div>
              <div className="panel-sub">已装载、尚无到货时间 · 状态快照</div>
            </div>
            <CoverageTag flow={flow} dataset="box_status" />
          </div>
          <CenterTable rows={transit.by_center} />
        </section>
        <section className="panel ib-panel">
          <div className="panel-head">
            <div>
              <div className="panel-title">今日已到 · 按中心仓</div>
              <div className="panel-sub">到货时间在业务日当天 · 状态快照</div>
            </div>
            <CoverageTag flow={flow} dataset="box_status" />
          </div>
          <CenterTable rows={arrived.by_center} arrived />
        </section>
      </div>

      <section className="panel ib-panel">
        <div className="panel-head">
          <div>
            <div className="panel-title">已装箱未发运 · 按来源库房</div>
            <div className="panel-sub">已装箱尚未装载 · 来源按外部单号前缀 · 状态快照</div>
          </div>
          <CoverageTag flow={flow} dataset="box_unshipped" />
        </div>
        {!us.by_source.length ? (
          <Empty text="当前无已装箱未发运记录" />
        ) : (
          <div className="ib-tablewrap">
            <table className="tbl ib-tbl ib-flow-compact">
              <thead>
                <tr>
                  <th>来源库房</th>
                  <th className="num">未发箱数</th>
                  <th className="num">未发行数</th>
                  <th className="num">未发数量(件)</th>
                  <th className="num">未发金额(万元)</th>
                  <th className="num">最早装箱日期</th>
                </tr>
              </thead>
              <tbody>
                {us.by_source.map((row) => (
                  <tr key={row.source_name}>
                    <td>{row.source_name}</td>
                    <td className="num">{num(row.boxes || 0)}</td>
                    <td className="num">{num(row.lines)}</td>
                    <td className="num">{num(row.qty)}</td>
                    <td className="num">{wan(row.amount)}</td>
                    <td className="num">{shortDate(row.earliest_biz_date)}</td>
                  </tr>
                ))}
              </tbody>
              <tfoot>
                <tr>
                  <td>合计</td>
                  <td className="num">{num(flow.kpi.unshipped.boxes || 0)}</td>
                  <td className="num">{num(flow.kpi.unshipped.lines || 0)}</td>
                  <td className="num">{num(flow.kpi.unshipped.qty)}</td>
                  <td className="num">{wan(flow.kpi.unshipped.amount)}</td>
                  <td className="num">{shortDate(flow.kpi.unshipped.earliest_biz_date)}</td>
                </tr>
              </tfoot>
            </table>
          </div>
        )}
      </section>

      <section className="panel ib-panel">
        <div className="panel-head">
          <div>
            <div className="panel-title">未收结余 · 按来源库房</div>
            <div className="panel-sub">订单尚未收完 · 未收数量 = 预期 − 已收（截零） · 未收金额按调拨价</div>
          </div>
          <CoverageTag flow={flow} dataset="unreceived_balance" />
        </div>
        {!un.by_source.length ? (
          <Empty text="当前无未收结余记录" />
        ) : (
          <div className="ib-panel-body ib-flow-unreceived">
            <div className="ib-tablewrap ib-flow-unreceived-table">
              <table className="tbl ib-tbl">
                <thead>
                  <tr>
                    <th>来源库房</th>
                    <th className="num">未收单数</th>
                    <th className="num">未收行数</th>
                    <th className="num">未收数量(件)</th>
                    <th className="num">未收金额(万元)</th>
                  </tr>
                </thead>
                <tbody>
                  {un.by_source.map((row) => (
                    <tr key={row.source_name}>
                      <td>{row.source_name}</td>
                      <td className="num">{num(row.orders || 0)}</td>
                      <td className="num">{num(row.lines)}</td>
                      <td className="num">{num(row.qty)}</td>
                      <td className="num">{wan(row.amount)}</td>
                    </tr>
                  ))}
                </tbody>
                <tfoot>
                  <tr>
                    <td>合计</td>
                    <td className="num">{num(flow.kpi.unreceived.orders || 0)}</td>
                    <td className="num">{num(flow.kpi.unreceived.lines || 0)}</td>
                    <td className="num">{num(flow.kpi.unreceived.qty)}</td>
                    <td className="num">{wan(flow.kpi.unreceived.amount)}</td>
                  </tr>
                </tfoot>
              </table>
            </div>
            <div className="ib-donut-wrap">
              <DonutChart rows={sourceShare} height={252} palette={SHARE_PALETTE} fontSize={12} showValues percentLabels />
              <div className="ib-donut-center">
                <b>{wan(flow.kpi.unreceived.amount)}</b>
                <span>未收金额(万元)</span>
              </div>
            </div>
          </div>
        )}
      </section>

      <section className="panel ib-panel">
        <div className="panel-head">
          <div>
            <div className="panel-title">未收结余 · 按订单日期</div>
            <div className="panel-sub">超期单 = 订单日期距今超过阈值仍未收完（阈值为默认草案）</div>
          </div>
          <span className="ib-mini-tag">
            {un.by_date.length ? `共 ${un.by_date.length} 个订单日` : "无未收订单"}
          </span>
        </div>
        {!un.by_date.length ? (
          <Empty text="当前无未收订单" />
        ) : (
          <div className="ib-tablewrap">
            <table className="tbl ib-tbl ib-flow-compact">
              <thead>
                <tr>
                  <th>订单日期</th>
                  <th className="num">未收单数</th>
                  <th className="num">未收行数</th>
                  <th className="num">未收数量(件)</th>
                  <th className="num">未收金额(万元)</th>
                  <th className="num">超期单</th>
                </tr>
              </thead>
              <tbody>
                {byDate.map((row) => (
                  <tr key={row.entry_date || "unknown"}>
                    <td className="ib-nowrap">{row.entry_date || "未知"}</td>
                    <td className="num">{num(row.orders || 0)}</td>
                    <td className="num">{num(row.lines)}</td>
                    <td className="num">{num(row.qty)}</td>
                    <td className="num">{wan(row.amount)}</td>
                    <td className="num">{(row.overdue_orders || 0) > 0 ? <b className="ib-overdue">{num(row.overdue_orders || 0)}</b> : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {un.by_date.length > 12 ? (
              <div className="ib-note">仅展示最近 12 个订单日；全部 {un.by_date.length} 个订单日见接口返回或导出。</div>
            ) : null}
          </div>
        )}
      </section>

      <section className="panel ib-panel">
        <div className="panel-head">
          <div>
            <div className="panel-title">在途车次明细</div>
            <div className="panel-sub">已装载、尚无到货时间 · DataDrive 箱状态快照 · 车牌沿用源端脱敏值</div>
          </div>
          <CoverageTag flow={flow} dataset="box_status" />
        </div>
        <LoadRows loads={transit.by_load} totals={flow.kpi.transit} />
      </section>

      <section className="panel ib-panel">
        <div className="panel-head">
          <div>
            <div className="panel-title">今日已到车次明细</div>
            <div className="panel-sub">到货时间在业务日当天 · DataDrive 箱状态快照 · 车牌沿用源端脱敏值</div>
          </div>
          <CoverageTag flow={flow} dataset="box_status" />
        </div>
        <LoadRows loads={arrived.by_load} arrived totals={flow.kpi.arrived_today} />
      </section>
    </>
  );
}
