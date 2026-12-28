import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { Badge, ConfirmDialog, Empty, Loading, Panel } from "../components/ui";
import { api, ApiError } from "../lib/api";
import { useApp } from "../lib/store";
import type { SchedulerEnvelope, SchedulerExecutor } from "./dm-scheduler-card";

export interface ExecutorNode {
  node_id: string;
  name: string;
  enabled: boolean;
  online: boolean;
  status: string;
  is_executor: boolean;
  designated_executor: boolean;
  last_heartbeat_at: string | null;
  last_status: string;
  last_result: string;
  last_result_at: string | null;
  last_error: string;
  created_at: string;
}

interface LeaseSummary {
  owner_node_id: string;
  owner_name: string;
  acquired_at: string;
  renewed_at: string;
  expires_at: string;
  config_revision: number;
}

interface ExecutorData {
  scheduler: SchedulerEnvelope;
  executor: SchedulerExecutor;
  nodes: ExecutorNode[];
  lease: LeaseSummary | null;
  server_now: string;
  lease_ttl_seconds: number;
  online_seconds: number;
}

const NODE_STATUS: Record<string, { label: string; kind: string }> = {
  executing: { label: "执行中", kind: "ok" },
  standby: { label: "待命（未持租约）", kind: "info" },
  idle: { label: "空闲", kind: "info" },
  offline: { label: "离线", kind: "muted" },
  disabled: { label: "已停用", kind: "danger" },
};

function nodeLabel(node: ExecutorNode): string {
  return `${node.name}（${node.node_id}）`;
}

export function DmExecutorCard() {
  const toast = useApp((state) => state.toast);
  const query = useQuery({
    queryKey: ["dm-executor"],
    queryFn: () => api<ExecutorData>("/api/dm-sync/executor"),
    refetchInterval: 15000,
  });
  const data = query.data;
  const [mode, setMode] = useState<"auto" | "manual">("auto");
  const [nodeId, setNodeId] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  const [pendingDelete, setPendingDelete] = useState<ExecutorNode | null>(null);
  const [deleting, setDeleting] = useState(false);

  const savedMode = data?.executor?.mode === "manual" ? "manual" : "auto";
  const savedNodeId = data?.executor?.node_id || "";
  const revision = data?.scheduler?.revision ?? 0;
  useEffect(() => {
    setMode(savedMode);
    setNodeId(savedNodeId);
    setError("");
  }, [revision, savedMode, savedNodeId]);

  if (query.isLoading && !data) return <Loading />;
  if (query.error && !data) {
    return (
      <Empty
        text={(query.error as Error).message}
        action={<button className="btn btn-sm" onClick={() => void query.refetch()}>重试</button>}
      />
    );
  }
  if (!data) return null;

  const configured = Boolean(data.scheduler?.configured && data.scheduler?.config);
  const nodes = data.nodes || [];
  const dirty = mode !== savedMode || (mode === "manual" && nodeId !== savedNodeId);
  const options = nodes.filter((item) => item.enabled || item.node_id === nodeId);
  const ownerName = data.lease?.owner_name || nodes.find((item) => item.node_id === data.lease?.owner_node_id)?.name || "";
  const canSave = configured && !saving && dirty && (mode !== "manual" || Boolean(nodeId));

  const save = async () => {
    if (!data.scheduler?.config) return;
    setSaving(true);
    setError("");
    setConflict(false);
    try {
      const executor: SchedulerExecutor = mode === "manual"
        ? { mode: "manual", node_id: nodeId }
        : { mode: "auto", node_id: null };
      await api("/api/dm-sync/scheduler-config", {
        method: "PUT",
        body: { revision: data.scheduler.revision, config: data.scheduler.config, executor },
      });
      toast(mode === "manual" ? "已指定手动执行节点，原租约已失效" : "已恢复自动主备，原租约已失效", "ok");
      await query.refetch();
    } catch (err) {
      const message = (err as Error).message;
      if (err instanceof ApiError && err.status === 409) {
        setConflict(true);
        await query.refetch();
      } else {
        setError(message);
        toast(message, "err");
      }
    } finally {
      setSaving(false);
    }
  };

  const removeNode = async () => {
    if (!pendingDelete) return;
    setDeleting(true);
    try {
      await api(`/api/dm-sync/nodes/${encodeURIComponent(pendingDelete.node_id)}`, { method: "DELETE" });
      toast(`已删除执行节点：${pendingDelete.name}`, "ok");
      setPendingDelete(null);
      await query.refetch();
    } catch (err) {
      toast((err as Error).message, "err");
    } finally {
      setDeleting(false);
    }
  };

  return (
    <>
      <Panel
        title="DM 自动同步执行节点"
        sub="多台同步机用各自节点凭据自动争抢租约，只有持有有效租约的节点才能取数落账；主节点失联或退出租约后，其余在线节点自动接替。"
        actions={
          <button className="btn btn-sm" onClick={() => void query.refetch()} disabled={query.isFetching}>
            {query.isFetching ? "刷新中…" : "刷新节点"}
          </button>
        }
      >
        {error && (
          <div className="small" style={{ marginBottom: 10, padding: "8px 10px", borderRadius: 6,
            background: "#fff1f0", border: "1px solid #ff9c9e", color: "#a8071a" }}>
            保存失败：{error}
          </div>
        )}
        {conflict && (
          <div className="small" style={{ marginBottom: 10, padding: "8px 10px", borderRadius: 6,
            background: "#fffbe6", border: "1px solid #ffe58f" }}>
            定时配置已被他人修改，本次未覆盖。已刷新为最新状态，请确认后重新选择。
          </div>
        )}

        <div className="form-grid">
          <label>执行方式
            <select
              className="select"
              value={mode}
              disabled={!configured || saving}
              onChange={(event) => {
                setError("");
                setConflict(false);
                setMode(event.target.value === "manual" ? "manual" : "auto");
              }}
            >
              <option value="auto">自动主备（推荐）</option>
              <option value="manual">手动指定节点</option>
            </select>
          </label>
          <label>指定执行节点
            <select
              className="select"
              value={nodeId}
              disabled={!configured || saving || mode !== "manual"}
              onChange={(event) => {
                setError("");
                setConflict(false);
                setNodeId(event.target.value);
              }}
            >
              <option value="">{mode === "manual" ? "请选择在线或待命的节点" : "自动主备无需指定"}</option>
              {options.map((item) => (
                <option key={item.node_id} value={item.node_id} disabled={!item.enabled}>
                  {nodeLabel(item)}{item.online ? "" : "（离线）"}{item.enabled ? "" : "（已停用）"}
                </option>
              ))}
            </select>
          </label>
        </div>
        <div className="small muted" style={{ marginTop: 8 }}>
          {configured
            ? (data.executor.mode === "manual"
              ? `当前为手动模式：只允许 ${nodes.find((item) => item.node_id === data.executor.node_id)?.name || data.executor.node_id} 抢占租约；该节点离线时不会自动切换到其他节点。`
              : "当前为自动主备模式：各在线节点每轮先到先得，租约到期后由其他在线节点自动接替。")
            : "尚未保存 DM 定时同步配置，请先到「组织与仓库」保存并启用定时同步，再选择执行方式。"}
          {dirty && (mode === "manual" && !nodeId
            ? " 手动模式必须选择一个执行节点。"
            : " 修改执行方式会立即使当前租约失效，下一轮由新规则重新抢占。")}
        </div>
        <div style={{ marginTop: 10, display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
          <button className="btn btn-primary btn-sm" disabled={!canSave} onClick={() => void save()}>
            {saving ? "保存中…" : "保存执行方式"}
          </button>
          <span className="small muted">
            {data.lease
              ? `当前执行者：${ownerName || data.lease.owner_node_id}（${data.lease.owner_node_id}）· 租约到期 ${data.lease.expires_at} · 配置版本 v${data.lease.config_revision}`
              : "当前没有节点持有有效租约"}
          </span>
        </div>

        <div className="table-wrap" style={{ marginTop: 12 }}>
          <table className="tbl">
            <thead>
              <tr>
                <th>执行节点</th>
                <th>状态</th>
                <th>最近心跳</th>
                <th>最近同步结果</th>
                <th>最近错误</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {nodes.length === 0 && (
                <tr>
                  <td colSpan={6} className="empty-cell">
                    尚无执行节点注册。同步机下一次定时触发时会自动注册并出现在这里。
                  </td>
                </tr>
              )}
              {nodes.map((node) => {
                const meta = NODE_STATUS[node.status] || { label: node.status || "未知", kind: "" };
                return (
                  <tr key={node.node_id}>
                    <td>
                      <b>{node.name}</b>{node.designated_executor && <span className="small muted"> · 手动指定</span>}
                      <div className="small muted mono">{node.node_id}</div>
                    </td>
                    <td><Badge kind={meta.kind}>{meta.label}</Badge></td>
                    <td className="small">{node.last_heartbeat_at || "暂无"}</td>
                    <td className="small">
                      {node.last_result === "ok" ? "成功" : node.last_result === "failed" ? "失败" : "暂无"}
                      {node.last_result_at ? <div className="muted">{node.last_result_at}</div> : null}
                    </td>
                    <td className="small" style={{ maxWidth: 280, color: node.last_error ? "#a8071a" : undefined }}
                      title={node.last_error || ""}>
                      {node.last_error || "—"}
                    </td>
                    <td>
                      <button
                        className="btn btn-sm btn-danger"
                        disabled={node.designated_executor || deleting}
                        title={node.designated_executor ? "手动指定的执行节点不能删除，请先恢复自动或改选其他节点" : "删除节点凭据，原节点将无法再取数落账"}
                        onClick={() => setPendingDelete(node)}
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
        <div className="small muted" style={{ marginTop: 8 }}>
          节点每 {Math.round(data.online_seconds / 60)} 分钟内有心跳视为在线；租约有效期 {Math.round(data.lease_ttl_seconds)} 秒，执行中由持有节点自动续租。
        </div>
      </Panel>

      {pendingDelete && (
        <ConfirmDialog
          title={`删除执行节点「${pendingDelete.name}」？`}
          impact={`删除后该节点（${pendingDelete.node_id}）的本地凭据立即失效，不能再读取配置或写入同步账本；如果它正持有租约会同时释放。下次该机器运行时会重新注册为一个新节点。`}
          danger
          confirmLabel="删除节点"
          busy={deleting}
          onCancel={() => setPendingDelete(null)}
          onConfirm={() => void removeNode()}
        />
      )}
    </>
  );
}
