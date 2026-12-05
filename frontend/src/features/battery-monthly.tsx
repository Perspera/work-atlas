import { useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api, download } from "../lib/api";
import { num } from "../lib/format";
import { useMeta } from "../lib/hooks";
import { useApp } from "../lib/store";
import { Empty, Loading, Modal, Seg } from "../components/ui";
import { LineChart } from "../components/charts";

interface MonthlyItem {
  part_code: string;
  part_name: string;
  counts: Record<string, number>;
  total: number;
  avg: number;
}

interface ForecastCandidate {
  key: string;
  label: string;
  mae: number | null;
  samples: number;
}

interface ForecastData {
  months: string[];
  values: number[];
  method: string;
  method_key: string;
  fallback: boolean;
  points: number;
  backtest: (number | null)[];
  current: { month: string; value: number } | null;
  accuracy: { mae: number | null; samples: number };
  candidates: ForecastCandidate[];
}

interface SeriesData {
  part_code: string;
  part_name: string;
  months: string[];
  values: number[];
  total: number;
  avg: number;
  avg_months: string[];
  peak_month: string;
  peak_qty: number;
  forecast: ForecastData;
}

interface MonthlyData {
  months: string[];
  rows: MonthlyItem[];
  month_totals: Record<string, number>;
  grand_total: number;
  avg_total: number;
  avg_months: string[];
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

function StatBlock({ label, value }: { label: string; value: string }) {
  return (
    <div style={{ border: "1px solid var(--rule)", borderRadius: 8, padding: "8px 12px" }}>
      <div className="muted small">{label}</div>
      <div style={{ fontSize: 20, fontWeight: 600, marginTop: 2 }}>{value}</div>
    </div>
  );
}

function SeriesModal({ code, onClose }: { code: string; onClose: () => void }) {
  const series = useQuery({
    queryKey: ["battery", "series", code],
    queryFn: () => api<SeriesData>("/api/battery/monthly/series", { query: { code } }),
  });
  const data = series.data;
  const forecast = data?.forecast;
  const hasForecast = Boolean(forecast && forecast.months.length > 0);
  const futureCount = hasForecast ? forecast!.months.length : 0;
  const categories = data ? [...data.months, ...(hasForecast ? forecast!.months : [])] : [];
  const historyCount = data ? data.months.length : 0;
  const actualValues = data
    ? [...data.values, ...Array.from({ length: futureCount }, () => null)]
    : [];
  const backtestValues = hasForecast
    ? [...forecast!.backtest, ...Array.from({ length: futureCount }, () => null)]
    : [];
  const currentPoint = hasForecast && forecast?.current ? forecast.current : null;
  const futureValues = hasForecast
    ? categories.map((_, index) => {
        if (index >= historyCount) return forecast!.values[index - historyCount];
        // 当月没有完整数据，补一个当月预测点，让虚线从当月开始
        if (index === historyCount - 1 && currentPoint) return currentPoint.value;
        return null;
      })
    : [];
  const lines = data
    ? [
        { name: "销量", values: actualValues as (number | null)[], color: "#1d5fbf" },
        ...(hasForecast
          ? [
              // 同一条「预测」线：已过月份实线（回测值），未来月份虚线
              { name: "预测", values: backtestValues as (number | null)[], color: "#b45309" },
              { name: "预测", values: futureValues as (number | null)[], color: "#b45309", dashed: true },
            ]
          : []),
      ]
    : [];
  const maeText = forecast && forecast.accuracy.mae !== null ? String(forecast.accuracy.mae) : "—";
  return (
    <Modal xl wide title={`${code} · 近一年销量`} onClose={onClose}>
      {series.isLoading && <Loading />}
      {series.error && <Empty text={(series.error as Error).message} />}
      {data && (
        <>
          <div className="muted small" style={{ marginBottom: 10 }}>
            {data.part_name || "—"} · {data.months[0]} ~ {data.months[data.months.length - 1]}
            {data.avg_months.length ? ` · 近 ${data.avg_months.length} 个月加权月均` : ""}
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(3, minmax(0, 1fr))", gap: 12,
            marginBottom: 14 }}>
            <StatBlock label="合计" value={num(data.total)} />
            <StatBlock label="月均（加权）" value={num(data.avg, 1)} />
            <StatBlock label="峰值" value={data.peak_month ? `${data.peak_month} · ${num(data.peak_qty)}` : "—"} />
          </div>
          <LineChart categories={categories} series={lines} height={420} showValues fontSize={11} />
          <div className="muted small" style={{ marginTop: 8 }}>
            {hasForecast && forecast ? (
              <>
                预测方法：{forecast.method}
                {forecast.accuracy.samples > 0
                  ? `（回测 MAE ${maeText}，${forecast.accuracy.samples} 个月${forecast.fallback ? "，样本不足已回退" : ""}）`
                  : "（样本不足，已回退）"}
                {" · "}
                {currentPoint ? `当月（${currentPoint.month}）≈ ${num(currentPoint.value)} · ` : ""}
                {forecast.months
                  .map((month, index) => `${month} ≈ ${num(forecast.values[index])}`)
                  .join("、")}
                {" · 仅供参考"}
              </>
            ) : (
              "近 12 个月样本不足，暂不预测"
            )}
          </div>
        </>
      )}
    </Modal>
  );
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
  const [seriesCode, setSeriesCode] = useState("");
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
          <table className="tbl" style={{ minWidth: Math.max(820, 460 + months.length * 86) }}>
            <thead>
              <tr>
                <th className="sticky-col">编码</th>
                <th className="sticky-col sticky-col-2">名称</th>
                {months.map((month) => (
                  <th key={month} className="num nowrap">{month}</th>
                ))}
                <th className="num nowrap" title="近 6 个月加权，当月按天折算">月均（加权）</th>
                <th className="num">合计</th>
              </tr>
            </thead>
            <tbody>
              {data.data.rows.length === 0 && (
                <tr>
                  <td colSpan={4 + months.length} className="empty-cell">
                    <Empty text="所选范围内没有动力电池销售数据" />
                  </td>
                </tr>
              )}
              {data.data.rows.map((item) => (
                <tr key={item.part_code}>
                  <td className="sticky-col">
                    <button type="button" className="cell-link mono" title="查看历史销量折线图"
                      onClick={() => setSeriesCode(item.part_code)}>{item.part_code}</button>
                  </td>
                  <td className="sticky-col sticky-col-2">{item.part_name || "-"}</td>
                  {months.map((month) => (
                    <CountCell key={month} value={item.counts[month]} />
                  ))}
                  <td className="num">{num(item.avg, 1)}</td>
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
                  <td className="num"><b>{num(data.data.avg_total, 1)}</b></td>
                  <td className="num"><b>{num(data.data.grand_total)}</b></td>
                </tr>
              </tfoot>
            )}
          </table>
        </div>
      )}
      {seriesCode && <SeriesModal code={seriesCode} onClose={() => setSeriesCode("")} />}
    </div>
  );
}
