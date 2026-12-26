import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";

import { Badge, ConfirmDialog, Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel } from "../components/ui";
import { DmSchedulerCard, type DmSyncStateRow, type SchedulerEnvelope } from "../features/dm-scheduler-card";
import { api } from "../lib/api";
import { num } from "../lib/format";
import { useApp } from "../lib/store";

interface Branch {
  id: number;
  name: string;
  code: string | null;
  note: string | null;
  warehouse_count: number;
  account_count?: number;
  accounts?: { id: number; username: string; display_name: string }[];
}
interface Warehouse {
  id: number;
  code: string;
  name: string;
  schema_name: string;
  ds_id: number;
  branch_id: number | null;
  branch_name: string | null;
  enabled: number;
  priority: number | null;
  legacy_wh_no: string | null;
  default_window_days: Record<string, number>;
  note: string | null;
  row_counts: { ship_rows: number; inbound_rows: number };
  has_history?: boolean;
}
interface QueryInfo {
  code: string;
  title: string;
  mode: string;
  target_table: string;
  max_rows: number;
  window_days: number;
  max_window_days: number;
  columns: number;
  key_fields: string[];
  source: string;
  error?: string;
}
interface WhConfig {
  branches: Branch[];
  warehouses: Warehouse[];
  queries: QueryInfo[];
  dm_scheduler: SchedulerEnvelope;
  dm_state: DmSyncStateRow[];
  server_now: string;
}
interface Batch {
  run_id: string;
  query_code: string;
  warehouse_code: string;
  status: string;
  window_start: string;
  window_end: string;
  expected_rows: number | null;
  stored_rows: number | null;
  total_chunks: number | null;
  created_at: string;
  error: string | null;
  applied?: boolean;
  applied_at?: string | null;
  apply_counts?: Record<string, number> | null;
}
interface BatchDetail {
  run_id?: string;
  query_code?: string;
  warehouse_code?: string;
  status?: string;
  ledger_apply?: {
    status?: string;
    applied_at?: string;
    counts?: Record<string, number>;
    error?: string;
  } | null;
  [key: string]: unknown;
}

const BATCH_STATUS: Record<string, { label: string; kind: string }> = {
  staging: { label: "暂存中", kind: "muted" },
  committed: { label: "已提交待落账", kind: "warn" },
  applied: { label: "已落账", kind: "ok" },
  failed: { label: "失败", kind: "danger" },
};

function batchMeta(status: string) {
  return BATCH_STATUS[status] || { label: status || "未知", kind: "" };
}

function windowText(row: Warehouse) {
  const w = row.default_window_days || {};
  return `发运 ${w.ship_tracking ?? "默认"} 天 / 收货 ${w.receipt_putaway ?? "默认"} 天`;
}

function FormError({ message }: { message: string }) {
  if (!message) return null;
  return (
    <div
      className="small"
      style={{
        marginBottom: 10,
        padding: "8px 10px",
        borderRadius: 6,
        background: "#fff1f0",
        border: "1px solid #ffa39e",
        color: "#a8071a",
      }}
    >
      {message}
    </div>
  );
}

function BranchModal({
  branch,
  onClose,
  onSaved,
}: {
  branch: Branch | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const [name, setName] = useState(branch?.name || "");
  const [code, setCode] = useState(branch?.code || "");
  const [note, setNote] = useState(branch?.note || "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const dirty = name !== (branch?.name || "") || code !== (branch?.code || "") || note !== (branch?.note || "");
  const save = async () => {
    setError("");
    if (!name.trim()) {
      setError("分公司名称不能为空");
      return;
    }
    setSaving(true);
    try {
      if (branch) {
        await api(`/api/wh/branches/${branch.id}`, { method: "PUT", body: { name: name.trim(), code: code.trim(), note: note.trim() } });
      } else {
        await api("/api/wh/branches", { method: "POST", body: { name: name.trim(), code: code.trim(), note: note.trim() } });
      }
      toast("分公司已保存", "ok");
      onSaved();
    } catch (err) {
      const message = (err as Error).message;
      setError(message);
      toast(message, "err");
    } finally {
      setSaving(false);
    }
  };
  return (
    <Modal
      title={branch ? "编辑分公司" : "新建分公司"}
      dirty={dirty}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={saving} onClick={() => void save()}>
            {saving ? "保存中…" : "保存"}
          </button>
        </>
      }
    >
      <FormError message={error} />
      <div className="form-grid">
        <label>分公司名称<input className="input" value={name} onChange={(e) => setName(e.target.value)} /></label>
        <label>编码<input className="input" value={code} onChange={(e) => setCode(e.target.value)} /></label>
        <label>备注<input className="input" value={note} onChange={(e) => setNote(e.target.value)} /></label>
      </div>
    </Modal>
  );
}

function WarehouseModal({
  warehouse,
  branches,
  onClose,
  onSaved,
}: {
  warehouse: Warehouse | null;
  branches: Branch[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const w = warehouse;
  const [code, setCode] = useState(w?.code || "");
  const [name, setName] = useState(w?.name || "");
  const [schemaName, setSchemaName] = useState(w?.schema_name || "");
  const [dsId, setDsId] = useState(String(w?.ds_id ?? 5));
  const [branchId, setBranchId] = useState(w?.branch_id ? String(w.branch_id) : "");
  const [priority, setPriority] = useState(w?.priority === null || w?.priority === undefined ? "" : String(w.priority));
  const [legacyNo, setLegacyNo] = useState(w?.legacy_wh_no || "");
  const [shipDays, setShipDays] = useState(String(w?.default_window_days?.ship_tracking ?? ""));
  const [recvDays, setRecvDays] = useState(String(w?.default_window_days?.receipt_putaway ?? ""));
  const [note, setNote] = useState(w?.note || "");
  const [enabled, setEnabled] = useState(Boolean(w?.enabled));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const hasHistory = Boolean(w && (w.has_history || w.row_counts.ship_rows > 0 || w.row_counts.inbound_rows > 0));
  const dirty = Boolean(
    w
      ? code !== w.code || name !== (w.name || "") || schemaName !== (w.schema_name || "") ||
        dsId !== String(w.ds_id ?? 5) || branchId !== (w.branch_id ? String(w.branch_id) : "") ||
        priority !== (w.priority === null || w.priority === undefined ? "" : String(w.priority)) ||
        legacyNo !== (w.legacy_wh_no || "") ||
        shipDays !== String(w.default_window_days?.ship_tracking ?? "") ||
        recvDays !== String(w.default_window_days?.receipt_putaway ?? "") ||
        note !== (w.note || "") || enabled !== Boolean(w.enabled)
      : Boolean(code || name || schemaName !== "" || shipDays || recvDays || note || branchId || priority),
  );

  const save = async () => {
    setError("");
    const nextCode = code.trim().toUpperCase();
    const nextSchema = schemaName.trim().toLowerCase();
    if (!/^[A-Z0-9][A-Z0-9_-]{1,31}$/.test(nextCode)) {
      setError("仓库编码需为 2-32 位大写字母、数字、横线或下划线");
      return;
    }
    if (!name.trim()) {
      setError("仓库名称不能为空");
      return;
    }
    if (!/^[a-z][a-z0-9_]{0,39}$/.test(nextSchema)) {
      setError("Schema 须小写字母开头，仅小写字母、数字、下划线");
      return;
    }
    const ds = Number(dsId);
    if (!Number.isInteger(ds) || ds <= 0) {
      setError("数据源 ds_id 必须是正整数");
      return;
    }
    let priorityValue: number | null = null;
    if (priority.trim() !== "") {
      if (!/^-?\d+$/.test(priority.trim())) {
        setError("优先级必须是整数，留空表示默认");
        return;
      }
      priorityValue = Number(priority.trim());
    }
    const windows: Record<string, number> = {};
    for (const [label, raw, key] of [
      ["发运回溯天数", shipDays, "ship_tracking"],
      ["收货上架回溯天数", recvDays, "receipt_putaway"],
    ] as const) {
      if (!raw.trim()) continue;
      if (!/^\d+$/.test(raw.trim()) || Number(raw) < 1 || Number(raw) > 90) {
        setError(`${label} 必须是 1-90 的整数`);
        return;
      }
      windows[key] = Number(raw);
    }
    const body: Record<string, unknown> = {
      code: nextCode,
      name: name.trim(),
      schema_name: nextSchema,
      ds_id: ds,
      branch_id: branchId ? Number(branchId) : null,
      priority: priorityValue,
      legacy_wh_no: legacyNo.trim() || null,
      default_window_days: windows,
      note: note.trim() || null,
    };
    if (w) body.enabled = enabled;
    setSaving(true);
    try {
      if (w) {
        await api(`/api/wh/warehouses/${w.id}`, { method: "PUT", body });
      } else {
        await api("/api/wh/warehouses", { method: "POST", body });
      }
      toast(w ? "仓库已保存" : "新增仓库已创建（默认停用，请在列表启用）", "ok");
      onSaved();
    } catch (err) {
      const message = (err as Error).message;
      setError(message);
      toast(message, "err");
    } finally {
      setSaving(false);
    }
  };
  return (
    <Modal
      title={w ? `编辑仓库 ${w.code}` : "新增仓库"}
      wide
      dirty={dirty}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={saving} onClick={() => void save()}>
            {saving ? "保存中…" : "保存"}
          </button>
        </>
      }
    >
      <FormError message={error} />
      <div className="form-grid">
        <label>仓库编码<input className="input" value={code} disabled={Boolean(w)} placeholder="如 WMWHSE2" onChange={(e) => setCode(e.target.value)} /></label>
        <label>仓库名称<input className="input" value={name} onChange={(e) => setName(e.target.value)} /></label>
        <label>
          Schema
          <input className="input" value={schemaName} disabled={hasHistory} placeholder="如 wmswh2" onChange={(e) => setSchemaName(e.target.value)} />
          <span className="small muted">WMS 数据源 schema 名称，小写字母开头；有历史数据后不可修改。</span>
        </label>
        <label>
          数据源 ds_id
          <input className="input" value={dsId} disabled={hasHistory} onChange={(e) => setDsId(e.target.value)} />
          <span className="small muted">DataDrive 数据源编号（正整数）。</span>
        </label>
        <label>所属分公司
          <select className="select" value={branchId} onChange={(e) => setBranchId(e.target.value)}>
            <option value="">未分配</option>
            {branches.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}
          </select>
        </label>
        <label>
          优先级
          <input className="input" value={priority} placeholder="整数，越小越靠前；留空默认" onChange={(e) => setPriority(e.target.value)} />
        </label>
        <label>旧仓库号<input className="input" value={legacyNo} onChange={(e) => setLegacyNo(e.target.value)} /></label>
        <div />
        <label>
          发运回溯天数
          <input className="input" placeholder="1-90，例如 2" value={shipDays} onChange={(e) => setShipDays(e.target.value)} />
        </label>
        <label>
          收货上架回溯天数
          <input className="input" placeholder="1-90，例如 5" value={recvDays} onChange={(e) => setRecvDays(e.target.value)} />
        </label>
        <label>备注<input className="input" value={note} onChange={(e) => setNote(e.target.value)} /></label>
        {w ? (
          <label style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 24 }}>
            <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />启用该仓库
          </label>
        ) : (
          <div className="small muted" style={{ marginTop: 24 }}>新增仓库默认停用，保存后在列表点「启用」。</div>
        )}
      </div>
      {hasHistory && <div className="small muted" style={{ marginTop: 10 }}>已有历史数据：schema 与 ds_id 不可修改，仓库只能停用，不能物理删除。</div>}
      {w && <div className="small muted" style={{ marginTop: 6 }}>已有数据：发运 {num(w.row_counts.ship_rows)} 行 / 收货 {num(w.row_counts.inbound_rows)} 行</div>}
    </Modal>
  );
}

type ConfirmAction =
  | { kind: "warehouse-toggle"; warehouse: Warehouse }
  | { kind: "warehouse-delete"; warehouse: Warehouse }
  | { kind: "branch-delete"; branch: Branch };

export default function WarehousesPage() {
  const toast = useApp((state) => state.toast);
  const [branchModal, setBranchModal] = useState<{ branch: Branch | null } | null>(null);
  const [whModal, setWhModal] = useState<{ warehouse: Warehouse | null } | null>(null);
  const [confirmAction, setConfirmAction] = useState<ConfirmAction | null>(null);
  const [confirmBusy, setConfirmBusy] = useState(false);
  const [batchDetailId, setBatchDetailId] = useState<string | null>(null);
  const [whBranchFilter, setWhBranchFilter] = useState("");
  const [whStatusFilter, setWhStatusFilter] = useState("");
  const [batchStatus, setBatchStatus] = useState("");
  const [batchWarehouse, setBatchWarehouse] = useState("");
  const [batchQueryCode, setBatchQueryCode] = useState("");

  const configQuery = useQuery({
    queryKey: ["wh-config"],
    queryFn: () => api<WhConfig>("/api/wh/config"),
  });
  const batchQuery = useQuery({
    queryKey: ["dm-sync-batches", batchStatus, batchWarehouse, batchQueryCode],
    queryFn: () => api<{ batches: Batch[] }>("/api/dm-sync/batches", {
      query: {
        limit: 100,
        status: batchStatus,
        warehouse: batchWarehouse,
        query_code: batchQueryCode,
      },
    }),
    refetchInterval: 15000,
  });
  const batchDetailQuery = useQuery({
    queryKey: ["dm-sync-batch-detail", batchDetailId],
    queryFn: () => api<BatchDetail>(`/api/dm-sync/batches/${encodeURIComponent(batchDetailId || "")}`),
    enabled: Boolean(batchDetailId),
  });

  const refresh = () => {
    void configQuery.refetch();
    void batchQuery.refetch();
  };
  const refreshBatchesOnly = () => {
    void batchQuery.refetch();
  };
  const data = configQuery.data;
  const branches = data?.branches || [];
  const warehouses = data?.warehouses || [];
  const batches = batchQuery.data?.batches || [];
  const filteredWarehouses = warehouses.filter((w) => {
    if (whBranchFilter) {
      if (whBranchFilter === "none" ? w.branch_id !== null : String(w.branch_id || "") !== whBranchFilter) return false;
    }
    if (whStatusFilter === "enabled" && !w.enabled) return false;
    if (whStatusFilter === "disabled" && w.enabled) return false;
    return true;
  });

  const runConfirm = async () => {
    if (!confirmAction) return;
    setConfirmBusy(true);
    try {
      if (confirmAction.kind === "warehouse-toggle") {
        const w = confirmAction.warehouse;
        await api(`/api/wh/warehouses/${w.id}`, { method: "PUT", body: { enabled: !w.enabled } });
        toast(w.enabled ? "仓库已停用" : "仓库已启用", "ok");
      } else if (confirmAction.kind === "warehouse-delete") {
        await api(`/api/wh/warehouses/${confirmAction.warehouse.id}`, { method: "DELETE" });
        toast("仓库已删除", "ok");
      } else {
        await api(`/api/wh/branches/${confirmAction.branch.id}`, { method: "DELETE" });
        toast("分公司已删除", "ok");
      }
      setConfirmAction(null);
      refresh();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setConfirmBusy(false);
    }
  };

  if (configQuery.isLoading) return <Loading />;
  if (configQuery.error) {
    return (
      <Empty
        text={(configQuery.error as Error).message}
        action={<button className="btn btn-sm" onClick={() => void configQuery.refetch()}>重试</button>}
      />
    );
  }
  if (!data) return null;

  const dmWh = data.dm_scheduler.config?.warehouse || "";
  const confirmTitle =
    confirmAction?.kind === "warehouse-toggle"
      ? `${confirmAction.warehouse.enabled ? "停用" : "启用"}仓库 ${confirmAction.warehouse.code}？`
      : confirmAction?.kind === "warehouse-delete"
        ? `物理删除仓库 ${confirmAction.warehouse.code}？`
        : confirmAction?.kind === "branch-delete"
          ? `删除分公司「${confirmAction.branch.name}」？`
          : "";
  const confirmImpact =
    confirmAction?.kind === "warehouse-toggle"
      ? confirmAction.warehouse.enabled
        ? `停用后，普通账号将看不到 ${confirmAction.warehouse.name} 的数据；DM 定时同步若正在引用该仓库需先更换。`
        : `启用后，分公司/总部账号可查看 ${confirmAction.warehouse.name} 的数据，并可作为 DM 定时同步目标。`
      : confirmAction?.kind === "warehouse-delete"
        ? "只允许删除从未启用、无历史数据且未被定时同步引用的仓库；此操作不可撤销。"
        : confirmAction?.kind === "branch-delete"
          ? `删除后不可恢复；只有当该分公司下没有仓库和账号时才允许删除。`
          : "";
  const confirmDanger =
    confirmAction?.kind !== "warehouse-toggle" || Boolean(confirmAction?.warehouse.enabled);

  return (
    <>
      <PageHead title="组织与仓库">
        <button className="btn btn-sm" onClick={refresh} disabled={configQuery.isFetching || batchQuery.isFetching}>
          {configQuery.isFetching || batchQuery.isFetching ? "刷新中…" : "刷新"}
        </button>
      </PageHead>

      <KpiBand cols={3}>
        <Kpi label="分公司" value={num(branches.length)} unit="个"
          sub={`账号 ${num(branches.reduce((sum, b) => sum + (b.account_count || 0), 0))} 个`} />
        <Kpi label="仓库" value={num(warehouses.length)} unit="个"
          sub={`启用 ${num(warehouses.filter((w) => w.enabled).length)} · 停用 ${num(warehouses.filter((w) => !w.enabled).length)}`} />
        <Kpi label="DM 同步仓库" value={dmWh || "—"}
          sub={data.dm_scheduler.configured
            ? `${data.dm_scheduler.config?.enabled ? "定时同步已启用" : "定时同步当前停用"} · v${data.dm_scheduler.revision}`
            : "尚未保存线上配置"} />
      </KpiBand>

      <div style={{ marginBottom: 14 }}>
        <DmSchedulerCard
          envelope={data.dm_scheduler}
          warehouses={warehouses}
          queries={data.queries}
          dmState={data.dm_state || []}
          serverNow={data.server_now || ""}
          onSaved={() => void configQuery.refetch()}
        />
      </div>

      <Panel
        title={`分公司（${branches.length}）`}
        sub="普通账号只看所属分公司下已启用仓库的数据；未分配分公司看不到业务数据。总部/管理员不受分公司范围限制。"
        actions={<button className="btn btn-primary btn-sm" onClick={() => setBranchModal({ branch: null })}>新建分公司</button>}
        flush
      >
        <div className="table-wrap">
          <table className="tbl">
            <thead><tr><th>名称</th><th>编码</th><th>备注</th><th className="num">仓数</th><th>账号</th><th /></tr></thead>
            <tbody>
              {branches.length === 0 && <tr><td colSpan={6} className="empty-cell"><Empty text="还没有分公司，请先新建一个（例如：广州）" /></td></tr>}
              {branches.map((b) => {
                const accounts = b.accounts || [];
                return (
                  <tr key={b.id}>
                    <td><b>{b.name}</b></td>
                    <td>{b.code || "—"}</td>
                    <td className="small muted">{b.note || "—"}</td>
                    <td className="num">{b.warehouse_count}</td>
                    <td className="small">
                      <Link to={`/admin?tab=users&branch_id=${b.id}`} title="到用户与权限查看/调整该分公司账号">
                        <b>{accounts.length}</b> 个账号
                      </Link>
                      {accounts.length > 0 && (
                        <div className="muted">
                          {accounts.slice(0, 3).map((u) => u.display_name || u.username).join("、")}
                          {accounts.length > 3 ? ` 等 ${accounts.length} 人` : ""}
                        </div>
                      )}
                    </td>
                    <td className="nowrap">
                      <button className="btn btn-sm btn-ghost" onClick={() => setBranchModal({ branch: b })}>编辑</button>
                      {(b.warehouse_count > 0 || accounts.length > 0) ? (
                        <button
                          className="btn btn-sm btn-danger"
                          disabled
                          title={b.warehouse_count > 0 ? "该分公司下仍有仓库，先解绑或改绑" : "该分公司仍绑定账号，先调整账号归属"}
                        >
                          删除
                        </button>
                      ) : (
                        <button className="btn btn-sm btn-danger" onClick={() => setConfirmAction({ kind: "branch-delete", branch: b })}>删除</button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </Panel>

      <div style={{ marginTop: 14 }}>
        <Panel
          title={`仓库（${filteredWarehouses.length}${filteredWarehouses.length !== warehouses.length ? ` / ${warehouses.length}` : ""}）`}
          sub="新增仓库默认停用；有历史数据后禁止修改 schema/ds_id，也只能停用不能删除。"
          actions={
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
              <select
                className="select"
                style={{ height: 30, width: 130 }}
                value={whBranchFilter}
                onChange={(event) => setWhBranchFilter(event.target.value)}
              >
                <option value="">全部分公司</option>
                <option value="none">未分配</option>
                {branches.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}
              </select>
              <select
                className="select"
                style={{ height: 30, width: 100 }}
                value={whStatusFilter}
                onChange={(event) => setWhStatusFilter(event.target.value)}
              >
                <option value="">全部状态</option>
                <option value="enabled">启用</option>
                <option value="disabled">停用</option>
              </select>
              <button className="btn btn-primary btn-sm" onClick={() => setWhModal({ warehouse: null })}>新增仓库</button>
            </div>
          }
          flush
        >
          <div className="table-wrap">
            <table className="tbl">
              <thead>
                <tr><th>仓库</th><th>Schema / 数据源</th><th>分公司</th><th>状态</th><th className="num">优先级</th><th>默认回溯</th><th>最近同步</th><th className="num">数据量（发运 / 收货）</th><th /></tr>
              </thead>
              <tbody>
                {filteredWarehouses.length === 0 && (
                  <tr>
                    <td colSpan={9} className="empty-cell">
                      <Empty
                        text={warehouses.length === 0 ? "还没有仓库" : "没有符合筛选条件的仓库"}
                        action={warehouses.length === 0 ? (
                          <button className="btn btn-sm btn-primary" onClick={() => setWhModal({ warehouse: null })}>新增仓库</button>
                        ) : (
                          <button className="btn btn-sm" onClick={() => { setWhBranchFilter(""); setWhStatusFilter(""); }}>清空筛选</button>
                        )}
                      />
                    </td>
                  </tr>
                )}
                {filteredWarehouses.map((w) => {
                  const referenced = dmWh === w.code;
                  const states = (data.dm_state || []).filter((item) => item.warehouse_code === w.code);
                  const lastSuccess = states.map((item) => item.last_success_at || "").filter(Boolean).sort().pop() || "";
                  const lastRunId = states.filter((item) => item.last_run_id).sort((a, b) => (b.last_attempt_at || "").localeCompare(a.last_attempt_at || ""))[0]?.last_run_id || "";
                  const failing = states.filter((item) => item.last_error && (item.consecutive_failures || 0) > 0);
                  const history = Boolean(w.has_history || w.row_counts.ship_rows > 0 || w.row_counts.inbound_rows > 0);
                  const toggleBlocked = Boolean(w.enabled) && referenced;
                  const deleteBlocked = Boolean(w.enabled || history || referenced);
                  const deleteReason = w.enabled
                    ? "启用中的仓库不能删除，请先停用"
                    : history
                      ? "已有历史数据或同步批次，只能停用不能删除"
                      : referenced
                        ? "被 DM 定时同步引用，先在定时同步中更换仓库"
                        : "";
                  return (
                    <tr key={w.id}>
                      <td><b>{w.code}</b><div className="small muted">{w.name}</div></td>
                      <td>{w.schema_name}<div className="small muted">ds_id {w.ds_id}</div></td>
                      <td>{w.branch_name || <span className="muted">未分配</span>}</td>
                      <td>
                        <Badge kind={w.enabled ? "ok" : "muted"}>{w.enabled ? "启用" : "停用"}</Badge>
                        {referenced && (
                          <div style={{ marginTop: 4 }}><Badge>DM 定时同步</Badge></div>
                        )}
                      </td>
                      <td className="num small">{w.priority ?? "默认"}</td>
                      <td className="small">{windowText(w)}</td>
                      <td className="small">
                        {lastSuccess ? (
                          <span title={`最近成功：${lastSuccess}${lastRunId ? ` · 批次 ${lastRunId}` : ""}`}>
                            {lastSuccess.slice(0, 16)}
                          </span>
                        ) : (
                          <span className="muted">尚无记录</span>
                        )}
                        {failing.length > 0 && (
                          <div
                            style={{ marginTop: 4 }}
                            title={failing.map((item) => `${item.query_code}：${item.last_error}`).join("\n")}
                          >
                            <Badge kind="danger">
                              失败 {Math.max(...failing.map((item) => item.consecutive_failures || 0))} 次
                            </Badge>
                          </div>
                        )}
                      </td>
                      <td className="num small">{num(w.row_counts.ship_rows)} / {num(w.row_counts.inbound_rows)}</td>
                      <td className="nowrap">
                        <button
                          className="btn btn-sm btn-ghost"
                          disabled={toggleBlocked}
                          title={toggleBlocked ? "被 DM 定时同步引用，先在定时同步中更换目标仓库或停用定时同步" : undefined}
                          onClick={() => setConfirmAction({ kind: "warehouse-toggle", warehouse: w })}
                        >
                          {w.enabled ? "停用" : "启用"}
                        </button>
                        <button className="btn btn-sm btn-ghost" onClick={() => setWhModal({ warehouse: w })}>编辑</button>
                        <button
                          className="btn btn-sm btn-danger"
                          disabled={deleteBlocked}
                          title={deleteBlocked ? deleteReason : undefined}
                          onClick={() => setConfirmAction({ kind: "warehouse-delete", warehouse: w })}
                        >
                          删除
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </Panel>
      </div>

      <div style={{ marginTop: 14 }}>
        <Panel title={`查询注册目录（${data.queries.length}）`} sub="来自 tools/dm_sync 的 manifest + query.sql；新查询登记后自动出现在这里，并在机器人推送后的台账批次中可查。" flush>
          <div className="table-wrap">
            <table className="tbl">
              <thead><tr><th>查询</th><th>模式</th><th>目标账本</th><th className="num">列数</th><th>默认天数 / 上限</th><th>键字段</th></tr></thead>
              <tbody>
                {data.queries.length === 0 && (
                  <tr><td colSpan={6} className="empty-cell"><Empty text="还没有登记查询" /></td></tr>
                )}
                {data.queries.map((q) => q.error ? (
                  <tr key={q.error}><td colSpan={6}><Empty text={q.error} /></td></tr>
                ) : (
                  <tr key={q.code}>
                    <td><b>{q.title}</b><div className="small muted">{q.code}</div></td>
                    <td><Badge>{q.mode}</Badge></td>
                    <td>{q.target_table}</td>
                    <td className="num">{q.columns}</td>
                    <td className="small">{q.window_days} 天 / 上限 {num(q.max_rows)} 行</td>
                    <td className="small">{(q.key_fields || []).join(" / ")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
      </div>

      <div style={{ marginTop: 14 }}>
        <Panel
          title={`云端同步台账（${batches.length} 批）`}
          sub="机器人通过 /api/dm-sync/batches 推送的批次；每 15 秒自动刷新，可按状态/仓库/查询筛选。"
          actions={
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
              <select className="select" style={{ height: 30, width: 120 }} value={batchStatus}
                onChange={(event) => setBatchStatus(event.target.value)}>
                <option value="">全部状态</option>
                {Object.entries(BATCH_STATUS).map(([key, meta]) => (
                  <option key={key} value={key}>{meta.label}</option>
                ))}
              </select>
              <select className="select" style={{ height: 30, width: 130 }} value={batchWarehouse}
                onChange={(event) => setBatchWarehouse(event.target.value)}>
                <option value="">全部仓库</option>
                {warehouses.map((w) => <option key={w.code} value={w.code}>{w.code}</option>)}
              </select>
              <select className="select" style={{ height: 30, width: 140 }} value={batchQueryCode}
                onChange={(event) => setBatchQueryCode(event.target.value)}>
                <option value="">全部查询</option>
                {data.queries.filter((q) => !q.error).map((q) => (
                  <option key={q.code} value={q.code}>{q.title}</option>
                ))}
              </select>
              <button className="btn btn-sm" onClick={refreshBatchesOnly} disabled={batchQuery.isFetching}>
                {batchQuery.isFetching ? "刷新中…" : "刷新"}
              </button>
            </div>
          }
          flush
        >
          <div className="table-wrap">
            <table className="tbl">
              <thead><tr><th>批次</th><th>查询 / 仓库</th><th>状态</th><th>窗口</th><th className="num">行数 / 分片</th><th>创建时间</th><th>错误</th><th /></tr></thead>
              <tbody>
                {batches.length === 0 && (
                  <tr>
                    <td colSpan={8} className="empty-cell">
                      <Empty
                        text={batchQuery.error ? (batchQuery.error as Error).message : "还没有符合条件的云端同步批次"}
                        action={batchQuery.error ? (
                          <button className="btn btn-sm" onClick={refreshBatchesOnly}>重试</button>
                        ) : undefined}
                      />
                    </td>
                  </tr>
                )}
                {batches.map((b) => {
                  const meta = batchMeta(b.applied ? "applied" : b.status);
                  return (
                    <tr key={b.run_id}>
                      <td className="small mono">{b.run_id}</td>
                      <td>{b.query_code}<div className="small muted">{b.warehouse_code}</div></td>
                      <td>
                        <Badge kind={meta.kind}>{meta.label}</Badge>
                        {b.applied && b.applied_at && (
                          <div className="small muted" title="落账时间">{b.applied_at.slice(0, 16)}</div>
                        )}
                      </td>
                      <td className="small">{b.window_start || "—"}<br />{b.window_end || "—"}</td>
                      <td className="num small">{b.stored_rows ?? b.expected_rows ?? "—"} / {b.total_chunks ?? "—"}</td>
                      <td className="small">{b.created_at || "—"}</td>
                      <td className="small" style={{ maxWidth: 260, wordBreak: "break-word", whiteSpace: "normal" }}>{b.error || "—"}</td>
                      <td>
                        <button className="btn btn-sm btn-ghost" onClick={() => setBatchDetailId(b.run_id)}>详情</button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </Panel>
      </div>

      {branchModal && (
        <BranchModal branch={branchModal.branch} onClose={() => setBranchModal(null)} onSaved={() => { setBranchModal(null); refresh(); }} />
      )}
      {whModal && (
        <WarehouseModal warehouse={whModal.warehouse} branches={branches} onClose={() => setWhModal(null)} onSaved={() => { setWhModal(null); refresh(); }} />
      )}
      {confirmAction && (
        <ConfirmDialog
          title={confirmTitle}
          impact={confirmImpact}
          danger={confirmDanger}
          busy={confirmBusy}
          confirmLabel={confirmAction.kind === "warehouse-toggle" && !confirmAction.warehouse.enabled ? "启用" : confirmAction.kind === "warehouse-toggle" ? "停用" : "删除"}
          onCancel={() => setConfirmAction(null)}
          onConfirm={() => void runConfirm()}
        />
      )}
      {batchDetailId && (
        <Modal
          title={`批次详情 · ${batchDetailId}`}
          wide
          onClose={() => setBatchDetailId(null)}
          footer={<button className="btn btn-primary" onClick={() => setBatchDetailId(null)}>关闭</button>}
        >
          {batchDetailQuery.isLoading && <Loading text="加载批次详情" />}
          {batchDetailQuery.error && (
            <Empty
              text={(batchDetailQuery.error as Error).message}
              action={<button className="btn btn-sm" onClick={() => void batchDetailQuery.refetch()}>重试</button>}
            />
          )}
          {batchDetailQuery.data && (
            <>
              <div className="small" style={{ marginBottom: 10 }}>
                查询 {String(batchDetailQuery.data.query_code || "—")} · 仓库 {String(batchDetailQuery.data.warehouse_code || "—")} ·
                状态 {String(batchDetailQuery.data.status || "—")}
              </div>
              {batchDetailQuery.data.ledger_apply && (
                <div style={{ marginBottom: 10, padding: "8px 10px", borderRadius: 6, background: "#f6ffed", border: "1px solid #b7eb8f" }} className="small">
                  <b>落账结果：</b>
                  {batchDetailQuery.data.ledger_apply.status || "—"}
                  {batchDetailQuery.data.ledger_apply.applied_at ? ` · ${batchDetailQuery.data.ledger_apply.applied_at}` : ""}
                  {batchDetailQuery.data.ledger_apply.error ? ` · 错误：${batchDetailQuery.data.ledger_apply.error}` : ""}
                  {batchDetailQuery.data.ledger_apply.counts && (
                    <div className="muted" style={{ marginTop: 4 }}>
                      {Object.entries(batchDetailQuery.data.ledger_apply.counts)
                        .filter(([, value]) => typeof value === "number")
                        .map(([key, value]) => `${key}=${value}`)
                        .join(" · ")}
                    </div>
                  )}
                </div>
              )}
              <pre
                style={{
                  margin: 0,
                  maxHeight: "55vh",
                  overflow: "auto",
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-word",
                  fontSize: 12,
                  background: "#f8fafc",
                  border: "1px solid #e6e9ef",
                  borderRadius: 6,
                  padding: 10,
                }}
              >
                {JSON.stringify(batchDetailQuery.data, null, 2)}
              </pre>
            </>
          )}
        </Modal>
      )}
    </>
  );
}
