import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Empty, Loading, Panel } from "../../components/ui";
import { api, download } from "../../lib/api";
import { num } from "../../lib/format";
import { hasPerm, useApp } from "../../lib/store";
import { errText } from "./shared";

export default function NoTransferPage() {
  const toast = useApp((state) => state.toast);
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const [q, setQ] = useState("");
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const [reason, setReason] = useState("");
  const canManage = hasPerm(me, "action.plan.no_transfer");

  const list = useQuery({
    queryKey: ["plan", "no-transfer", q],
    queryFn: () => api<any>("/api/plan/no-transfer", { query: { q } }),
  });

  const refreshList = () => void queryClient.invalidateQueries({ queryKey: ["plan"] });
  const add = useMutation({
    mutationFn: () =>
      api<any>("/api/plan/no-transfer", {
        method: "POST",
        body: { part_code: code, part_name: name, reason },
      }),
    onSuccess: () => {
      toast("已加入手工不做调拨清单");
      setCode("");
      setName("");
      setReason("");
      refreshList();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const remove = useMutation({
    mutationFn: (partCode: string) =>
      api<any>(`/api/plan/no-transfer/${encodeURIComponent(partCode)}`, { method: "DELETE" }),
    onSuccess: () => {
      toast("已移出手工清单");
      refreshList();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const refresh = useMutation({
    mutationFn: () => api<any>("/api/plan/no-transfer/refresh", { method: "POST" }),
    onSuccess: (data) => {
      toast(`派生清单已重建（${num(data.total)} 条）`);
      refreshList();
    },
    onError: (error) => toast(errText(error), "err"),
  });

  if (list.isLoading) return <Loading text="正在加载不做调拨清单" />;
  if (list.error) return <Empty title="不做调拨清单加载失败" hint={errText(list.error)} />;
  const rows = list.data?.rows || [];

  return (
    <div className="plan-two-col">
      <Panel
        title="手工增加"
        sub="只会加入手工清单；自动派生项由供应信息（状态≠停用）和价格表（销售状态=否/空）决定。"
      >
        <div className="form-row">
          <label>零件编码</label>
          <input
            className="input"
            value={code}
            disabled={!canManage}
            onChange={(event) => setCode(event.target.value)}
            placeholder="例如 DG81130215000"
          />
        </div>
        <div className="form-row">
          <label>零件名称</label>
          <input
            className="input"
            value={name}
            disabled={!canManage}
            onChange={(event) => setName(event.target.value)}
            placeholder="可选"
          />
        </div>
        <div className="form-row">
          <label>原因</label>
          <input
            className="input"
            value={reason}
            disabled={!canManage}
            onChange={(event) => setReason(event.target.value)}
            placeholder="可选"
          />
        </div>
        <div className="plan-form-actions">
          <button
            className="btn primary"
            disabled={!canManage || !code.trim() || add.isPending}
            onClick={() => add.mutate()}
          >
            {add.isPending ? "加入中…" : "加入清单"}
          </button>
        </div>
      </Panel>

      <Panel
        title={`清单明细（${num(rows.length)}）`}
        sub={`手工 ${num(list.data?.manual_count)} 条 · 自动派生 ${num(list.data?.derived_count)} 条`}
        actions={
          <>
            <button className="btn" disabled={!canManage || refresh.isPending} onClick={() => refresh.mutate()}>
              {refresh.isPending ? "重建中…" : "重建派生清单"}
            </button>
            <button className="btn" onClick={() => download("/api/plan/no-transfer/export")}>
              导出 xlsx
            </button>
          </>
        }
      >
        <div className="plan-linebar">
          <input
            className="input"
            placeholder="搜索零件编码 / 名称"
            value={q}
            onChange={(event) => setQ(event.target.value)}
          />
        </div>
        <div className="tbl-wrap plan-scroll">
          <table className="tbl">
            <thead>
              <tr>
                <th>零件编码</th>
                <th>零件名称</th>
                <th>来源</th>
                <th>原因</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row: any) => (
                <tr key={row.part_code}>
                  <td className="mono">{row.part_code}</td>
                  <td>{row.part_name || "—"}</td>
                  <td>
                    <span className={`badge ${row.manual ? "warn" : "muted"}`}>
                      {row.manual ? "手工" : row.sources || "自动"}
                    </span>
                  </td>
                  <td>{row.reason || "—"}</td>
                  <td>
                    {row.manual ? (
                      <button
                        className="btn small"
                        disabled={!canManage || remove.isPending}
                        onClick={() => remove.mutate(row.part_code)}
                      >
                        移出
                      </button>
                    ) : (
                      <span className="muted">自动</span>
                    )}
                  </td>
                </tr>
              ))}
              {rows.length === 0 && (
                <tr>
                  <td colSpan={5}>
                    <Empty title="清单为空" hint="可手工加入，或等待供应信息/价格派生。" />
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </Panel>
    </div>
  );
}
