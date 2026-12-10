import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";

import { Badge, Empty, Kpi, KpiBand, Loading, PageHead, Panel } from "../../../components/ui";
import { api } from "../../../lib/api";
import { num, pct } from "../../../lib/format";
import { hasPerm, useApp } from "../../../lib/store";
import { errText } from "../shared";

/** 后端 forecast.METHODS 的展示名，与 plan_backtest.method / forecast.method 的取值一一对应。 */
const METHOD_LABELS: Record<string, string> = {
  ses: "SES 一次指数平滑",
  holt: "Holt 趋势",
  winters: "Holt-Winters 季节",
  croston: "Croston 间歇",
  sba: "SBA 间歇",
  tsb: "TSB 间歇",
  weighted: "6 月加权平均",
};

const CLASS_ORDER = ["平滑", "波动", "间歇", "块状", "无历史"];

const SORTS: { key: "ss" | "target" | "qty"; label: string; field: string }[] = [
  { key: "ss", label: "安全库存 ↓", field: "safety_stock" },
  { key: "target", label: "目标库存 ↓", field: "target_stock" },
  { key: "qty", label: "预测需求 ↓", field: "qty" },
];

const PAGE_SIZE = 100;
/** 高误差阈值：WAPE 超过 50% 的零件。" */
const HIGH_WAPE = 0.5;

function methodLabel(method: string | undefined) {
  if (!method) return "—";
  return METHOD_LABELS[method] || method;
}

export default function ForecastPage() {
  const toast = useApp((state) => state.toast);
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const now = new Date();
  const [period, setPeriod] = useState(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`);
  const [warehouse, setWarehouse] = useState("华南分仓");
  const [klass, setKlass] = useState("");
  const [kw, setKw] = useState("");
  const [sort, setSort] = useState<"ss" | "target" | "qty">("ss");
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
  const params = useQuery<{ warehouse: string; values: Record<string, string>; sources?: Record<string, string> }>({
    queryKey: ["plan", "params", warehouse],
    queryFn: () => api(`/api/plan/params?warehouse=${encodeURIComponent(warehouse)}`),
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

  const rows = (forecast.data?.rows || []) as any[];
  const classCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const row of rows) {
      const key = row.demand_class || "无历史";
      counts[key] = (counts[key] || 0) + 1;
    }
    return counts;
  }, [rows]);
  const methodCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const row of rows) {
      const key = row.method || "unknown";
      counts[key] = (counts[key] || 0) + 1;
    }
    return Object.entries(counts)
      .map(([key, count]) => ({ key, count }))
      .sort((a, b) => {
        const ai = Object.keys(METHOD_LABELS).indexOf(a.key);
        const bi = Object.keys(METHOD_LABELS).indexOf(b.key);
        if (ai !== bi) return (ai < 0 ? 99 : ai) - (bi < 0 ? 99 : bi);
        return b.count - a.count;
      });
  }, [rows]);
  const wapeRows = rows.filter((row) => row.wape != null);
  const highWape = wapeRows.filter((row) => Number(row.wape) > HIGH_WAPE).length;
  const highPct = wapeRows.length ? highWape / wapeRows.length : 0;
  const avgWape = wapeRows.length
    ? wapeRows.reduce((sum, row) => sum + Number(row.wape || 0), 0) / wapeRows.length
    : null;
  const latestBacktest = (backtest.data?.rows || [])[0] as any | undefined;

  const filtered = useMemo(() => {
    let list = rows;
    if (klass) list = list.filter((row) => (row.demand_class || "无历史") === klass);
    if (kw.trim()) {
      const needle = kw.trim().toLowerCase();
      list = list.filter((row) =>
        String(row.part_code || "").toLowerCase().includes(needle)
        || String(row.part_name || "").toLowerCase().includes(needle),
      );
    }
    const field = SORTS.find((item) => item.key === sort)?.field || "safety_stock";
    return [...list].sort((a, b) => Number(b[field] || 0) - Number(a[field] || 0));
  }, [rows, klass, kw, sort]);
  const maxPage = Math.max(0, Math.ceil(filtered.length / PAGE_SIZE) - 1);
  const currentPage = Math.min(page, maxPage);
  const pageRows = filtered.slice(currentPage * PAGE_SIZE, (currentPage + 1) * PAGE_SIZE);

  if (meta.isLoading) return <Loading text="正在加载预测参数" />;
  if (meta.error) return <Empty title="预测参数加载失败" hint={errText(meta.error)} />;

  const total = rows.reduce((sum: number, row: any) => sum + Number(row.qty || 0), 0);
  const ss = rows.reduce((sum: number, row: any) => sum + Number(row.safety_stock || 0), 0);
  const target = rows.reduce((sum: number, row: any) => sum + Number(row.target_stock || 0), 0);
  const boundMethod = params.data?.values?.forecast_method || "";
  const isBound = params.data?.sources?.forecast_method === "warehouse";
  const activeFilters = Boolean(klass || kw.trim());

  const resetFilters = () => {
    setKlass("");
    setKw("");
    setSort("ss");
    setPage(0);
  };

  return (
    <>
      <PageHead
        title="预测与安全库存"
        sub="按 ADI/CV² 分类选择统计方法并滚动回测；同时给出预测月需求、安全库存与目标库存。"
      >
        <button
          className="btn"
          disabled={forecast.isFetching}
          onClick={() => {
            void forecast.refetch();
            void backtest.refetch();
          }}
        >
          刷新
        </button>
        <button
          className="btn btn-primary"
          disabled={run.isPending || !hasPerm(me, "action.plan.run")}
          onClick={() => run.mutate()}
        >
          {run.isPending ? "计算中…" : "生成预测与安全库存"}
        </button>
      </PageHead>

      {!params.isLoading && (
        <div className={`plan-binding${isBound ? "" : " unbound"}`}>
          {isBound ? (
            <>
              <span className="muted">预测绑定：</span>
              <strong>{methodLabel(boundMethod)}</strong>
              <span className="muted"> · V1.5 · {warehouse}（单仓）</span>
              <Link to="/plan/params" className="plan-hint">去绑定 / 重新绑定 →</Link>
            </>
          ) : (
            <>
              <span className="muted">未绑定预测模型，本批将回退全局。</span>
              <Link to="/plan/params" className="plan-hint">去绑定 →</Link>
            </>
          )}
        </div>
      )}

      <Panel>
        <div className="plan-toolbar" style={{ marginBottom: 10 }}>
          <div className="plan-toolbar-actions">
            <label className="plan-field">
              <span>计划期</span>
              <input value={period} onChange={(event) => { setPeriod(event.target.value); setPage(0); }} placeholder="2026-12" />
            </label>
            <label className="plan-field">
              <span>分仓</span>
              <select value={warehouse} onChange={(event) => { setWarehouse(event.target.value); setPage(0); }}>
                {(meta.data?.warehouses || []).filter((wh: any) => wh.kind === "branch").map((wh: any) => (
                  <option key={wh.code} value={wh.code}>{wh.name}</option>
                ))}
              </select>
            </label>
            <label className="plan-field">
              <span>排序</span>
              <select value={sort} onChange={(event) => { setSort(event.target.value as "ss" | "target" | "qty"); setPage(0); }}>
                {SORTS.map((item) => (
                  <option key={item.key} value={item.key}>{item.label}</option>
                ))}
              </select>
            </label>
            <button className="btn btn-sm" onClick={resetFilters} disabled={!activeFilters && sort === "ss"}>重置</button>
          </div>
          <span className="muted">共 {num(filtered.length)} 个零件</span>
        </div>
        <div className="plan-chips" style={{ margin: "4px 0 0" }}>
          <button
            type="button"
            className={`btn btn-sm${klass === "" ? " primary" : ""}`}
            onClick={() => { setKlass(""); setPage(0); }}
          >
            全部分类 {num(rows.length)}
          </button>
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
          <div className="plan-toolbar-actions" style={{ marginLeft: "auto" }}>
            <input
              className="input"
              value={kw}
              onChange={(event) => { setKw(event.target.value); setPage(0); }}
              placeholder="搜索零件编码 / 名称"
              aria-label="搜索零件编码或名称"
            />
          </div>
        </div>
      </Panel>

      <KpiBand cols={5}>
        <Kpi label="预测零件" value={num(rows.length)} sub="有预测结果的零件" />
        <Kpi label="预测月需求" value={num(total)} sub="件/月" />
        <Kpi label="安全库存合计" value={num(ss)} sub="件" />
        <Kpi label="目标库存合计" value={num(target)} sub="件" />
        <Kpi
          label="高误差零件"
          value={num(highWape)}
          sub={`WAPE > 50% · 占 ${pct(highPct, 1)}`}
          warn={highPct > 0.3}
        />
      </KpiBand>

      <div className="plan-detail-cols">
        <Panel
          title="预测与安全库存明细"
          sub={`${period} / ${warehouse} / 共 ${num(filtered.length)} 个零件`}
          flush
        >
          {forecast.isLoading ? (
            <Loading text="正在加载预测" />
          ) : forecast.error ? (
            <Empty title="预测加载失败" hint={errText(forecast.error)} />
          ) : rows.length === 0 ? (
            <Empty
              title="还没有预测"
              hint="选择计划期与分仓后点“生成预测与安全库存”；需要先导入历史订单池。"
              action={hasPerm(me, "action.plan.run") ? (
                <button className="btn btn-primary" disabled={run.isPending} onClick={() => run.mutate()}>
                  {run.isPending ? "计算中…" : "生成预测"}
                </button>
              ) : undefined}
            />
          ) : (
            <div className="tbl-wrap plan-scroll">
              <table className="tbl plan-forecast">
                <colgroup>
                  <col style={{ width: 108 }} />
                  <col />
                  <col style={{ width: 54 }} />
                  <col style={{ width: 102 }} />
                  <col style={{ width: 80 }} />
                  <col style={{ width: 74 }} />
                  <col style={{ width: 74 }} />
                  <col style={{ width: 78 }} />
                  <col style={{ width: 72 }} />
                </colgroup>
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
                  {pageRows.map((row) => (
                    <tr key={row.part_code}>
                      <td className="mono">{row.part_code}</td>
                      <td className="ell" title={row.part_name || ""}><span>{row.part_name || "—"}</span></td>
                      <td>{row.demand_class || "—"}</td>
                      <td title={methodLabel(row.method)}>{methodLabel(row.method)}</td>
                      <td className="num">{num(row.qty)}</td>
                      <td className="num">{num(row.safety_stock)}</td>
                      <td className="num">{num(row.target_stock)}</td>
                      <td className="num">{row.wape == null ? "—" : pct(row.wape, 1)}</td>
                      <td>
                        {row.source === "stat"
                          ? <Badge kind="info">统计模型</Badge>
                          : <span className="muted">{row.source || "—"}</span>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {filtered.length > PAGE_SIZE && (
                <div className="plan-pager">
                  <button className="btn btn-sm" disabled={currentPage <= 0} onClick={() => setPage(currentPage - 1)}>上一页</button>
                  <span className="muted">
                    第 {currentPage * PAGE_SIZE + 1}–{Math.min(filtered.length, (currentPage + 1) * PAGE_SIZE)} 行 ·
                    共 {num(filtered.length)} 行 · 第 {currentPage + 1}/{maxPage + 1} 页
                  </span>
                  <button className="btn btn-sm" disabled={currentPage >= maxPage} onClick={() => setPage(currentPage + 1)}>下一页</button>
                </div>
              )}
              {filtered.length === 0 && <p className="muted" style={{ padding: 12 }}>没有匹配的零件。</p>}
            </div>
          )}
        </Panel>

        <aside className="plan-side">
          <Panel title="回测质量" sub="最近一次生成的滚动回测">
            <div className="plan-wape">{avgWape == null ? "—" : pct(avgWape, 1)}</div>
            <div className="muted" style={{ fontSize: 12 }}>平均回测 WAPE（越低越好）</div>
            <div className="progress" style={{ margin: "8px 0 10px" }}>
              <span style={{ width: `${avgWape == null ? 0 : Math.min(100, avgWape * 100).toFixed(1)}%` }} />
            </div>
            <div className="plan-stat-row">
              <span className="muted">高误差零件（WAPE &gt; 50%）</span>
              <span className="num">{num(highWape)}（{pct(highPct, 1)}）</span>
            </div>
            <div className="plan-stat-row">
              <span className="muted">有回测零件</span>
              <span className="num">{num(wapeRows.length)} / {num(rows.length)}</span>
            </div>
            <div className="plan-stat-row">
              <span className="muted">最近回测</span>
              <span className="num">
                {latestBacktest
                  ? `${latestBacktest.period} · ${methodLabel(latestBacktest.method)}`
                  : "—"}
              </span>
            </div>
            <p className="muted" style={{ margin: "10px 0 0", fontSize: 12 }}>
              生成时间 {latestBacktest?.created_at || "—"}。WAPE 偏高时，可到
              <Link to="/plan/params" style={{ marginLeft: 4 }}>参数</Link> 调整 forecast_method 或最小历史月数。
            </p>
          </Panel>

          <Panel title="方法分布" sub="按零件数统计" flush>
            {methodCounts.length === 0 ? (
              <Empty title="暂无预测数据" hint="生成预测后这里显示各方法的零件数。" />
            ) : (
              <div style={{ padding: "10px 14px" }}>
                {methodCounts.map(({ key, count }) => (
                  <div className="plan-method-row" key={key}>
                    <span className="muted" title={key}>{methodLabel(key)}</span>
                    <span className="num">{num(count)}</span>
                    <span className="plan-method-bar">
                      <i style={{ width: `${rows.length ? (count / rows.length) * 100 : 0}%` }} />
                    </span>
                  </div>
                ))}
              </div>
            )}
          </Panel>
        </aside>
      </div>
    </>
  );
}
