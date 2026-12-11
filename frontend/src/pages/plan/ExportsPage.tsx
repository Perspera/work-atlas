import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";

import { Empty, Loading, PageHead, Panel } from "../../components/ui";
import { api, downloadResult } from "../../lib/api";
import { num } from "../../lib/format";
import { useApp } from "../../lib/store";

const SCOPE_LABEL: Record<string, string> = {
  all: "全部行",
  suggest: "仅建议行",
  adjusted: "仅已调整",
};

export default function ExportsPage() {
  const { runId } = useParams();
  const id = Number(runId);
  const toast = useApp((state) => state.toast);
  const [busy, setBusy] = useState<string | null>(null);

  const run = useQuery({
    queryKey: ["plan", "run", id],
    queryFn: () => api<any>(`/api/plan/runs/${id}`),
  });
  const exports = useQuery({
    queryKey: ["plan", "run-exports", id],
    queryFn: () => api<any>(`/api/plan/runs/${id}/exports`),
  });

  if (run.isLoading) return <Loading text="正在加载导出记录" />;
  if (run.error) return <Empty title="批次加载失败" />;
  const rows = exports.data?.rows || [];

  const reexport = async (row: any) => {
    setBusy(String(row.id));
    const result = await downloadResult(`/api/plan/runs/${id}/export`, {
      scope: row.scope,
      fmt: row.fmt,
    });
    setBusy(null);
    if (!result.ok) toast(result.message, "err");
    else toast("已重新导出");
  };

  return (
    <div className="page">
      <PageHead title="导出中心" sub={run.data?.period ? `批次 ${run.data.period}` : undefined}>
        <Link className="btn" to={`/plan/runs/${id}`}>返回批次</Link>
      </PageHead>
      <Panel>
        {rows.length ? (
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>导出人</th>
                  <th>范围</th>
                  <th className="num">行数</th>
                  <th>文件名</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row: any) => (
                  <tr key={row.id}>
                    <td className="muted">{row.created_at || "—"}</td>
                    <td>{row.exported_by_name || "—"}</td>
                    <td>{SCOPE_LABEL[row.scope] || row.scope || "—"}</td>
                    <td className="num">{num(row.line_count)}</td>
                    <td className="mono">{row.filename || "—"}</td>
                    <td>
                      <button
                        className="btn small"
                        disabled={busy === String(row.id)}
                        onClick={() => void reexport(row)}
                      >
                        {busy === String(row.id) ? "导出中…" : "重新导出"}
                      </button>{" "}
                      <Link className="btn small" to={`/plan/runs/${id}`}>
                        查看批次
                      </Link>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <Empty title="还没有导出记录" hint="在计划详情页导出后，这里会留下记录。" />
        )}
      </Panel>
    </div>
  );
}
