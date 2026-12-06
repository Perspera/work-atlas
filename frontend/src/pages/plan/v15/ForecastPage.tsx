import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Empty, Kpi, KpiBand, Loading, PageHead, Panel } from "../../../components/ui";
import { api } from "../../../lib/api";
import { num, pct } from "../../../lib/format";
import { hasPerm, useApp } from "../../../lib/store";
import { errText } from "../shared";

const METHODS: Record<string, string> = {
  ses: "SES 一次指数平滑",
  holt: "Holt 趋势",
  winters: "Holt-Winters 季节",
  croston: "Croston 间歇",
  sba: "SBA 间歇",
  tsb: "TSB 间歇",
  weighted_average: "6 月加权",
};

const CLASS_ORDER = ["平滑", "波动", "间歇", "块状", "无历史"];

type Mode = "overview" | "forecast" | "safety";

const TITLES: Record<Mode, { title: string; sub: string }> = {
  overview: {
    title: "预测总览",
    sub: "按 ADI/CV² 分类选择统计方法，滚动回测选优；同时给出安全库存与目标库存。",
  },
  forecast: {
    title: "需求预测",
    sub: "逐零件查看预测月需求、预测方法与回测 WAPE；分类筛选可定位平滑/波动/间歇/块状。",
  },
  safety: {
    title: "安全库存",
    sub: "按服务水平、提前期与需求波动计算安全库存和目标库存，按安全库存从高到低排列。",
  },
};

export default function ForecastPage({ mode = "overview" }: { mode?: Mode }) {
  const toast = useApp((state) => state.toast);
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const now = new Date();
  const [period, setPeriod] = useState(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`);
  const [warehouse, setWarehouse] = useState("华南分仓");
  const [klass, setKlass] = useState("");
  const [kw, setKw] = useState("");
  const [page, setPage] = useState(0);

  const meta = useQuery({ queryKey: ["plan", "meta"], queryFn: () => api<any>("/api/plan/meta") });
  const forecast = useQuery({
    queryKey: ["plan", "forecast", period, warehouse],
    queryFn: () => api<any>(`/api/plan/forecast?period=${encodeURIComponent(period)}&warehouse=${encodeURIComponent(warehouse)}`),
    enabled: Boolean(period && warehouse),
  });
  const backtest = useQuery({
    queryKey: ["plan", "backtest", warehouse],
    queryFn: () => api<any>(`/api/plan/backtest?warehouse=${encodeURIComponent(warehouse)}`),
  });
  const run = useMutation({
    mutationFn: () =>
      api<any>("/api/plan/forecast/run", { method: "POST", body: { period, warehouse } }),
    onSuccess: () => {
      toast("预测与安全库存已生成");
      void queryClient.invalidateQueries({ queryKey: ["plan", "forecast"] });
      void queryClient.invalidateQueries({ queryKey: ["plan", "backtest"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });

  const rows = forecast.data?.rows || [];
  const classCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const row of rows as any[]) {
      const key = row.demand_class || "无历史";
      counts[key] = (counts[key] || 0) + 1;
    }
    return counts;
  }, [rows]);

  const filtered = useMemo(() => {
    let list = rows as any[];
    if (klass) list = list.filter((row) => (row.demand_class || "无历史") === klass);
    if (kw.trim()) {
      const needle = kw.trim().toLowerCase();
      list = list.filter((row) =>
        String(row.part_code || "").toLowerCase().includes(needle)
        || String(row.part_name || "").toLowerCase().includes(needle),
      );
    }
    if (mode === "safety") {
      list = [...list].sort((a, b) => Number(b.safety_stock || 0) - Number(a.safety_stock || 0));
    }
    return list;
  }, [rows, klass, kw, mode]);
  const PAGE_SIZE = 100;
  const maxPage = Math.max(0, Math.ceil(filtered.length / PAGE_SIZE) - 1);
  const currentPage = Math.min(page, maxPage);
  const pageRows = filtered.slice(currentPage * PAGE_SIZE, (currentPage + 1) * PAGE_SIZE);

  if (meta.isLoading) return <Loading text="正在加载预测参数" />;
  if (meta.error) return <Empty title="预测参数加载失败" hint={errText(meta.error)} />;

  const total = rows.reduce((sum: number, row: any) => sum + Number(row.qty || 0), 0);
  const ss = rows.reduce((sum: number, row: any) => sum + Number(row.safety_stock || 0), 0);
  const target = rows.reduce((sum: number, row: any) => sum + Number(row.target_stock || 0), 0);
  const wapeRows = rows.filter((row: any) => row.wape != null);
  const avgWape = wapeRows.length
    ? wapeRows.reduce((sum: number, row: any) => sum + Number(row.wape || 0), 0) / wapeRows.length
    : null;
  const copies = TITLES[mode];

  return (
    <>
      <PageHead title={copies.title} sub={copies.sub}>
        <button
          className="btn primary"
          disabled={run.isPending || !hasPerm(me, "action.plan.forecast")}
          onClick={() => run.mutate()}
        >
          {run.isPending ? "计算中…" : mode === "safety" ? "重算安全库存" : "生成预测"}
        </button>
      </PageHead>

      <Panel>
        <div className="form-row">
          <label>计划期</label>
          <input value={period} onChange={(event) => { setPeriod(event.target.value); setPage(0); }} placeholder="2026-12" />
          <label style={{ marginLeft: 12 }}>分仓</label>
          <select value={warehouse} onChange={(event) => { setWarehouse(event.target.value); setPage(0); }}>
            {(meta.data?.warehouses || []).filter((wh: any) => wh.kind === "branch").map((wh: any) => (
              <option key={wh.code} value={wh.code}>{wh.name}</option>
            ))}
          </select>
          <label style={{ marginLeft: 12 }}>分类</label>
          <select value={klass} onChange={(event) => { setKlass(event.target.value); setPage(0); }}>
            <option value="">全部分类</option>
            {CLASS_ORDER.map((name) => (
              <option key={name} value={name}>{name}（{classCounts[name] || 0}）</option>
            ))}
          </select>
          <label style={{ marginLeft: 12 }}>搜索</label>
          <input
            value={kw}
            onChange={(event) => { setKw(event.target.value); setPage(0); }}
            placeholder="零件编码 / 名称"
          />
          <button className="btn" onClick={() => void forecast.refetch()} style={{ marginLeft: 12 }}>刷新</button>
        </div>
      </Panel>

      {mode === "safety" ? (
        <KpiBand cols={4}>
          <Kpi label="安全库存合计" value={num(ss)} sub="件" />
          <Kpi label="目标库存合计" value={num(target)} sub="件" />
          <Kpi label="有预测零件" value={num(rows.length)} sub="参与安全库存计算" />
          <Kpi label="平均回测 WAPE" value={avgWape == null ? "—" : pct(avgWape, 1)} sub="越低越好" />
        </KpiBand>
      ) : mode === "forecast" ? (
        <KpiBand cols={4}>
          <Kpi label="预测零件" value={num(rows.length)} sub="有预测结果的零件" />
          <Kpi label="预测月需求" value={num(total)} sub="件/月" />
          <Kpi label="平均回测 WAPE" value={avgWape == null ? "—" : pct(avgWape, 1)} sub="越低越好" />
          <Kpi label="安全库存合计" value={num(ss)} sub="件（供参考）" />
        </KpiBand>
      ) : (
        <KpiBand cols={5}>
          <Kpi label="预测零件" value={num(rows.length)} sub="有预测结果的零件" />
          <Kpi label="预测月需求" value={num(total)} sub="件/月" />
          <Kpi label="安全库存合计" value={num(ss)} sub="件" />
          <Kpi label="目标库存合计" value={num(target)} sub="件" />
          <Kpi label="平均回测 WAPE" value={avgWape == null ? "—" : pct(avgWape, 1)} sub="越低越好" />
        </KpiBand>
      )}

      <Panel title="分类分布" sub="ADI/CV² 四分类；点击可筛选明细">
        <div className="plan-chips">
          {CLASS_ORDER.map((name) => {
            const count = classCounts[name] || 0;
            const active = klass === name;
            return (
              <button
                key={name}
                type="button"
                className={`btn btn-sm${active ? " primary" : ""}`}
                onClick={() => { setKlass(active ? "" : name); setPage(0); }}
              >
                {name} {num(count)}
              </button>
            );
          })}
          {klass && (
            <button type="button" className="btn btn-sm" onClick={() => { setKlass(""); setPage(0); }}>清除筛选</button>
          )}
        </div>
      </Panel>

      <Panel title={mode === "safety" ? "安全库存明细" : "预测明细"} sub={`${period} / ${warehouse} / 共 ${num(rows.length)} 个零件`} flush>
        {forecast.isLoading ? (
          <Loading text="正在加载预测" />
        ) : forecast.error ? (
          <Empty title="预测加载失败" hint={errText(forecast.error)} />
        ) : rows.length === 0 ? (
          <Empty title="还没有预测" hint="选择计划期与分仓后点“生成预测”；需要先导入历史订单池。" />
        ) : (
          <div className="tbl-wrap plan-scroll">
            <table className="tbl plan-table">
              <thead>
                <tr>
                  <th>零件编码</th>
                  <th>零件名称</th>
                  <th>分类</th>
                  <th>方法</th>
                  <th className="num">预测月需求</th>
                  <th className="num">安全库存</th>
                  <th className="num">目标库存</th>
                  <th className="num">回测 WAPE</th>
                  <th>来源</th>
                </tr>
              </thead>
              <tbody>
                {pageRows.map((row: any) => (
                  <tr key={row.part_code}>
                    <td className="mono">{row.part_code}</td>
                    <td>{row.part_name || "—"}</td>
                    <td>{row.demand_class || "—"}</td>
                    <td>{METHODS[row.method] || row.method || "—"}</td>
                    <td className="num">{num(row.qty)}</td>
                    <td className="num">{num(row.safety_stock)}</td>
                    <td className="num">{num(row.target_stock)}</td>
                    <td className="num">{row.wape == null ? "—" : pct(row.wape, 1)}</td>
                    <td>{row.source || "stat"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {filtered.length > PAGE_SIZE && (
              <div className="plan-pager">
                <button className="btn btn-sm" disabled={currentPage <= 0} onClick={() => setPage(currentPage - 1)}>上一页</button>
                <span className="muted">第 {currentPage + 1} / {maxPage + 1} 页，共 {num(filtered.length)} 行</span>
                <button className="btn btn-sm" disabled={currentPage >= maxPage} onClick={() => setPage(currentPage + 1)}>下一页</button>
              </div>
            )}
            {filtered.length === 0 && <p className="muted" style={{ padding: 12 }}>没有匹配的零件。</p>}
          </div>
        )}
      </Panel>

      <Panel title="最近回测" sub="按仓库最近 50 条" flush>
        {(backtest.data?.rows || []).length === 0 ? (
          <Empty title="还没有回测记录" hint="生成预测时会同时写入滚动回测结果。" />
        ) : (
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th>计划期</th>
                  <th>分仓</th>
                  <th>方法</th>
                  <th className="num">WAPE</th>
                  <th className="num">偏差</th>
                  <th className="num">MAE</th>
                  <th>时间</th>
                </tr>
              </thead>
              <tbody>
                {(backtest.data?.rows || []).map((row: any) => (
                  <tr key={row.id}>
                    <td>{row.period}</td>
                    <td>{row.warehouse}</td>
                    <td>{METHODS[row.method] || row.method}</td>
                    <td className="num">{row.wape == null ? "—" : pct(row.wape, 1)}</td>
                    <td className="num">{row.bias == null ? "—" : pct(row.bias, 1)}</td>
                    <td className="num">{num(row.mae)}</td>
                    <td className="muted">{row.created_at}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
    </>
  );
}
