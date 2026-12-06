import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Badge, Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel, Seg } from "../components/ui";
import { api, download } from "../lib/api";
import { money, num } from "../lib/format";
import { hasPerm, useApp } from "../lib/store";

const STATUS: Record<string, { label: string; kind: string }> = {
  draft: { label: "草稿", kind: "info" },
  computing: { label: "计算中", kind: "warn" },
  ready: { label: "待审核", kind: "info" },
  reviewing: { label: "审核中", kind: "warn" },
  approved: { label: "已通过", kind: "ok" },
  published: { label: "已发布", kind: "ok" },
  archived: { label: "已归档", kind: "info" },
  failed: { label: "失败", kind: "danger" },
};

const KIND_LABEL: Record<string, string> = {
  asn: "ASN 在途",
  stock: "供应链库存",
  orders: "出库订单池",
  supply: "供应信息",
  price: "销售价格表",
  master: "备件主数据（可选）",
  substitution: "替换件管理（可选）",
};

const TABS = [
  { key: "lines", label: "建议明细" },
  { key: "quality", label: "数据质量" },
  { key: "overrides", label: "调整记录" },
  { key: "no-transfer", label: "不做调拨清单" },
  { key: "sources", label: "源文件" },
  { key: "params", label: "参数" },
] as const;

type TabKey = (typeof TABS)[number]["key"];

function statusBadge(status: string) {
  const item = STATUS[status] || { label: status, kind: "info" };
  return <Badge kind={item.kind}>{item.label}</Badge>;
}

function errText(error: unknown) {
  return error instanceof Error ? error.message : String(error);
}

export default function PlanPage() {
  const qc = useQueryClient();
  const toast = useApp((s) => s.toast);
  const me = useApp((s) => s.me);
  const [selected, setSelected] = useState<number | null>(null);
  const [view, setView] = useState<"runs" | "sources">("runs");
  const meta = useQuery({
    queryKey: ["plan", "meta"],
    queryFn: () => api<any>("/api/plan/meta"),
  });
  const runs = useQuery({
    queryKey: ["plan", "runs"],
    queryFn: () => api<any>("/api/plan/runs", { query: { limit: 100 } }),
    refetchInterval: (query) =>
      (query.state.data?.rows || []).some((row: any) => row.status === "computing") ? 3000 : false,
  });

  useEffect(() => {
    if (selected === null && runs.data?.rows?.length) setSelected(runs.data.rows[0].id);
  }, [runs.data, selected]);

  useEffect(() => {
    if (selected === null && runs.data && !runs.data.rows?.length) setView("sources");
  }, [runs.data, selected]);

  const run = useQuery({
    queryKey: ["plan", "run", selected],
    queryFn: () => api<any>(`/api/plan/runs/${selected}`),
    enabled: Boolean(selected),
    refetchInterval: (query) => (query.state.data?.status === "computing" ? 2500 : false),
  });

  if (meta.isLoading && runs.isLoading) return <Loading text="正在加载计划模块" />;

  return (
    <>
      <PageHead
        title="分仓调拨计划"
        sub="按库存、在途、订单池与历史销量生成建议调拨量；审核后可调整并发布。"
      >
        <Seg
          items={[
            { key: "runs", label: "计划批次" },
            { key: "sources", label: "数据源导入" },
          ]}
          value={view}
          onChange={setView}
        />
        <button className="btn" onClick={() => void qc.invalidateQueries({ queryKey: ["plan"] })}>
          刷新
        </button>
      </PageHead>

      {view === "sources" ? (
        <Panel
          title="数据源导入"
          sub="先上传 ASN、库存、订单池、供应信息、价格表；主数据/替换件可选。每次计算使用各类型最新文件。"
        >
          <SourcesTab meta={meta.data} />
        </Panel>
      ) : (
        <>
      {meta.data && (
        <KpiBand cols={4}>
          <Kpi label="计划期" value={run.data?.period || "—"} sub={run.data?.warehouse || "华南分仓"} />
          <Kpi label="状态" value={run.data ? statusBadge(run.data.status) : "—"} sub={run.data?.created_at || ""} />
          <Kpi
            label="建议量"
            value={run.data ? num(run.data.counts?.suggest_qty) : "—"}
            unit="件"
            sub={run.data ? `${num(run.data.counts?.suggest_parts)} 个零件` : ""}
          />
          <Kpi
            label="金额"
            value={run.data ? money(run.data.counts?.amount_wan) : "—"}
            unit="万元"
            sub={run.data ? `人工调整 ${num(run.data.counts?.overrides)} 行` : ""}
          />
        </KpiBand>
      )}

      {runs.isError && <Empty text={`计划列表加载失败：${errText(runs.error)}`} />}

      <div style={{ display: "grid", gridTemplateColumns: "minmax(320px, 420px) 1fr", gap: 14, alignItems: "start" }}>
        <Panel title="计划批次" sub={`共 ${runs.data?.total ?? 0} 个批次`} flush>
          <RunList
            rows={runs.data?.rows || []}
            selected={selected}
            onSelect={setSelected}
            onCreate={() => {
              setView("runs");
              void qc.invalidateQueries({ queryKey: ["plan"] });
            }}
          />
        </Panel>

        <div>
          {!selected && <Empty text="先新建或选择一个计划批次" />}
          {selected && run.data && (
            <RunDetail
              run={run.data}
              meta={meta.data}
              canEdit={hasPerm(me, "action.plan.override")}
              canRun={hasPerm(me, "action.plan.run")}
              canReview={hasPerm(me, "action.plan.review")}
              canPublish={hasPerm(me, "action.plan.publish")}
              toast={toast}
            />
          )}
          {selected && run.isLoading && <Loading text="加载计划明细" />}
          {selected && run.isError && <Empty text={`计划加载失败：${errText(run.error)}`} />}
        </div>
      </div>
        </>
      )}
    </>
  );
}

function RunList({
  rows,
  selected,
  onSelect,
  onCreate,
}: {
  rows: any[];
  selected: number | null;
  onSelect: (id: number) => void;
  onCreate: () => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <div style={{ padding: "8px 12px", borderBottom: "1px solid var(--rule)" }}>
        <button className="btn btn-sm" onClick={() => setOpen(true)}>
          新建计划
        </button>
        <span className="muted" style={{ marginLeft: 8, fontSize: 12 }}>
          固定频率：每周三、周六，其余时间可补充
        </span>
      </div>
      {!rows.length ? (
        <Empty text="还没有计划批次" />
      ) : (
        <div className="table-wrap" style={{ maxHeight: 520 }}>
          <table className="tbl">
            <thead>
              <tr>
                <th>计划期</th>
                <th>仓库</th>
                <th>状态</th>
                <th>建议量</th>
                <th>创建</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr
                  key={row.id}
                  className={row.id === selected ? "sel" : ""}
                  style={{ cursor: "pointer" }}
                  onClick={() => onSelect(row.id)}
                >
                  <td>{row.period}</td>
                  <td>{row.warehouse}</td>
                  <td>{statusBadge(row.status)}</td>
                  <td>{num(row.summary?.suggest_qty)}</td>
                  <td className="muted">{row.created_at}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {open && <CreateRunModal onClose={() => setOpen(false)} onDone={onCreate} />}
    </>
  );
}

function CreateRunModal({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const toast = useApp((s) => s.toast);
  const now = new Date();
  const [period, setPeriod] = useState(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`);
  const [note, setNote] = useState("");
  const create = useMutation({
    mutationFn: () => api<any>("/api/plan/runs", { method: "POST", body: { period, warehouse: "华南分仓", note } }),
    onSuccess: () => {
      toast("计划批次已创建，请先上传源文件再计算");
      onDone();
      onClose();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  return (
    <Modal
      title="新建计划批次"
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            取消
          </button>
          <button className="btn primary" disabled={create.isPending} onClick={() => create.mutate()}>
            {create.isPending ? "创建中…" : "创建"}
          </button>
        </>
      }
    >
      <div className="form-row">
        <label>计划期</label>
        <input value={period} onChange={(e) => setPeriod(e.target.value)} placeholder="2026-12" />
      </div>
      <div className="form-row">
        <label>仓库</label>
        <input value="华南分仓（AWH03）" disabled />
      </div>
      <div className="form-row">
        <label>备注</label>
        <input value={note} onChange={(e) => setNote(e.target.value)} placeholder="可选" />
      </div>
      <p className="muted" style={{ fontSize: 12 }}>
        v1 只开放华南分仓；其他分仓在 v2 推广。创建前请先在“源文件”上传 ASN、库存、订单池、供应信息与价格表。
      </p>
    </Modal>
  );
}

function RunDetail({
  run,
  meta,
  canEdit,
  canRun,
  canReview,
  canPublish,
  toast,
}: {
  run: any;
  meta: any;
  canEdit: boolean;
  canRun: boolean;
  canReview: boolean;
  canPublish: boolean;
  toast: (text: string, kind?: "ok" | "err" | "warn") => void;
}) {
  const qc = useQueryClient();
  const [tab, setTab] = useState<TabKey>("lines");
  const [overrideLine, setOverrideLine] = useState<any | null>(null);
  const refresh = () => void qc.invalidateQueries({ queryKey: ["plan"] });
  const act = (path: string, body?: any, method: "POST" | "PUT" = "POST") =>
    api<any>(path, { method, body });
  const action = useMutation({
    mutationFn: ({ path, body }: { path: string; body?: any }) => act(path, body),
    onSuccess: () => {
      toast("操作成功");
      refresh();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const compute = () => action.mutate({ path: `/api/plan/runs/${run.id}/compute` });
  const submit = () => action.mutate({ path: `/api/plan/runs/${run.id}/submit-review` });
  const approve = () => action.mutate({ path: `/api/plan/runs/${run.id}/approve` });
  const publish = () => action.mutate({ path: `/api/plan/runs/${run.id}/publish` });
  const archive = () => action.mutate({ path: `/api/plan/runs/${run.id}/archive` });
  const reject = () => {
    const note = window.prompt("驳回原因（可留空）") || "";
    action.mutate({ path: `/api/plan/runs/${run.id}/reject`, body: { note } });
  };

  return (
    <Panel
      title={
        <span>
          {run.period} · {run.warehouse} {statusBadge(run.status)}
        </span>
      }
      sub={`创建：${run.created_by_name || run.created_by || "—"} ${run.created_at || ""}`}
      actions={
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
          {canRun && ["draft", "failed", "ready"].includes(run.status) && (
            <button className="btn btn-sm primary" disabled={action.isPending} onClick={compute}>
              计算
            </button>
          )}
          {canEdit && ["ready", "reviewing"].includes(run.status) && (
            <button className="btn btn-sm" onClick={() => setTab("lines")}>
              调整数量
            </button>
          )}
          {canReview && run.status === "ready" && (
            <button className="btn btn-sm" disabled={action.isPending} onClick={submit}>
              提交审核
            </button>
          )}
          {canReview && run.status === "reviewing" && (
            <>
              <button className="btn btn-sm primary" disabled={action.isPending} onClick={approve}>
                审核通过
              </button>
              <button className="btn btn-sm" disabled={action.isPending} onClick={reject}>
                驳回
              </button>
            </>
          )}
          {canPublish && run.status === "approved" && (
            <button className="btn btn-sm primary" disabled={action.isPending} onClick={publish}>
              发布
            </button>
          )}
          {canPublish && run.status === "published" && (
            <button className="btn btn-sm" disabled={action.isPending} onClick={archive}>
              归档
            </button>
          )}
          {["ready", "reviewing", "approved", "published"].includes(run.status) && (
            <button className="btn btn-sm" onClick={() => download(`/api/plan/runs/${run.id}/export`)}>
              导出 Excel
            </button>
          )}
        </div>
      }
      flush
    >
      {run.status === "computing" && (
        <div style={{ padding: 12 }}>
          <div className="muted">计算中：{run.progress_message || run.progress || 0}</div>
          <div className="progress" style={{ marginTop: 6 }}>
            <span style={{ width: `${Math.min(100, Number(run.progress) || 0)}%` }} />
          </div>
        </div>
      )}
      {run.status === "failed" && (
        <div style={{ padding: 12, color: "var(--danger)" }}>计算失败：{run.error || "请重试"}</div>
      )}
      {run.quality?.length ? (
        <div style={{ padding: "8px 12px" }}>
          <Badge kind="warn">{run.quality[0]?.code}</Badge>{" "}
          <span className="muted">{run.quality[0]?.message}</span>
        </div>
      ) : null}

      {run.summary?.demand_mode && (
        <div style={{ padding: "6px 12px", fontSize: 12, color: "var(--muted)" }}>
          月均口径：{run.summary.demand_mode}
          {run.summary.demand_mode !== "complete_months" && (
            <>
              （当月权重 {Math.round((Number(run.summary.current_beta) || 0) * 100)}%，
              覆盖 {num(run.summary.observed_days)}/{num(run.summary.days_in_month)} 天；
              六月加权 {num(run.summary.j6_total, 2)} / 当月折算 {num(run.summary.current_est_total, 2)}）
            </>
          )}
        </div>
      )}

      <div style={{ padding: "0 12px" }}>
        <Seg items={TABS.map((item) => ({ key: item.key, label: item.label }))} value={tab} onChange={setTab} />
      </div>

      {tab === "lines" && (
        <LinesTab run={run} canEdit={canEdit} onOverride={setOverrideLine} />
      )}
      {tab === "quality" && <QualityTab runId={run.id} />}
      {tab === "overrides" && <OverridesTab runId={run.id} />}
      {tab === "no-transfer" && <NoTransferTab />}
      {tab === "sources" && <SourcesTab meta={meta} />}
      {tab === "params" && <ParamsTab />}

      {overrideLine && (
        <OverrideModal
          line={overrideLine}
          onClose={() => setOverrideLine(null)}
          onDone={() => {
            setOverrideLine(null);
            refresh();
          }}
        />
      )}
    </Panel>
  );
}

function LinesTab({
  run,
  canEdit,
  onOverride,
}: {
  run: any;
  canEdit: boolean;
  onOverride: (line: any) => void;
}) {
  const [q, setQ] = useState("");
  const [only, setOnly] = useState(true);
  const [page, setPage] = useState(1);
  const lines = useQuery({
    queryKey: ["plan", "lines", run.id, q, only, page],
    queryFn: () =>
      api<any>(`/api/plan/runs/${run.id}/lines`, {
        query: { q, only_suggest: only ? 1 : "", page, page_size: 50 },
      }),
  });
  const rows = lines.data?.rows || [];
  const months: string[] = run.summary?.months || [];
  return (
    <>
      <div style={{ display: "flex", gap: 8, padding: 12, flexWrap: "wrap" }}>
        <input
          value={q}
          onChange={(e) => {
            setQ(e.target.value);
            setPage(1);
          }}
          placeholder="搜索零件编码/名称"
          style={{ width: 220 }}
        />
        <label className="muted" style={{ display: "flex", alignItems: "center", gap: 4 }}>
          <input type="checkbox" checked={only} onChange={(e) => { setOnly(e.target.checked); setPage(1); }} />
          只看建议 &gt; 0
        </label>
        <span className="muted" style={{ marginLeft: "auto" }}>
          共 {num(lines.data?.total)} 行
        </span>
      </div>
      {lines.isLoading ? (
        <Loading text="加载明细" />
      ) : !rows.length ? (
        <Empty text="没有明细" />
      ) : (
        <div className="table-wrap" style={{ maxHeight: 560 }}>
          <table className="tbl tbl-sticky" style={{ minWidth: 1720 }}>
            <thead>
              <tr>
                <th>零件编码</th>
                <th>名称</th>
                {(months.length ? months : ["", "", "", "", "", ""]).map((month, index) => (
                  <th key={index}>{month ? `${Number(month.slice(5))}月` : `销量${index + 1}`}</th>
                ))}
                <th>订单</th>
                <th>六月加权</th>
                <th>当月折算</th>
                <th>月均</th>
                <th>在途</th>
                <th>库存</th>
                <th>标准</th>
                <th>建议</th>
                <th>最终</th>
                <th>包装</th>
                <th>金额(万)</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row: any) => (
                <tr key={row.id}>
                  <td>{row.part_code}</td>
                  <td>{row.part_name}</td>
                  <td>{num(row.m1)}</td><td>{num(row.m2)}</td><td>{num(row.m3)}</td>
                  <td>{num(row.m4)}</td><td>{num(row.m5)}</td><td>{num(row.m6)}</td>
                  <td>{num(row.i_order)}</td>
                  <td>{num(row.j6_avg, 2)}</td>
                  <td>{num(row.current_est, 2)}</td>
                  <td>{num(row.j_avg, 2)}</td>
                  <td>{num(row.u_intransit)}</td>
                  <td>{num(row.q_hn)}</td>
                  <td>{num(row.y_std)}</td>
                  <td><strong>{num(row.aa_suggest)}</strong></td>
                  <td>{num(row.ab_final)}</td>
                  <td>{num(row.ac_pack)}</td>
                  <td>{num(row.an_amount, 2)}</td>
                  <td>
                    {canEdit && ["ready", "reviewing"].includes(run.status) ? (
                      <button className="btn btn-sm" onClick={() => onOverride(row)}>
                        调整
                      </button>
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div style={{ display: "flex", gap: 8, padding: 12, alignItems: "center" }}>
        <button className="btn btn-sm" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
          上一页
        </button>
        <span className="muted">第 {page} 页</span>
        <button
          className="btn btn-sm"
          disabled={!lines.data || page * 50 >= lines.data.total}
          onClick={() => setPage((p) => p + 1)}
        >
          下一页
        </button>
      </div>
    </>
  );
}

function OverrideModal({ line, onClose, onDone }: { line: any; onClose: () => void; onDone: () => void }) {
  const toast = useApp((s) => s.toast);
  const [qty, setQty] = useState(String(line.ab_final ?? ""));
  const [reason, setReason] = useState("");
  const save = useMutation({
    mutationFn: () =>
      api<any>(`/api/plan/lines/${line.id}`, { method: "PUT", body: { qty: Number(qty), reason } }),
    onSuccess: () => {
      toast("数量已调整");
      onDone();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  return (
    <Modal
      title={`调整 ${line.part_code}`}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn primary" disabled={save.isPending || !reason.trim()} onClick={() => save.mutate()}>
            保存调整
          </button>
        </>
      }
    >
      <p className="muted">
        {line.part_name}　建议 {num(line.aa_suggest)} 件，当前最终 {num(line.ab_final)} 件
      </p>
      <div className="form-row">
        <label>最终数量</label>
        <input value={qty} onChange={(e) => setQty(e.target.value)} inputMode="numeric" />
      </div>
      <div className="form-row">
        <label>调整原因</label>
        <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="必填，例如：供应商缺货/仓库容量不足" />
      </div>
    </Modal>
  );
}

function QualityTab({ runId }: { runId: number }) {
  const quality = useQuery({
    queryKey: ["plan", "quality", runId],
    queryFn: () => api<any>("/api/plan/quality", { query: { run_id: runId } }),
  });
  const rows = quality.data?.rows || [];
  if (quality.isLoading) return <Loading text="加载质量报告" />;
  if (!rows.length) return <Empty text="本次计算没有数据质量问题" />;
  return (
    <div className="table-wrap" style={{ maxHeight: 520 }}>
      <table className="tbl">
        <thead><tr><th>级别</th><th>代码</th><th>说明</th><th>数量</th></tr></thead>
        <tbody>
          {rows.map((row: any) => (
            <tr key={row.id}>
              <td><Badge kind={row.level === "error" ? "danger" : "warn"}>{row.level}</Badge></td>
              <td>{row.code}</td>
              <td>{row.message}</td>
              <td>{num(row.count)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function OverridesTab({ runId }: { runId: number }) {
  const overrides = useQuery({
    queryKey: ["plan", "overrides", runId],
    queryFn: () => api<any>("/api/plan/overrides", { query: { run_id: runId } }),
  });
  const rows = overrides.data?.rows || [];
  if (overrides.isLoading) return <Loading text="加载调整记录" />;
  if (!rows.length) return <Empty text="还没有人工调整" />;
  return (
    <div className="table-wrap" style={{ maxHeight: 520 }}>
      <table className="tbl">
        <thead><tr><th>时间</th><th>零件</th><th>原值</th><th>新值</th><th>原因</th><th>操作人</th></tr></thead>
        <tbody>
          {rows.map((row: any) => (
            <tr key={row.id}>
              <td className="muted">{row.created_at}</td>
              <td>{row.part_code}</td>
              <td>{num(row.old_qty)}</td>
              <td>{num(row.new_qty)}</td>
              <td>{row.reason}</td>
              <td>{row.username}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function NoTransferTab() {
  const toast = useApp((s) => s.toast);
  const me = useApp((s) => s.me);
  const canEdit = hasPerm(me, "action.plan.no_transfer");
  const qc = useQueryClient();
  const [q, setQ] = useState("");
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const [reason, setReason] = useState("");
  const list = useQuery({
    queryKey: ["plan", "no-transfer", q],
    queryFn: () => api<any>("/api/plan/no-transfer", { query: { q, limit: 500 } }),
  });
  const refresh = () => void qc.invalidateQueries({ queryKey: ["plan", "no-transfer"] });
  const add = useMutation({
    mutationFn: () => api<any>("/api/plan/no-transfer", { method: "POST", body: { part_code: code, part_name: name, reason } }),
    onSuccess: () => {
      toast("已加入手工不做调拨清单");
      setCode("");
      setName("");
      setReason("");
      refresh();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const remove = useMutation({
    mutationFn: (partCode: string) => api<any>(`/api/plan/no-transfer/${encodeURIComponent(partCode)}`, { method: "DELETE" }),
    onSuccess: () => {
      toast("已移出手工清单");
      refresh();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const rebuild = useMutation({
    mutationFn: () => api<any>("/api/plan/no-transfer/refresh", { method: "POST" }),
    onSuccess: () => {
      toast("已按最新供应信息/价格表重建");
      refresh();
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const rows = list.data?.rows || [];
  return (
    <>
      <div style={{ display: "flex", gap: 8, padding: 12, flexWrap: "wrap", alignItems: "center" }}>
        <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="搜索编码/名称" style={{ width: 200 }} />
        <span className="muted">
          派生 {num(list.data?.derived_count)} 条 / 手工 {num(list.data?.manual_count)} 条
        </span>
        <button className="btn btn-sm" onClick={() => rebuild.mutate()} disabled={!canEdit || rebuild.isPending}>
          按最新源文件重建
        </button>
        <button className="btn btn-sm" onClick={() => download("/api/plan/no-transfer/export")}>
          导出
        </button>
      </div>
      <div style={{ display: "flex", gap: 6, padding: "0 12px 12px", flexWrap: "wrap" }}>
        <input value={code} onChange={(e) => setCode(e.target.value)} placeholder="零件编码" style={{ width: 160 }} />
        <input value={name} onChange={(e) => setName(e.target.value)} placeholder="名称（可选）" style={{ width: 160 }} />
        <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="原因（可选）" style={{ width: 180 }} />
        <button className="btn btn-sm primary" disabled={!canEdit || !code.trim() || add.isPending} onClick={() => add.mutate()}>
          手工加入
        </button>
      </div>
      {list.isLoading ? (
        <Loading text="加载清单" />
      ) : !rows.length ? (
        <Empty text="没有匹配的不做调拨件" />
      ) : (
        <div className="table-wrap" style={{ maxHeight: 480 }}>
          <table className="tbl">
            <thead><tr><th>零件编码</th><th>名称</th><th>来源</th><th>原因</th><th>操作</th></tr></thead>
            <tbody>
              {rows.map((row: any) => (
                <tr key={row.part_code}>
                  <td>{row.part_code}</td>
                  <td>{row.part_name}</td>
                  <td>{row.manual ? <Badge kind="info">手工</Badge> : row.sources || "自动"}</td>
                  <td>{row.reason || "—"}</td>
                  <td>
                    {row.manual && canEdit ? (
                      <button className="btn btn-sm" onClick={() => remove.mutate(row.part_code)}>移出</button>
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

function SourcesTab({ meta }: { meta: any }) {
  const toast = useApp((s) => s.toast);
  const me = useApp((s) => s.me);
  const canUpload = hasPerm(me, "action.plan.upload");
  const qc = useQueryClient();
  const fileRef = useRef<HTMLInputElement | null>(null);
  const historyRef = useRef<HTMLInputElement | null>(null);
  const [kind, setKind] = useState("asn");
  const upload = useMutation({
    mutationFn: (file: File) =>
      api<any>(`/api/plan/upload?kind=${kind}&name=${encodeURIComponent(file.name)}`, {
        method: "POST",
        rawBody: file,
      }),
    onSuccess: (data) => {
      toast(`已上传 ${KIND_LABEL[kind] || kind}，解析 ${num(data.rows)} 行`);
      void qc.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const latest = meta?.latest || {};
  const historyUpload = useMutation({
    mutationFn: async (files: File[]) => {
      let rows = 0;
      for (const file of files) {
        const data = await api<any>(
          `/api/plan/history/upload?name=${encodeURIComponent(file.name)}`,
          { method: "POST", rawBody: file },
        );
        rows += Number(data.rows || 0);
      }
      return rows;
    },
    onSuccess: (rows) => {
      toast(`历史订单池已上传，解析 ${num(rows)} 行`);
      void qc.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const kinds = ["asn", "stock", "orders", "supply", "price", "master", "substitution"];
  return (
    <>
      <div style={{ display: "flex", gap: 8, padding: 12, flexWrap: "wrap", alignItems: "center" }}>
        <select value={kind} onChange={(e) => setKind(e.target.value)}>
          {kinds.map((key) => (
            <option key={key} value={key}>{KIND_LABEL[key] || key}</option>
          ))}
        </select>
        <input
          ref={fileRef}
          type="file"
          accept=".xlsx"
          style={{ display: "none" }}
          onChange={(e) => {
            const file = e.target.files?.[0];
            if (file) upload.mutate(file);
            e.currentTarget.value = "";
          }}
        />
        <button className="btn btn-sm primary" disabled={!canUpload || upload.isPending} onClick={() => fileRef.current?.click()}>
          {upload.isPending ? "上传解析中…" : "上传 xlsx"}
        </button>
        <input
          ref={historyRef}
          type="file"
          accept=".xlsx"
          multiple
          style={{ display: "none" }}
          onChange={(e) => {
            const files = Array.from(e.target.files || []);
            if (files.length) historyUpload.mutate(files);
            e.currentTarget.value = "";
          }}
        />
        <button className="btn btn-sm" disabled={!canUpload || historyUpload.isPending} onClick={() => historyRef.current?.click()}>
          {historyUpload.isPending ? "历史文件上传中…" : "上传历史订单池"}
        </button>
        <span className="muted">历史订单池：{meta?.history_root}（{num(meta?.history_files)} 个文件）</span>
      </div>
      <div className="table-wrap">
        <table className="tbl">
          <thead><tr><th>类型</th><th>最新文件</th><th>行数</th><th>上传时间</th><th>上传人</th></tr></thead>
          <tbody>
            {kinds.map((key) => {
              const item = latest[key];
              return (
                <tr key={key}>
                  <td>{KIND_LABEL[key] || key}</td>
                  <td>{item?.name || <span className="muted">未上传</span>}</td>
                  <td>{item ? num(item.rows) : "—"}</td>
                  <td className="muted">{item?.uploaded_at || "—"}</td>
                  <td>{item?.uploaded_by || "—"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="muted" style={{ padding: 12, fontSize: 12 }}>
        每次计算会使用各类型最新文件；主数据/替换件是可选缓存，价格表用于“销售状态=否/空”的不做调拨判断。
      </p>
    </>
  );
}

function ParamsTab() {
  const toast = useApp((s) => s.toast);
  const me = useApp((s) => s.me);
  const canEdit = hasPerm(me, "action.plan.params");
  const qc = useQueryClient();
  const params = useQuery({ queryKey: ["plan", "params"], queryFn: () => api<any>("/api/plan/params") });
  const [form, setForm] = useState<Record<string, string>>({});
  useEffect(() => {
    if (params.data) setForm(Object.fromEntries(Object.entries(params.data).map(([k, v]) => [k, String(v ?? "")])));
  }, [params.data]);
  const save = useMutation({
    mutationFn: () => api<any>("/api/plan/params", { method: "PUT", body: form }),
    onSuccess: () => {
      toast("参数已保存");
      void qc.invalidateQueries({ queryKey: ["plan", "params"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });
  if (params.isLoading) return <Loading text="加载参数" />;
  const modes = [
    ["complete_months", "只用完整月份（当前基线）"],
    ["blend_current", "完整月份 + 当月折算 20%（默认）"],
    ["current_scaled", "当月折算 100%"],
    ["current_raw", "当月原始值（仅审计，不建议生产）"],
  ];
  const fields = [
    ["current_weight", "当月权重（0-0.5）", "默认 0.2；与完整月份加权"],
    ["current_cap_ratio", "当月折算上限（倍）", "默认 1.5，防止 4 天样本放大过头"],
    ["service_level", "目标服务水平（0.5-0.99）", "0.95 表示约 95% 的补货周期不缺货；V1.5 安全库存使用"],
    ["lead_time_days", "提前期（天）", "总仓到分仓的补货提前期；V1.5 安全库存使用"],
    ["review_period_days", "补货周期（天）", "默认 3 天，对应每周三、周六两次计划"],
    ["forecast_method", "预测方法", "auto=回测自动选择；V1.5 使用"],
    ["forecast_window_months", "预测窗口（月）", "默认 6 个月"],
    ["min_history_months", "最少历史月数", "不足则回退加权月均"],
    ["outlier_winsor_pct", "异常值缩尾分位", "默认 0.99，抑制单月极端值"],
    ["max_transfer_ratio", "单次调拨上限（倍月均）", "默认 1.5，避免一次调拨过量"],
    ["dc_reserve_ratio", "总仓预留比例（0-1）", "默认 0.1，调拨时给总仓留安全库存"],
    ["seasonality_enabled", "启用季节因子", "true/false；V1.5 回测通过后开启"],
    ["pack_rule", "包装取值", "transfer_first=调拨SNP优先，没有取翻包SNP"],
    ["plan_freq", "计划频率", "默认每周三、周六"],
  ];
  return (
    <>
      <div style={{ padding: 12 }}>
        <div className="form-row">
          <label>月均口径</label>
          <select
            value={form.demand_mode ?? "blend_current"}
            disabled={!canEdit}
            onChange={(e) => setForm({ ...form, demand_mode: e.target.value })}
          >
            {modes.map(([value, label]) => (
              <option key={value} value={value}>{label}</option>
            ))}
          </select>
          <span className="muted" style={{ fontSize: 12 }}>
            {form.demand_mode === "complete_months"
              ? "当前口径，会把 12 月当成没有销量"
              : "当月订单池按已覆盖天数还原，再按权重进入月均"}
          </span>
        </div>
        {fields.map(([key, label, hint]) => (
          <div className="form-row" key={key}>
            <label>{label}</label>
            <input
              value={form[key] ?? ""}
              disabled={!canEdit}
              onChange={(e) => setForm({ ...form, [key]: e.target.value })}
              placeholder={hint}
            />
          </div>
        ))}
        <div style={{ marginTop: 10 }}>
          <button className="btn primary" disabled={!canEdit || save.isPending} onClick={() => save.mutate()}>
            保存参数
          </button>
        </div>
        <p className="muted" style={{ fontSize: 12, marginTop: 10 }}>
          Phase 0 已移除缺货/持有/调拨三项成本，改用服务水平、提前期、补货周期、预测窗口和调拨上限控制。
          安全库存公式：SS = z × sqrt(提前期×日需求方差 + 日均需求²×提前期方差)，V1.5 启用。
        </p>
      </div>
    </>
  );
}
