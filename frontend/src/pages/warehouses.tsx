import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { Badge, Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel } from "../components/ui";
import { DmSchedulerCard, type SchedulerEnvelope } from "../features/dm-scheduler-card";
import { api } from "../lib/api";
import { num } from "../lib/format";
import { useApp } from "../lib/store";

interface Branch {
  id: number;
  name: string;
  code: string | null;
  note: string | null;
  warehouse_count: number;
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
}

function windowText(row: Warehouse) {
  const w = row.default_window_days || {};
  return `发运 ${w.ship_tracking ?? "默认"} 天 / 收货 ${w.receipt_putaway ?? "默认"} 天`;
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
  const save = async () => {
    setSaving(true);
    try {
      if (branch) {
        await api(`/api/wh/branches/${branch.id}`, { method: "PUT", body: { name, code, note } });
      } else {
        await api("/api/wh/branches", { method: "POST", body: { name, code, note } });
      }
      toast("分公司已保存", "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setSaving(false);
    }
  };
  return (
    <Modal
      title={branch ? "编辑分公司" : "新建分公司"}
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
  const hasHistory = Boolean(w && (w.row_counts.ship_rows > 0 || w.row_counts.inbound_rows > 0));
  const save = async () => {
    const windows: Record<string, number> = {};
    if (shipDays.trim()) windows.ship_tracking = Number(shipDays);
    if (recvDays.trim()) windows.receipt_putaway = Number(recvDays);
    const body = {
      code: code.trim().toUpperCase(),
      name: name.trim(),
      schema_name: schemaName.trim().toLowerCase(),
      ds_id: Number(dsId),
      branch_id: branchId ? Number(branchId) : null,
      priority: priority.trim() === "" ? null : Number(priority),
      legacy_wh_no: legacyNo.trim() || null,
      default_window_days: windows,
      note: note.trim() || null,
      enabled,
    };
    setSaving(true);
    try {
      if (w) {
        await api(`/api/wh/warehouses/${w.id}`, { method: "PUT", body });
      } else {
        await api("/api/wh/warehouses", { method: "POST", body });
      }
      toast(w ? "仓库已保存" : "新增仓库已创建（默认停用）", "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setSaving(false);
    }
  };
  return (
    <Modal
      title={w ? `编辑仓库 ${w.code}` : "新增仓库"}
      wide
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
      <div className="form-grid">
        <label>仓库编码<input className="input" value={code} disabled={Boolean(w)} onChange={(e) => setCode(e.target.value)} /></label>
        <label>仓库名称<input className="input" value={name} onChange={(e) => setName(e.target.value)} /></label>
        <label>Schema<input className="input" value={schemaName} disabled={hasHistory} onChange={(e) => setSchemaName(e.target.value)} /></label>
        <label>数据源 ds_id<input className="input" value={dsId} disabled={hasHistory} onChange={(e) => setDsId(e.target.value)} /></label>
        <label>所属分公司
          <select className="select" value={branchId} onChange={(e) => setBranchId(e.target.value)}>
            <option value="">未分配</option>
            {branches.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}
          </select>
        </label>
        <label>优先级<input className="input" value={priority} onChange={(e) => setPriority(e.target.value)} /></label>
        <label>旧仓库号<input className="input" value={legacyNo} onChange={(e) => setLegacyNo(e.target.value)} /></label>
        <div />
        <label>发运回溯天数<input className="input" placeholder="例如 2" value={shipDays} onChange={(e) => setShipDays(e.target.value)} /></label>
        <label>收货上架回溯天数<input className="input" placeholder="例如 5" value={recvDays} onChange={(e) => setRecvDays(e.target.value)} /></label>
        <label>备注<input className="input" value={note} onChange={(e) => setNote(e.target.value)} /></label>
        <label style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 24 }}>
          <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />启用该仓库
        </label>
      </div>
      {hasHistory && <div className="small muted" style={{ marginTop: 10 }}>已有历史数据：schema 与 ds_id 不可修改，仓库只能停用，不能物理删除。</div>}
      {w && <div className="small muted" style={{ marginTop: 6 }}>已有数据：发运 {num(w.row_counts.ship_rows)} 行 / 收货 {num(w.row_counts.inbound_rows)} 行</div>}
    </Modal>
  );
}

export default function WarehousesPage() {
  const toast = useApp((state) => state.toast);
  const [branchModal, setBranchModal] = useState<{ branch: Branch | null } | null>(null);
  const [whModal, setWhModal] = useState<{ warehouse: Warehouse | null } | null>(null);

  const configQuery = useQuery({
    queryKey: ["wh-config"],
    queryFn: () => api<WhConfig>("/api/wh/config"),
  });
  const batchQuery = useQuery({
    queryKey: ["dm-sync-batches"],
    queryFn: () => api<{ batches: Batch[] }>("/api/dm-sync/batches?limit=50"),
  });

  const refresh = () => {
    void configQuery.refetch();
    void batchQuery.refetch();
  };
  const data = configQuery.data;
  const branches = data?.branches || [];
  const warehouses = data?.warehouses || [];
  const batches = batchQuery.data?.batches || [];

  const patchWarehouse = async (w: Warehouse, body: Record<string, unknown>, okText: string) => {
    try {
      await api(`/api/wh/warehouses/${w.id}`, { method: "PUT", body });
      toast(okText, "ok");
      refresh();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };
  const toggleWarehouse = async (w: Warehouse) => {
    if (w.enabled && !window.confirm(`停用 ${w.name} 后，普通账号将看不到该仓数据。确定停用？`)) return;
    await patchWarehouse(w, { enabled: !w.enabled }, w.enabled ? "仓库已停用" : "仓库已启用");
  };
  const removeWarehouse = async (w: Warehouse) => {
    if (!window.confirm(`物理删除仓库 ${w.code}？只允许删除从未启用、无历史数据的仓库。`)) return;
    try {
      await api(`/api/wh/warehouses/${w.id}`, { method: "DELETE" });
      toast("仓库已删除", "ok");
      refresh();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };
  const removeBranch = async (b: Branch) => {
    if (!window.confirm(`删除分公司 ${b.name}？`)) return;
    try {
      await api(`/api/wh/branches/${b.id}`, { method: "DELETE" });
      toast("分公司已删除", "ok");
      refresh();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };
  if (configQuery.isLoading) return <Loading />;
  if (configQuery.error) return <Empty text={(configQuery.error as Error).message} />;
  if (!data) return null;

  return (
    <>
      <PageHead title="组织与仓库" />

      <KpiBand cols={3}>
        <Kpi label="分公司" value={num(branches.length)} unit="个" />
        <Kpi label="仓库" value={num(warehouses.length)} unit="个"
          sub={`启用 ${num(warehouses.filter((w) => w.enabled).length)} · 停用 ${num(warehouses.filter((w) => !w.enabled).length)}`} />
        <Kpi label="DM 同步仓库" value={data.dm_scheduler.config?.warehouse || "—"}
          sub={data.dm_scheduler.configured
            ? `${data.dm_scheduler.config?.enabled ? "定时同步已启用" : "定时同步当前停用"} · v${data.dm_scheduler.revision}`
            : "尚未保存线上配置"} />
      </KpiBand>

      <div style={{ marginBottom: 14 }}>
        <DmSchedulerCard
          key={`${data.dm_scheduler.revision}:${data.dm_scheduler.configured ? "1" : "0"}`}
          envelope={data.dm_scheduler}
          warehouses={warehouses}
          queries={data.queries}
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
            <thead><tr><th>名称</th><th>编码</th><th>备注</th><th className="num">仓数</th><th /></tr></thead>
            <tbody>
              {branches.length === 0 && <tr><td colSpan={5} className="empty-cell"><Empty text="还没有分公司，请先新建一个（例如：广州）" /></td></tr>}
              {branches.map((b) => (
                <tr key={b.id}>
                  <td><b>{b.name}</b></td>
                  <td>{b.code || "—"}</td>
                  <td className="small muted">{b.note || "—"}</td>
                  <td className="num">{b.warehouse_count}</td>
                  <td className="nowrap">
                    <button className="btn btn-sm btn-ghost" onClick={() => setBranchModal({ branch: b })}>编辑</button>
                    <button className="btn btn-sm btn-danger" onClick={() => void removeBranch(b)}>删除</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Panel>

      <div style={{ marginTop: 14 }}>
        <Panel
          title={`仓库（${warehouses.length}）`}
          sub="新增仓库默认停用；有历史数据后禁止修改 schema/ds_id，也只能停用不能删除。"
          actions={<button className="btn btn-primary btn-sm" onClick={() => setWhModal({ warehouse: null })}>新增仓库</button>}
          flush
        >
          <div className="table-wrap">
            <table className="tbl">
              <thead>
                <tr><th>仓库</th><th>Schema / 数据源</th><th>分公司</th><th>状态</th><th>默认回溯</th><th className="num">数据量（发运 / 收货）</th><th /></tr>
              </thead>
              <tbody>
                {warehouses.map((w) => (
                  <tr key={w.id}>
                    <td><b>{w.code}</b><div className="small muted">{w.name}</div></td>
                    <td>{w.schema_name}<div className="small muted">ds_id {w.ds_id}</div></td>
                    <td>{w.branch_name || <span className="muted">未分配</span>}</td>
                    <td>
                      <Badge kind={w.enabled ? "ok" : "muted"}>{w.enabled ? "启用" : "停用"}</Badge>
                      {data.dm_scheduler.config?.warehouse === w.code && (
                        <div style={{ marginTop: 4 }}><Badge>DM 定时同步</Badge></div>
                      )}
                    </td>
                    <td className="small">{windowText(w)}</td>
                    <td className="num small">{num(w.row_counts.ship_rows)} / {num(w.row_counts.inbound_rows)}</td>
                    <td className="nowrap">
                      <button className="btn btn-sm btn-ghost" onClick={() => void toggleWarehouse(w)}>{w.enabled ? "停用" : "启用"}</button>
                      <button className="btn btn-sm btn-ghost" onClick={() => setWhModal({ warehouse: w })}>编辑</button>
                      <button className="btn btn-sm btn-danger" onClick={() => void removeWarehouse(w)}>删除</button>
                    </td>
                  </tr>
                ))}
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
        <Panel title={`云端同步台账（最近 ${batches.length} 批）`} sub="机器人通过 /api/dm-sync/batches 推送的批次；本机 dry-run 只落本地，不写云端台账。" flush>
          <div className="table-wrap">
            <table className="tbl">
              <thead><tr><th>批次</th><th>查询 / 仓库</th><th>状态</th><th>窗口</th><th className="num">行数 / 分片</th><th>创建时间</th><th>错误</th></tr></thead>
              <tbody>
                {batches.length === 0 && <tr><td colSpan={7} className="empty-cell"><Empty text={batchQuery.error ? (batchQuery.error as Error).message : "还没有云端同步批次"} /></td></tr>}
                {batches.map((b) => (
                  <tr key={b.run_id}>
                    <td className="small">{b.run_id}</td>
                    <td>{b.query_code}<div className="small muted">{b.warehouse_code}</div></td>
                    <td><Badge>{b.status}</Badge></td>
                    <td className="small">{b.window_start || "—"}<br />{b.window_end || "—"}</td>
                    <td className="num small">{b.stored_rows ?? b.expected_rows ?? "—"} / {b.total_chunks ?? "—"}</td>
                    <td className="small">{b.created_at || "—"}</td>
                    <td className="small" style={{ maxWidth: 260 }}>{b.error || "—"}</td>
                  </tr>
                ))}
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
    </>
  );
}
