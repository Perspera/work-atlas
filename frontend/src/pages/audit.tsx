import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api, download } from "../lib/api";
import { num } from "../lib/format";
import { Badge, Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel } from "../components/ui";

interface AuditRow {
  id: number;
  ts: string;
  username: string | null;
  ip: string;
  action: string;
  action_label?: string;
  target: string;
  detail: string | null;
}

interface AuditData {
  total: number;
  page: number;
  size: number;
  pages: number;
  user_total: number;
  error_total: number;
  actions: string[];
  action_labels?: Record<string, string>;
  users: string[];
  rows: AuditRow[];
}

interface AuditFilters {
  user: string;
  action: string;
  target: string;
  date_from: string;
  date_to: string;
  only_error: boolean;
}

const EMPTY_FILTERS: AuditFilters = {
  user: "",
  action: "",
  target: "",
  date_from: "",
  date_to: "",
  only_error: false,
};

const ACTION_LABELS: Record<string, string> = {
  "user.create": "新建用户",
  "user.update": "修改用户",
  "user.resetpwd": "重置密码",
  "user.branch_update": "调整账号分公司",
  "user.batch": "批量调整用户",
  "user.import": "批量导入用户",
  "group.create": "新建用户组",
  "group.update": "修改用户组",
  "group.delete": "删除用户组",
  "perm.group": "修改组权限",
  "wh.branch_create": "新建分公司",
  "wh.branch_update": "修改分公司",
  "wh.branch_delete": "删除分公司",
  "wh.warehouse_create": "新建仓库",
  "wh.warehouse_update": "修改仓库",
  "wh.warehouse_delete": "删除仓库",
  "dm_sync.scheduler_config": "保存 DM 定时同步配置",
  "dm_sync.batch.apply": "DM 批次落账",
  "inbound.alert_config.save": "保存入库预警阈值草稿",
  "inbound.alert_config.confirm": "确认入库预警阈值",
  "ingest.upload": "下载机上传入库",
  "ingest.upload.skip": "下载机重复上传跳过",
  "ingest.upload.fail": "下载机上传失败",
  "ingest.token.rotate": "重置上传令牌",
  "scan": "立即扫描",
  "archive.save": "订单组存档",
  "archive.auto_refresh": "自动归档刷新",
  "zone_names": "保存库区名称",
  "dealer.save": "保存经销商映射",
  "dealer.import": "导入经销商映射",
  "perm.user": "配置用户权限",
  "scope.save": "保存数据范围",
};

/** 动作胶囊：失败/异常用告警色，删除类用警告色，读操作用中性色。 */
function actionKind(action: string) {
  const text = action.toLowerCase();
  if (text.includes("fail") || text.includes("error") || text.includes("deny")) return "danger";
  if (text.includes("delete") || text.includes("remove")) return "warn";
  if (text.startsWith("get") || text.startsWith("list") || text.includes("view") || text.includes("query")) return "";
  return "ok";
}

function prettyDetail(detail: string | null): string {
  if (!detail) return "（无详情）";
  try {
    const parsed = JSON.parse(detail);
    return JSON.stringify(parsed, null, 2);
  } catch {
    return detail;
  }
}

export default function AuditPage() {
  const [page, setPage] = useState(1);
  const [draft, setDraft] = useState<AuditFilters>(EMPTY_FILTERS);
  const [filters, setFilters] = useState<AuditFilters>(EMPTY_FILTERS);
  const [detailRow, setDetailRow] = useState<AuditRow | null>(null);

  const activeFilters = Boolean(
    filters.user || filters.action || filters.target || filters.date_from || filters.date_to || filters.only_error,
  );
  const query = {
    page,
    page_size: 50,
    user: filters.user,
    action: filters.action,
    target: filters.target,
    date_from: filters.date_from,
    date_to: filters.date_to,
    only_error: filters.only_error ? "1" : "",
  };
  const audit = useQuery({
    queryKey: ["audit", page, filters],
    queryFn: () => api<AuditData>("/api/audit", { query }),
  });

  const data = audit.data;
  const rows = data?.rows || [];
  const totalPages = data?.pages || 1;
  const actionLabel = (row: AuditRow) => row.action_label || ACTION_LABELS[row.action] || row.action;
  const actionOptionLabel = (code: string) => {
    const label = data?.action_labels?.[code] || ACTION_LABELS[code];
    return label ? `${label}（${code}）` : code;
  };

  const apply = () => {
    setFilters(draft);
    setPage(1);
  };
  const clear = () => {
    setDraft(EMPTY_FILTERS);
    setFilters(EMPTY_FILTERS);
    setPage(1);
  };
  const onEnter = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Enter") apply();
  };
  const copyDetail = async (row: AuditRow) => {
    try {
      await navigator.clipboard.writeText(prettyDetail(row.detail));
    } catch {
      /* clipboard may be unavailable; user can still select text */
    }
  };

  return (
    <>
      <PageHead title="审计日志">
        <span className="small muted">
          共 {data ? num(data.total) : "-"} 条{activeFilters ? "（已按条件筛选）" : ""}
        </span>
        <button className="btn btn-sm" onClick={() => void audit.refetch()} disabled={audit.isFetching}>
          {audit.isFetching ? "刷新中…" : "刷新"}
        </button>
        <button
          className="btn btn-sm"
          onClick={() => void download("/api/audit/export", query)}
          title="按当前筛选条件导出最多 50000 条"
        >
          导出当前筛选 CSV
        </button>
      </PageHead>

      {data && (
        <KpiBand cols={4}>
          <Kpi label="筛选后日志" value={num(data.total)} unit="条"
            sub={activeFilters ? "符合当前筛选条件" : `全部日志 · 每页 ${num(data.size)} 条`} />
          <Kpi label="本页条数" value={num(rows.length)} unit="条" sub={`第 ${num(data.page)} / ${num(totalPages)} 页`} />
          <Kpi label="涉及用户" value={num(data.user_total)} unit="个" sub="筛选结果中去重" />
          <Kpi
            label="异常"
            value={num(data.error_total)}
            unit="条"
            warn={data.error_total > 0}
            sub="失败 / 拒绝类动作（筛选结果）"
          />
        </KpiBand>
      )}

      <div className="panel" style={{ marginBottom: 12 }}>
        <div className="panel-body" style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center" }}>
          <input
            className="input"
            style={{ height: 30, width: 130 }}
            placeholder="用户"
            list="audit-users"
            value={draft.user}
            onChange={(event) => setDraft((prev) => ({ ...prev, user: event.target.value }))}
            onKeyDown={onEnter}
          />
          <datalist id="audit-users">
            {(data?.users || []).map((name) => <option key={name} value={name} />)}
          </datalist>
          <select
            className="select"
            style={{ height: 30, width: 240 }}
            value={draft.action}
            onChange={(event) => setDraft((prev) => ({ ...prev, action: event.target.value }))}
            aria-label="动作"
          >
            <option value="">全部动作</option>
            {(data?.actions || []).map((name) => (
              <option key={name} value={name}>{actionOptionLabel(name)}</option>
            ))}
          </select>
          <input
            className="input"
            style={{ height: 30, width: 160 }}
            placeholder="对象"
            value={draft.target}
            onChange={(event) => setDraft((prev) => ({ ...prev, target: event.target.value }))}
            onKeyDown={onEnter}
          />
          <label className="small muted" style={{ display: "flex", alignItems: "center", gap: 4 }}>
            从
            <input
              className="input"
              style={{ height: 30, width: 136 }}
              type="date"
              value={draft.date_from}
              onChange={(event) => setDraft((prev) => ({ ...prev, date_from: event.target.value }))}
            />
          </label>
          <label className="small muted" style={{ display: "flex", alignItems: "center", gap: 4 }}>
            至
            <input
              className="input"
              style={{ height: 30, width: 136 }}
              type="date"
              value={draft.date_to}
              onChange={(event) => setDraft((prev) => ({ ...prev, date_to: event.target.value }))}
            />
          </label>
          <label className="check small">
            <input
              type="checkbox"
              checked={draft.only_error}
              onChange={(event) => setDraft((prev) => ({ ...prev, only_error: event.target.checked }))}
            />
            仅异常
          </label>
          <button className="btn btn-sm btn-primary" onClick={apply}>查询</button>
          {(activeFilters || draft.user || draft.action || draft.target || draft.date_from || draft.date_to || draft.only_error) && (
            <button className="btn btn-sm btn-ghost" onClick={clear}>清空</button>
          )}
          <span className="small muted">筛选在服务端执行，翻页保持条件</span>
        </div>
      </div>

      <Panel flush>
        {audit.isLoading && <Loading />}
        {audit.error && (
          <Empty
            text={(audit.error as Error).message}
            action={<button className="btn btn-sm" onClick={() => void audit.refetch()}>重试</button>}
          />
        )}
        {data && (
          <>
            <div className="table-wrap">
              <table className="tbl">
                <thead>
                  <tr>
                    <th>时间</th>
                    <th>用户</th>
                    <th>IP</th>
                    <th>动作</th>
                    <th>对象</th>
                    <th>详情</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.length === 0 && (
                    <tr>
                      <td colSpan={6} className="empty-cell">
                        <Empty
                          text={activeFilters ? "当前筛选条件没有匹配的日志" : "暂无审计日志"}
                          hint={activeFilters ? "可以放宽日期范围或清空筛选后重试" : undefined}
                          action={activeFilters ? (
                            <button className="btn btn-sm" onClick={clear}>清空筛选</button>
                          ) : undefined}
                        />
                      </td>
                    </tr>
                  )}
                  {rows.map((row) => {
                    const label = row.action_label || ACTION_LABELS[row.action];
                    return (
                      <tr key={row.id}>
                        <td className="small nowrap">{row.ts}</td>
                        <td>{row.username || "—"}</td>
                        <td className="mono small">{row.ip}</td>
                        <td>
                          <Badge kind={actionKind(row.action)}>{label || row.action}</Badge>
                          {label && <div className="small muted mono">{row.action}</div>}
                        </td>
                        <td>{row.target || "—"}</td>
                        <td className="small">
                          <div style={{ display: "flex", gap: 6, alignItems: "flex-start" }}>
                            <span
                              className="muted"
                              style={{
                                display: "-webkit-box",
                                WebkitLineClamp: 2,
                                WebkitBoxOrient: "vertical",
                                overflow: "hidden",
                                wordBreak: "break-word",
                                maxWidth: 460,
                              }}
                              title={row.detail || ""}
                            >
                              {row.detail || "—"}
                            </span>
                            {row.detail && (
                              <button className="btn btn-sm btn-ghost" onClick={() => setDetailRow(row)}>查看</button>
                            )}
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            <div className="pager">
              <span>共 {num(data.total)} 条 · 第 {num(data.page)} / {num(totalPages)} 页</span>
              <button className="btn btn-sm" disabled={data.page <= 1} onClick={() => setPage((prev) => Math.max(1, prev - 1))}>
                上一页
              </button>
              <button className="btn btn-sm" disabled={data.page >= totalPages} onClick={() => setPage((prev) => prev + 1)}>
                下一页
              </button>
            </div>
          </>
        )}
      </Panel>

      {detailRow && (
        <Modal
          title={`审计详情 · ${actionLabel(detailRow)}${actionLabel(detailRow) !== detailRow.action ? `（${detailRow.action}）` : ""}`}
          wide
          onClose={() => setDetailRow(null)}
          footer={
            <>
              <button className="btn" onClick={() => void copyDetail(detailRow)}>复制详情</button>
              <button className="btn btn-primary" onClick={() => setDetailRow(null)}>关闭</button>
            </>
          }
        >
          <div className="small muted" style={{ marginBottom: 8 }}>
            {detailRow.ts} · {detailRow.username || "—"} · {detailRow.ip} · 对象 {detailRow.target || "—"}
          </div>
          <pre
            style={{
              margin: 0,
              maxHeight: "60vh",
              overflow: "auto",
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
              fontSize: 12,
              background: "#f8fafc",
              border: "1px solid #e6e9ef",
              borderRadius: 6,
              padding: 10,
            }}
          >
            {prettyDetail(detailRow.detail)}
          </pre>
        </Modal>
      )}
    </>
  );
}
