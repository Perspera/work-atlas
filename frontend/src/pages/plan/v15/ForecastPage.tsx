import { useState } from "react";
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

export default function ForecastPage() {
  const toast = useApp((state) => state.toast);
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const now = new Date();
  const [period, setPeriod] = useState(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`);
  const [warehouse, setWarehouse] = useState("华南分仓");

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
      toast("需求预测已生成");
      void queryClient.invalidateQueries({ queryKey: ["plan", "forecast"] });
      void queryClient.invalidateQueries({ queryKey: ["plan", "backtest"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });

  if (meta.isLoading) return <Loading text="正在加载预测参数" />;
  if (meta.error) return <Empty title="预测参数加载失败" hint={errText(meta.error)} />;
  const rows = forecast.data?.rows || [];
  const total = rows.reduce((sum: number, row: any) => sum + Number(row.qty || 0), 0);
  const ss = rows.reduce((sum: number, row: any) => sum + Number(row.safety_stock || 0), 0);
  const wapeRows = rows.filter((row: any) => row.wape != null);
  const avgWape = wapeRows.length
    ? wapeRows.reduce((sum: number, row: any) => sum + Number(row.wape || 0), 0) / wapeRows.length
    : null;

  return (
    <>
      <PageHead title="需求预测与安全库存" sub="按 ADI/CV² 分类选择 SES/Holt/Winters/Croston/SBA/TSB，滚动回测选优；安全库存按服务水平与提前期计算。">
        <button
          className="btn primary"
          disabled={run.isPending || !hasPerm(me, "action.plan.forecast")}
          onClick={() => run.mutate()}
        >
          {run.isPending ? "预测中…" : "生成预测"}
        </button>
      </PageHead>

      <Panel>
        <div className="form-row">
          <label>计划期</label>
          <input value={period} onChange={(event) => setPeriod(event.target.value)} placeholder="2026-12" />
          <label style={{ marginLeft: 12 }}>分仓</label>
          <select value={warehouse} onChange={(event) => setWarehouse(event.target.value)}>
            {(meta.data?.warehouses || []).filter((wh: any) => wh.kind === "branch").map((wh: any) => (
              <option key={wh.code} value={wh.code}>{wh.name}</option>
            ))}
          </select>
          <button className="btn" onClick={() => void forecast.refetch()} style={{ marginLeft: 12 }}>刷新</button>
        </div>
      </Panel>

      <KpiBand cols={4}>
        <Kpi label="预测零件" value={num(rows.length)} sub="有预测结果的零件" />
        <Kpi label="预测月需求" value={num(total)} sub="件/月" />
        <Kpi label="安全库存合计" value={num(ss)} sub="件" />
        <Kpi label="平均回测 WAPE" value={avgWape == null ? "—" : pct(avgWape, 1)} sub="越低越好" />
      </KpiBand>

      <Panel title="预测明细" sub={`${period} / ${warehouse}`} flush>
        {forecast.isLoading ? (
          <Loading text="正在加载预测" />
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
                {rows.slice(0, 1000).map((row: any) => (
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
            {rows.length > 1000 && <p className="muted">仅显示前 1,000 行，共 {num(rows.length)} 行。</p>}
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
