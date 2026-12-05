import { useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api, download } from "../lib/api";
import { num } from "../lib/format";
import { useMeta } from "../lib/hooks";
import { useApp } from "../lib/store";
import { Empty, Loading, Seg } from "../components/ui";

interface MonthlyItem {
  part_code: string;
  part_name: string;
  counts: Record<string, number>;
  total: number;
}

interface MonthlyData {
  months: string[];
  rows: MonthlyItem[];
  month_totals: Record<string, number>;
  grand_total: number;
  history: {
    rows: number;
    codes: number;
    min_month: string | null;
    max_month: string | null;
    imported_at: string | null;
  };
  live: {
    rows: number;
    codes: number;
    min_month: string | null;
    max_month: string | null;
  };
}

type RangeKey = "12" | "all" | "custom";

/** 以 today 所在月为终点，向前 count 个月（含当月）的 YYYY-MM 区间。 */
function lastMonths(today: string, count: number): { from: string; to: string } {
  const match = /^(\d{4})-(\d{2})/.exec(today || "");
  if (!match) return { from: "", to: "" };
  let year = Number(match[1]);
  let month = Number(match[2]);
  const to = `${year}-${String(month).padStart(2, "0")}`;
  const total = year * 12 + (month - 1) - (count - 1);
  year = Math.floor(total / 12);
  month = (total % 12) + 1;
  const from = `${year}-${String(month).padStart(2, "0")}`;
  return { from, to };
}

function CountCell({ value }: { value: number | undefined }) {
  if (!value) return <td className="num muted">-</td>;
  return <td className="num">{num(value)}</td>;
}

export default function BatteryMonthlyPanel({
  canManage,
  refreshToken = 0,
}: {
  canManage: boolean;
  refreshToken?: number;
}) {
  const meta = useMeta();
  const toast = useApp((state) => state.toast);
  const today = meta.data?.today || "";
  const [range, setRange] = useState<RangeKey>("12");
  const [customFrom, setCustomFrom] = useState("");
  const [customTo, setCustomTo] = useState("");
  const [keyword, setKeyword] = useState("");
  const [applied, setApplied] = useState("");
  const [importing, setImporting] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

  const defaults = useMemo(() => lastMonths(today, 12), [today]);
  const from = range === "custom" ? customFrom : range === "12" ? defaults.from : "";
  const to = range === "custom" ? customTo : range === "12" ? defaults.to : "";

  const data = useQuery({
    queryKey: ["battery", "monthly", from, to, applied, refreshToken],
    queryFn: () =>
      api<MonthlyData>("/api/battery/monthly", { query: { from, to, q: applied } }),
    enabled: Boolean(today),
  });

  const importHistory = async (file: File) => {
    setImporting(true);
    try {
      const result = await api<{ inserted: number; updated: number; skipped: number }>(
        "/api/battery/history/import",
        { method: "POST", rawBody: file },
      );
      toast(
        `历史登记表已导入：新增 ${num(result.inserted)} 行，更新 ${num(result.updated)} 行，跳过 ${num(result.skipped)} 行`,
        "ok",
      );
      void data.refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setImporting(false);
      if (fileRef.current) fileRef.current.value = "";
    }
  };

  const months = data.data?.months || [];
  const history = data.data?.history;

  return (
    <div className="panel">
      <div className="panel-head">
        <div className="panel-title">编码 × 月份销售数量</div>
        <div className="panel-sub">
          {history
            ? history.rows
              ? `历史登记表 ${num(history.rows)} 行（${history.min_month || "—"} ~ ${history.max_month || "—"}，导入于 ${history.imported_at || "—"}）`
              : "尚未导入历史登记表"
            : ""}
          {data.data ? ` · 实时发运 ${num(data.data.live.rows)} 行` : ""}
        </div>
      </div>
      <div className="panel-body">
        <div className="toolbar" style={{ flexWrap: "wrap" }}>
          <Seg
            items={[
              { key: "12", label: "最近 12 个月" },
              { key: "all", label: "全部" },
              { key: "custom", label: "自定义" },
            ]}
            value={range}
            onChange={(item) => setRange(item as RangeKey)}
          />
          {range === "custom" && (
            <>
              <input className="input" type="month" value={customFrom}
                onChange={(event) => setCustomFrom(event.target.value)} />
              <span className="muted">~</span>
              <input className="input" type="month" value={customTo}
                onChange={(event) => setCustomTo(event.target.value)} />
            </>
          )}
          <input className="input" style={{ width: 220 }} placeholder="编码 / 名称"
            value={keyword}
            onChange={(event) => setKeyword(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") setApplied(keyword.trim());
            }} />
          <button className="btn btn-sm" onClick={() => setApplied(keyword.trim())}>搜索</button>
          {canManage && (
            <label className="btn btn-sm" style={{ cursor: importing ? "wait" : "pointer" }}>
              {importing ? "导入中…" : "导入历史登记表"}
              <input ref={fileRef} type="file" accept=".xlsx,.xlsm,.csv" style={{ display: "none" }}
                disabled={importing}
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  if (file) void importHistory(file);
                }} />
            </label>
          )}
          <button className="btn btn-sm" onClick={() => download("/api/export/battery-monthly", {
            from, to, q: applied,
          })}>导出 Excel</button>
        </div>
      </div>

      {data.isLoading && <Loading />}
      {data.error && <Empty text={(data.error as Error).message} />}
      {data.data && (
        <div className="table-wrap monthly-wrap">
          <table className="tbl" style={{ minWidth: Math.max(720, 360 + months.length * 86) }}>
            <thead>
              <tr>
                <th className="sticky-col">编码</th>
                <th className="sticky-col sticky-col-2">名称</th>
                {months.map((month) => (
                  <th key={month} className="num nowrap">{month}</th>
                ))}
                <th className="num">合计</th>
              </tr>
            </thead>
            <tbody>
              {data.data.rows.length === 0 && (
                <tr>
                  <td colSpan={3 + months.length} className="empty-cell">
                    <Empty text="所选范围内没有动力电池销售数据" />
                  </td>
                </tr>
              )}
              {data.data.rows.map((item) => (
                <tr key={item.part_code}>
                  <td className="sticky-col mono">{item.part_code}</td>
                  <td className="sticky-col sticky-col-2">{item.part_name || "-"}</td>
                  {months.map((month) => (
                    <CountCell key={month} value={item.counts[month]} />
                  ))}
                  <td className="num"><b>{num(item.total)}</b></td>
                </tr>
              ))}
            </tbody>
            {data.data.rows.length > 0 && (
              <tfoot>
                <tr>
                  <td className="sticky-col"><b>合计</b></td>
                  <td className="sticky-col sticky-col-2" />
                  {months.map((month) => (
                    <td key={month} className="num">
                      <b>{num(data.data?.month_totals[month] || 0)}</b>
                    </td>
                  ))}
                  <td className="num"><b>{num(data.data.grand_total)}</b></td>
                </tr>
              </tfoot>
            )}
          </table>
        </div>
      )}
    </div>
  );
}
