import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";

import { Empty, Kpi, KpiBand, Loading, PageHead, Panel } from "../../../components/ui";
import { api } from "../../../lib/api";
import { money, num } from "../../../lib/format";
import { errText, shortTime, statusBadge } from "../shared";

const BRANCHES = [
  "华南分仓", "华北分仓", "华东分仓", "华中分仓", "四川分仓",
  "云南分仓", "贵州分仓", "重庆分仓", "西北分仓", "新疆前置仓",
];
const DCS = ["电商总仓", "生态总仓", "生态空港仓"];

export default function NetworkPage() {
  const runs = useQuery({
    queryKey: ["plan", "runs", "v2.0"],
    queryFn: () => api<any>("/api/plan/runs?version=v2.0&limit=20"),
  });
  if (runs.isLoading) return <Loading text="正在加载多仓计划" />;
  if (runs.error) return <Empty title="多仓计划加载失败" hint={errText(runs.error)} />;
  const rows = runs.data?.rows || [];
  const latest = rows.find((row: any) => row.status === "ready") || rows[0];
  const summary = latest?.summary || {};

  return (
    <>
      <PageHead title="网络总览" sub="3 个总仓 → 10 个分仓，按覆盖率优先级分配；不做分仓间调拨，不回写 PMS/ERP。" />
      <KpiBand cols={4}>
        <Kpi label="最新批次" value={latest ? `${latest.period}` : "—"} sub={latest ? `${latest.warehouse} · ${latest.status}` : "还没有 V2.0 批次"} />
        <Kpi label="分仓行数" value={num(summary.lines || latest?.counts?.lines)} sub="每仓每零件一行" />
        <Kpi label="建议零件" value={num(latest?.counts?.suggest_parts)} sub={`${num(latest?.counts?.suggest_qty)} 件`} />
        <Kpi label="金额" value={money(latest?.counts?.amount_wan)} sub="万元" />
      </KpiBand>

      <Panel title="网络范围" sub="分仓与总仓">
        <div className="plan-two-col">
          <div>
            <h4>分仓（10）</h4>
            <div className="plan-chips">
              {BRANCHES.map((name) => <span key={name} className="badge">{name}</span>)}
            </div>
          </div>
          <div>
            <h4>总仓（3）</h4>
            <div className="plan-chips">
              {DCS.map((name) => <span key={name} className="badge">{name}</span>)}
            </div>
          </div>
        </div>
        <p className="muted">
          分配规则：先算每个分仓的缺口与目标库存，按覆盖率（现有库存+在途）/目标库存升序；总仓可分配量先扣除 {num((summary.dc_reserve_ratio ?? 0.1) * 100)}% 留存，包装取整后顺延。
        </p>
      </Panel>

      <Panel title="最近 V2.0 批次" flush>
        {rows.length === 0 ? (
          <Empty
            title="还没有 V2.0 批次"
            hint="到“多仓计划”新建 2026-12 全部分仓批次，再回详情计算。"
            action={<Link className="btn" to="/plan/v2/runs">去新建</Link>}
          />
        ) : (
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th>计划期</th>
                  <th>状态</th>
                  <th className="num">建议零件</th>
                  <th className="num">建议数量</th>
                  <th className="num">金额（万元）</th>
                  <th>创建时间</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {rows.map((row: any) => (
                  <tr key={row.id}>
                    <td>{row.period}</td>
                    <td>{statusBadge(row.status)}</td>
                    <td className="num">{num(row.counts?.suggest_parts)}</td>
                    <td className="num">{num(row.counts?.suggest_qty)}</td>
                    <td className="num">{money(row.counts?.amount_wan)}</td>
                    <td className="muted">{shortTime(row.created_at)}</td>
                    <td><Link to={`/plan/runs/${row.id}`}>查看</Link></td>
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
