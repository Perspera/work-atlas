import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api, download } from "../lib/api";
import { num } from "../lib/format";
import { hasPerm, useApp } from "../lib/store";
import { Empty, Loading, Modal, Panel } from "../components/ui";

interface ArchivedDate {
  biz_date: string;
  rows: number;
  archived_at?: string | null;
}

interface ArchiveList {
  orders: ArchivedDate[];
  labor: ArchivedDate[];
  last_archive_scan?: string | null;
  auto_enabled?: boolean;
}

interface OrderArchiveRow {
  seq: number;
  group_no: string;
  dealer: string;
  lines: number;
  amount: number | null;
  zone?: string | null;
  doc_type?: string | null;
  region?: string | null;
  route?: string | null;
  wave_no?: string | null;
  tms_status?: string | null;
  assignee?: string | null;
  included?: boolean;
}

interface LaborArchiveRow {
  person: string;
  pick_rows: number;
  pick_hours: number | null;
  pick_rate: number | null;
  check_rows: number;
  check_hours: number | null;
  check_rate: number | null;
}

interface ArchiveView {
  type: string;
  rows: OrderArchiveRow[] | LaborArchiveRow[];
  total?: number;
  summary?: { amount?: number };
  totals?: { pick_rows?: number; check_rows?: number };
  archived_at?: string | null;
}

function OrdersArchiveTable({ data }: { data: ArchiveView }) {
  const rows = (data.rows || []) as OrderArchiveRow[];
  return (
    <>
      <div className="small muted" style={{ marginBottom: 6 }}>
        共 {num(data.total)} 组 · 金额 {num(data.summary?.amount)} 元 · 归档 {data.archived_at || "-"}
      </div>
      <div className="table-wrap" style={{ maxHeight: "60vh" }}>
        <table className="tbl">
          <thead>
            <tr>
              <th>序号</th><th>订单组号</th><th>经销商</th><th className="num">行数</th>
              <th className="num">金额(元)</th><th>库区</th><th>单据类型</th><th>区域</th>
              <th>承运商</th><th>波次号</th><th>清洗</th><th>指派</th><th>计入</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 && <tr><td colSpan={13}><Empty text="无数据" /></td></tr>}
            {rows.map((row) => (
              <tr key={row.seq}>
                <td>{row.seq}</td>
                <td>{row.group_no}</td>
                <td>{row.dealer}</td>
                <td className="num">{num(row.lines)}</td>
                <td className="num">{num(row.amount, 2)}</td>
                <td>{row.zone || "-"}</td>
                <td>{row.doc_type || "-"}</td>
                <td>{row.region || "-"}</td>
                <td>{row.route || "-"}</td>
                <td>{row.wave_no || "-"}</td>
                <td>{row.tms_status || "-"}</td>
                <td>{row.assignee || "-"}</td>
                <td>{row.included ? "计入" : "已移出"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

function LaborArchiveTable({ data }: { data: ArchiveView }) {
  const rows = (data.rows || []) as LaborArchiveRow[];
  return (
    <>
      <div className="small muted" style={{ marginBottom: 6 }}>
        共 {rows.length} 人 · 拣货 {num(data.totals?.pick_rows)} 行 / 复核 {num(data.totals?.check_rows)} 行
        {" · 归档 "}{data.archived_at || "-"}
      </div>
      <div className="table-wrap" style={{ maxHeight: "60vh" }}>
        <table className="tbl">
          <thead>
            <tr>
              <th>人员</th><th className="num">拣货行</th><th className="num">拣货小时</th>
              <th className="num">拣货人效</th><th className="num">复核行</th>
              <th className="num">复核小时</th><th className="num">复核人效</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 && <tr><td colSpan={7}><Empty text="无数据" /></td></tr>}
            {rows.map((row, index) => (
              <tr key={`${row.person}-${index}`}>
                <td>{row.person}</td>
                <td className="num">{num(row.pick_rows)}</td>
                <td className="num">{num(row.pick_hours, 2)}</td>
                <td className="num">{row.pick_rate === null || row.pick_rate === undefined ? "-" : num(row.pick_rate, 1)}</td>
                <td className="num">{num(row.check_rows)}</td>
                <td className="num">{num(row.check_hours, 2)}</td>
                <td className="num">{row.check_rate === null || row.check_rate === undefined ? "-" : num(row.check_rate, 1)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

function ArchiveBlock({ title, rows, type, onView, canExport }: {
  title: string;
  rows: ArchivedDate[];
  type: "orders" | "labor";
  onView: (type: "orders" | "labor", date: string) => void;
  canExport: boolean;
}) {
  return (
    <div>
      <div className="panel-sub" style={{ marginBottom: 6 }}><b>{title}</b></div>
      <div className="table-wrap" style={{ maxHeight: 260 }}>
        <table className="tbl">
          <thead>
            <tr><th>日期</th><th className="num">行数/条数</th><th>归档时间</th><th>操作</th></tr>
          </thead>
          <tbody>
            {rows.length === 0 && <tr><td colSpan={4}><Empty text="还没有归档" /></td></tr>}
            {rows.map((row) => (
              <tr key={row.biz_date}>
                <td>{row.biz_date}</td>
                <td className="num">{num(row.rows)}</td>
                <td className="small muted">{row.archived_at || ""}</td>
                <td className="nowrap">
                  <button className="btn btn-sm btn-ghost" onClick={() => onView(type, row.biz_date)}>查看</button>
                  {canExport && (
                    <button className="btn btn-sm btn-ghost"
                      onClick={() => download("/api/export/archive.csv", { type, from: row.biz_date, to: row.biz_date })}>
                      导出
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default function SourceArchives({ bare = false }: { bare?: boolean }) {
  const me = useApp((state) => state.me);
  const toast = useApp((state) => state.toast);
  const canExport = hasPerm(me, "action.export");

  const [viewTarget, setViewTarget] = useState<{ type: "orders" | "labor"; date: string } | null>(null);
  const [range, setRange] = useState({ type: "orders", from: "", to: "" });

  const list = useQuery({
    queryKey: ["archive-list"],
    queryFn: () => api<ArchiveList>("/api/archive/list"),
  });

  const view = useQuery({
    queryKey: ["archive-view", viewTarget?.type, viewTarget?.date],
    queryFn: () => api<ArchiveView>("/api/archive/view", { query: { type: viewTarget!.type, date: viewTarget!.date } }),
    enabled: Boolean(viewTarget),
  });

  const onRangeExport = () => {
    if (!range.from || !range.to) {
      toast("请选择开始和结束日期", "err");
      return;
    }
    download("/api/export/archive.csv", { type: range.type, from: range.from, to: range.to });
  };

  return (
    <>
      <Panel
        bare={bare}
        title={bare ? undefined : "每日归档（订单组 / 人效）"}
        sub={list.data
          ? `自动归档已开启：扫描发现新增/变更时覆盖受影响日期${list.data.last_archive_scan ? ` · 上次自动归档：${list.data.last_archive_scan}` : ""}`
          : undefined}
      >
        {list.isLoading && <Loading text="加载归档清单" />}
        {list.error && <Empty text={(list.error as Error).message} />}
        {list.data && (
          <>
            <div className="grid cols-2" style={{ gap: 16 }}>
              <ArchiveBlock title="订单组归档" rows={list.data.orders || []} type="orders"
                onView={(type, date) => setViewTarget({ type, date })} canExport={canExport} />
              <ArchiveBlock title="人效归档" rows={list.data.labor || []} type="labor"
                onView={(type, date) => setViewTarget({ type, date })} canExport={canExport} />
            </div>
            {canExport && (
              <div className="toolbar" style={{ marginTop: 12, gap: 8, alignItems: "center" }}>
                <span className="small muted">区间导出：</span>
                <select className="select" style={{ height: 30 }} value={range.type}
                  onChange={(event) => setRange((prev) => ({ ...prev, type: event.target.value }))}>
                  <option value="orders">订单组归档</option>
                  <option value="labor">人效归档</option>
                </select>
                <input className="input" type="date" style={{ height: 30, width: 150 }} value={range.from}
                  onChange={(event) => setRange((prev) => ({ ...prev, from: event.target.value }))} />
                <span>—</span>
                <input className="input" type="date" style={{ height: 30, width: 150 }} value={range.to}
                  onChange={(event) => setRange((prev) => ({ ...prev, to: event.target.value }))} />
                <button className="btn btn-sm btn-primary" onClick={onRangeExport}>导出 CSV</button>
              </div>
            )}
          </>
        )}
      </Panel>

      {viewTarget && (
        <Modal
          title={`${viewTarget.type === "labor" ? "人效归档" : "订单组归档"} · ${viewTarget.date}`}
          wide
          onClose={() => setViewTarget(null)}
          footer={<button className="btn" onClick={() => setViewTarget(null)}>关闭</button>}
        >
          {view.isLoading && <Loading text="加载归档明细" />}
          {view.error && <Empty text={(view.error as Error).message} />}
          {view.data && (viewTarget.type === "labor"
            ? <LaborArchiveTable data={view.data} />
            : <OrdersArchiveTable data={view.data} />)}
        </Modal>
      )}
    </>
  );
}
