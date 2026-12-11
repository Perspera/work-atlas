import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";

import { Empty, Loading, PageHead, Panel, Seg } from "../../components/ui";
import { api, download } from "../../lib/api";
import { num } from "../../lib/format";
import { hasPerm, useApp } from "../../lib/store";
import { errText } from "./shared";

const PAGE_SIZE = 100;

const SOURCE_REASON: Record<string, string> = {
  supply: "供应覆盖",
  price: "缺批售价",
  stock: "库存已覆盖",
};

function sourceReason(sources: string): { label: string; unmapped: boolean } {
  const raw = (sources || "").trim();
  if (!raw) return { label: "—", unmapped: false };
  const tokens = raw.split(",").map((token) => token.trim()).filter(Boolean);
  const labels = tokens.map((token) => SOURCE_REASON[token]);
  if (labels.every(Boolean)) return { label: labels.join("、"), unmapped: false };
  return { label: `其他（原值 ${raw}）`, unmapped: true };
}

function sourceLabel(row: any): string {
  if (row.source === "manual" || row.manual) return "手工";
  if (row.source === "hidden") return "已排除";
  return "自动";
}

export default function NoTransferPage() {
  const toast = useApp((state) => state.toast);
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const [q, setQ] = useState("");
  const [source, setSource] = useState("all");
  const [page, setPage] = useState(1);
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const [reason, setReason] = useState("");
  const [undoList, setUndoList] = useState<string[]>([]);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const undoTimer = useRef<number | null>(null);
  const canManage = hasPerm(me, "action.plan.no_transfer");

  const list = useQuery({
    queryKey: ["plan", "no-transfer", q, source, page],
    queryFn: () =>
      api<any>("/api/plan/no-transfer", {
        query: { q, source, page, page_size: PAGE_SIZE },
      }),
  });

  const refreshList = () => void queryClient.invalidateQueries({ queryKey: ["plan"] });

  const showUndo = (codes: string[]) => {
    setUndoList(codes);
    if (undoTimer.current) window.clearTimeout(undoTimer.current);
    undoTimer.current = window.setTimeout(() => setUndoList([]), 5000);
  };
  const clearUndo = () => {
    if (undoTimer.current) window.clearTimeout(undoTimer.current);
    setUndoList([]);
  };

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
    onSuccess: (data, partCode) => {
      if (data?.mode === "suppressed") {
        toast("已排除自动项，重建派生清单不会恢复");
      } else {
        showUndo([partCode]);
        toast("已删除（软删），可撤销");
      }
      refreshList();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const batchRemove = useMutation({
    mutationFn: async (codes: string[]) => {
      for (const partCode of codes) {
        await api<any>(`/api/plan/no-transfer/${encodeURIComponent(partCode)}`, { method: "DELETE" });
      }
    },
    onSuccess: (_data, codes) => {
      showUndo(codes);
      setSelected(new Set());
      toast(`已删除 ${codes.length} 条（软删），可撤销`);
      refreshList();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const restore = useMutation({
    mutationFn: (partCode: string) =>
      api<any>(`/api/plan/no-transfer/${encodeURIComponent(partCode)}/restore`, { method: "POST" }),
    onSuccess: (data) => {
      toast(data?.mode === "manual" ? "已恢复该手工项" : "已恢复该自动项");
      refreshList();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const batchRestore = useMutation({
    mutationFn: async (codes: string[]) => {
      for (const partCode of codes) {
        await api<any>(`/api/plan/no-transfer/${encodeURIComponent(partCode)}/restore`, { method: "POST" });
      }
    },
    onSuccess: () => {
      toast("已恢复");
      clearUndo();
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
  const total = Number(list.data?.total || 0);
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  const manualRows = rows.filter((row: any) => row.source === "manual" || row.manual);
  const allManualSelected =
    manualRows.length > 0 && manualRows.every((row: any) => selected.has(row.part_code));

  const changeSource = (key: string) => {
    setSource(key);
    setPage(1);
    setSelected(new Set());
  };

  const toggle = (partCode: string) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(partCode)) next.delete(partCode);
      else next.add(partCode);
      return next;
    });
  };

  const toggleAll = () => {
    if (allManualSelected) setSelected(new Set());
    else setSelected(new Set(manualRows.map((row: any) => row.part_code)));
  };

  const doBatchRemove = () => {
    const codes = Array.from(selected);
    if (!codes.length) return;
    if (!window.confirm(`删除 ${codes.length} 个手工项？这些零件将回到建议计算范围，删除后可在 5 秒内撤销。`)) return;
    batchRemove.mutate(codes);
  };

  return (
    <>
      <PageHead title="不做调拨清单" />
      <Panel
        title="清单明细"
        actions={
          <>
            <button
              className="btn"
              disabled={!canManage || refresh.isPending}
              title="按供应信息/价格销售状态重建自动条目；手工条目不受影响"
              onClick={() => refresh.mutate()}
            >
              {refresh.isPending ? "重建中…" : "重建派生清单"}
            </button>
            <button className="btn" onClick={() => download("/api/plan/no-transfer/export")}>
              导出 xlsx
            </button>
          </>
        }
      >
        <div className="plan-add-row">
          <input
            id="no-transfer-code"
            className="input"
            value={code}
            disabled={!canManage}
            onChange={(event) => setCode(event.target.value)}
            placeholder="零件编码"
          />
          <input
            className="input"
            value={name}
            disabled={!canManage}
            onChange={(event) => setName(event.target.value)}
            placeholder="零件名称（可选）"
          />
          <input
            className="input"
            value={reason}
            disabled={!canManage}
            onChange={(event) => setReason(event.target.value)}
            placeholder="原因（可选）"
          />
          <button
            className="btn btn-primary"
            disabled={!canManage || !code.trim() || add.isPending}
            onClick={() => add.mutate()}
          >
            {add.isPending ? "加入中…" : "加入清单"}
          </button>
        </div>

        {selected.size > 0 && (
          <div className="plan-batch-bar">
            <span>已选 {selected.size} 条手工项</span>
            <button className="btn small" disabled={!canManage || batchRemove.isPending} onClick={doBatchRemove}>
              {batchRemove.isPending ? "删除中…" : "批量删除"}
            </button>
            <button className="btn small" onClick={() => setSelected(new Set())}>
              取消选择
            </button>
          </div>
        )}

        {undoList.length > 0 && (
          <div className="plan-undo">
            <span>已删除 {undoList.length} 条（软删，可撤销）</span>
            <button
              className="btn small"
              disabled={!canManage || batchRestore.isPending}
              onClick={() => batchRestore.mutate(undoList)}
            >
              撤销
            </button>
            <button className="btn small" onClick={clearUndo}>
              忽略
            </button>
          </div>
        )}

        <div className="plan-linebar">
          <Seg
            items={[
              { key: "all", label: `全部 ${num(list.data?.all_count)}` },
              { key: "derived", label: `自动 ${num(list.data?.derived_count)}` },
              { key: "manual", label: `手工 ${num(list.data?.manual_count)}` },
              { key: "hidden", label: `已排除 ${num(list.data?.hidden_count)}` },
            ]}
            value={source}
            onChange={changeSource}
          />
          <input
            className="input"
            placeholder="搜索零件编码 / 名称"
            value={q}
            onChange={(event) => {
              setQ(event.target.value);
              setPage(1);
              setSelected(new Set());
            }}
          />
          <span className="muted">共 {num(total)} 条</span>
        </div>

        <div className="tbl-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th className="tbl-check">
                  <input
                    type="checkbox"
                    checked={allManualSelected}
                    disabled={!canManage || manualRows.length === 0}
                    onChange={toggleAll}
                    aria-label="全选手工项"
                  />
                </th>
                <th>零件编码</th>
                <th>零件名称</th>
                <th>来源</th>
                <th>原因 / 来源明细</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row: any) => {
                const isManual = row.source === "manual" || row.manual;
                const reasonInfo = row.source === "derived" ? sourceReason(row.sources) : null;
                return (
                  <tr key={`${row.source}-${row.part_code}`}>
                    <td className="tbl-check">
                      {isManual ? (
                        <input
                          type="checkbox"
                          checked={selected.has(row.part_code)}
                          disabled={!canManage}
                          onChange={() => toggle(row.part_code)}
                          aria-label={`选择 ${row.part_code}`}
                        />
                      ) : null}
                    </td>
                    <td className="mono">{row.part_code}</td>
                    <td>{row.part_name || "—"}</td>
                    <td>
                      <span className={`badge ${isManual ? "warn" : "muted"}`}>{sourceLabel(row)}</span>
                    </td>
                    <td title={reasonInfo?.unmapped ? row.sources : undefined}>
                      {reasonInfo ? reasonInfo.label : row.reason || "—"}
                    </td>
                    <td>
                      {row.source === "hidden" ? (
                        <button
                          className="btn small"
                          disabled={!canManage || restore.isPending}
                          onClick={() => restore.mutate(row.part_code)}
                        >
                          恢复
                        </button>
                      ) : isManual ? (
                        <button
                          className="btn small"
                          disabled={!canManage || remove.isPending}
                          onClick={() => {
                            if (!window.confirm(`删除手工项 ${row.part_code}？该零件将回到建议计算范围，删除后可在 5 秒内撤销。`)) return;
                            remove.mutate(row.part_code);
                          }}
                        >
                          删除
                        </button>
                      ) : (
                        <button
                          className="btn small"
                          disabled={!canManage || remove.isPending}
                          onClick={() => {
                            if (!window.confirm(`将 ${row.part_code} 从自动清单排除？重建派生清单不会恢复，可在“已排除”里恢复。`)) return;
                            remove.mutate(row.part_code);
                          }}
                        >
                          本次排除
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
              {rows.length === 0 && (
                <tr>
                  <td colSpan={6}>
                    <Empty
                      title="本批没有排除项"
                      hint={
                        source === "hidden"
                          ? "没有已排除的零件。"
                          : "在计划明细里对零件执行「本次排除」后会出现在这里。"
                      }
                      action={<Link className="btn" to="/plan">去明细里排除零件</Link>}
                    />
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>

        <div className="plan-pager">
          <span className="muted">
            第 {num(page)} / {num(pages)} 页，共 {num(total)} 条
          </span>
          <button className="btn" disabled={page <= 1} onClick={() => setPage(page - 1)}>
            上一页
          </button>
          <button className="btn" disabled={page >= pages} onClick={() => setPage(page + 1)}>
            下一页
          </button>
        </div>
      </Panel>
    </>
  );
}
