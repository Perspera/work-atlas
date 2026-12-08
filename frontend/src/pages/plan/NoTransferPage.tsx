import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Empty, Loading, PageHead, Panel, Seg } from "../../components/ui";
import { api, download } from "../../lib/api";
import { num } from "../../lib/format";
import { hasPerm, useApp } from "../../lib/store";
import { errText } from "./shared";
import PlanTabs from "./PlanTabs";

const PAGE_SIZE = 100;

function sourceLabel(row: any) {
  if (row.source === "manual" || row.manual) return "手工";
  if (row.source === "hidden") return "已排除";
  return row.sources === "supply" ? "自动·供应" : row.sources === "price" ? "自动·价格" : "自动";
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
  const canManage = hasPerm(me, "action.plan.no_transfer");

  const list = useQuery({
    queryKey: ["plan", "no-transfer", q, source, page],
    queryFn: () =>
      api<any>("/api/plan/no-transfer", {
        query: { q, source, page, page_size: PAGE_SIZE },
      }),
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
    onSuccess: (data) => {
      toast(data?.mode === "suppressed" ? "已排除自动项，重建派生清单不会恢复" : "已移出手工清单");
      refreshList();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const restore = useMutation({
    mutationFn: (partCode: string) =>
      api<any>(`/api/plan/no-transfer/${encodeURIComponent(partCode)}/restore`, { method: "POST" }),
    onSuccess: () => {
      toast("已恢复该自动项");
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

  const changeSource = (key: string) => {
    setSource(key);
    setPage(1);
  };

  return (
    <>
      <PageHead
        title="不做调拨清单"
        sub="自动派生自供应信息/价格销售状态；手工条目可增删，自动条目可排除或恢复。"
      />
      <PlanTabs />
      <Panel
      title="清单明细"
      sub={`手工 ${num(list.data?.manual_count)} 条 · 自动派生 ${num(list.data?.derived_count)} 条 · 已排除 ${num(list.data?.hidden_count)} 条`}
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
      <div className="plan-add-row">
        <input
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
          }}
        />
        <span className="muted">共 {num(total)} 条</span>
      </div>

      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th>零件编码</th>
              <th>零件名称</th>
              <th>来源</th>
              <th>原因 / 来源明细</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row: any) => (
              <tr key={`${row.source}-${row.part_code}`}>
                <td className="mono">{row.part_code}</td>
                <td>{row.part_name || "—"}</td>
                <td>
                  <span className={`badge ${row.source === "manual" || row.manual ? "warn" : row.source === "hidden" ? "muted" : "muted"}`}>
                    {sourceLabel(row)}
                  </span>
                </td>
                <td>{row.reason || (row.source === "derived" ? row.sources || "—" : "—")}</td>
                <td>
                  {row.source === "hidden" ? (
                    <button
                      className="btn small"
                      disabled={!canManage || restore.isPending}
                      onClick={() => restore.mutate(row.part_code)}
                    >
                      恢复
                    </button>
                  ) : (
                    <button
                      className="btn small"
                      disabled={!canManage || remove.isPending}
                      onClick={() => {
                        if (row.source === "derived" && !window.confirm(`将 ${row.part_code} 从自动清单排除？重建派生清单不会恢复，可在“已排除”里恢复。`)) return;
                        remove.mutate(row.part_code);
                      }}
                    >
                      删除
                    </button>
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
