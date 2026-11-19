import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api } from "../lib/api";
import { pct } from "../lib/format";
import { useBizDate } from "../lib/hooks";
import { useApp } from "../lib/store";
import { Badge, Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel } from "../components/ui";

interface AlertRow {
  id: number;
  level: string;
  route?: string;
  title: string;
  body?: string;
  read_at?: string | null;
  created_at?: string;
}

interface Owner {
  id: number;
  username: string;
  display_name: string;
}

interface RouteRow {
  route: string;
  deadline: string;
  enabled: number;
  owners: Owner[];
  lines: number;
  checked: number;
  rate: number | null;
  state: string;
  warehouse?: string | null;
  off_time?: string;
  lead_minutes?: number | null;
  warn_at?: string | null;
  template_name?: string;
}

interface TemplateLine {
  route: string;
  lead_minutes: number;
  warn_time?: string;
}

interface AlertTemplate {
  id: number;
  name: string;
  is_default: boolean;
  lines: TemplateLine[];
}

interface WarehouseRow {
  warehouse: string;
  lines: number;
  off_time?: string;
  template_id?: number | null;
}

interface RoutesData {
  rows: RouteRow[];
  users: Owner[];
  can_manage: boolean;
  lead_minutes: number;
  repeat_minutes: number;
  unread: number;
  default_off_time: string;
  default_template_id: number | null;
  warehouses: WarehouseRow[];
  templates: AlertTemplate[];
}

const STATE_TEXT: Record<string, { label: string; kind: string }> = {
  overdue: { label: "已超时", kind: "danger" },
  due_soon: { label: "临近", kind: "warn" },
  done: { label: "已完成", kind: "ok" },
  running: { label: "进行中", kind: "" },
  disabled: { label: "已停用", kind: "" },
  closed: { label: "非当日", kind: "" },
  no_data: { label: "无数据", kind: "" },
};

// 模板里「预警时间」按默认 17:30 下班换算，与「提前分钟」双向联动
const REFERENCE_MINUTES = 17 * 60 + 30;

function minutesOf(text: string): number {
  const [hour, minute] = text.split(":").map((part) => Number(part));
  if (!Number.isFinite(hour) || !Number.isFinite(minute)) return REFERENCE_MINUTES;
  return hour * 60 + minute;
}

function timeOf(minutes: number): string {
  const value = ((Math.round(minutes) % 1440) + 1440) % 1440;
  return `${String(Math.floor(value / 60)).padStart(2, "0")}:${String(value % 60).padStart(2, "0")}`;
}

export default function AlertsPage() {
  const date = useBizDate();
  const toast = useApp((state) => state.toast);
  const [editing, setEditing] = useState<{ route: RouteRow; users: Owner[] } | null>(null);
  const [enabled, setEnabled] = useState(true);
  const [owners, setOwners] = useState<number[]>([]);
  const [shiftDraft, setShiftDraft] = useState<Record<string, { off_time: string; template_id: number | null }>>({});
  const [tplOpen, setTplOpen] = useState(false);
  const [tplId, setTplId] = useState<number | null>(null);
  const [tplName, setTplName] = useState("");
  const [tplDefault, setTplDefault] = useState(false);
  const [tplLines, setTplLines] = useState<TemplateLine[]>([]);

  const messages = useQuery({
    queryKey: ["alerts", "list", date],
    queryFn: () =>
      api<{ rows: AlertRow[]; unread: number; unread_today?: number }>("/api/alerts", {
        query: { limit: 100, date },
      }),
    enabled: Boolean(date),
  });

  const routes = useQuery({
    queryKey: ["alert-routes", date],
    queryFn: () => api<RoutesData>("/api/alerts/routes", { query: { date } }),
    enabled: Boolean(date),
  });

  const refresh = () => {
    void messages.refetch();
    void routes.refetch();
  };

  const markAll = async () => {
    try {
      await api("/api/alerts/read", { method: "POST", body: { all: true } });
      refresh();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  const openEditor = (row: RouteRow, users: Owner[]) => {
    setEditing({ route: row, users });
    setEnabled(Boolean(row.enabled));
    setOwners((row.owners || []).map((owner) => owner.id));
  };

  const saveRoute = async () => {
    if (!editing) return;
    try {
      await api("/api/alerts/routes", {
        method: "PUT",
        body: { route: editing.route.route, enabled, owners },
      });
      toast(`已保存 ${editing.route.route}`, "ok");
      setEditing(null);
      void routes.refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  const shiftValue = (row: WarehouseRow) =>
    shiftDraft[row.warehouse] || {
      off_time: row.off_time || routes.data?.default_off_time || "17:30",
      template_id: row.template_id ?? null,
    };

  const setShift = (warehouse: string, patch: Partial<{ off_time: string; template_id: number | null }>) => {
    const current = shiftDraft[warehouse] || {
      off_time:
        routes.data?.warehouses.find((item) => item.warehouse === warehouse)?.off_time ||
        routes.data?.default_off_time ||
        "17:30",
      template_id:
        routes.data?.warehouses.find((item) => item.warehouse === warehouse)?.template_id ?? null,
    };
    setShiftDraft({ ...shiftDraft, [warehouse]: { ...current, ...patch } });
  };

  const saveShift = async (row: WarehouseRow) => {
    const draft = shiftValue(row);
    try {
      await api("/api/alerts/shift", {
        method: "PUT",
        body: {
          date,
          warehouse: row.warehouse,
          off_time: draft.off_time,
          template_id: draft.template_id,
        },
      });
      toast(`已保存 ${row.warehouse} 的下班时间`, "ok");
      setShiftDraft((prev) => {
        const next = { ...prev };
        delete next[row.warehouse];
        return next;
      });
      void routes.refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  const openTemplates = (template?: AlertTemplate) => {
    setTplOpen(true);
    if (template) {
      setTplId(template.id);
      setTplName(template.name);
      setTplDefault(template.is_default);
      setTplLines((template.lines || []).map((line) => ({ route: line.route, lead_minutes: line.lead_minutes })));
    } else {
      setTplId(null);
      setTplName("");
      setTplDefault(false);
      setTplLines([]);
    }
  };

  const switchTemplate = (id: number) => {
    const template = (routes.data?.templates || []).find((item) => item.id === id);
    if (template) openTemplates(template);
  };

  const setLineLead = (index: number, raw: number) => {
    const lead = Math.max(0, Math.min(240, Math.round(raw)));
    setTplLines((prev) => prev.map((line, i) => (i === index ? { ...line, lead_minutes: lead } : line)));
  };

  const addTemplateLine = () => {
    const used = new Set(tplLines.map((line) => line.route));
    const route = (routes.data?.rows || []).map((row) => row.route).find((item) => !used.has(item)) || "";
    setTplLines((prev) => [...prev, { route, lead_minutes: 30 }]);
  };

  const saveTemplate = async () => {
    if (!tplName.trim()) {
      toast("请填写模板名称", "err");
      return;
    }
    const seen = new Set<string>();
    const lines: { route: string; lead_minutes: number }[] = [];
    for (const line of tplLines) {
      const route = line.route.trim();
      if (seen.has(route)) {
        toast(`线路重复：${route || "兜底"}`, "err");
        return;
      }
      seen.add(route);
      lines.push({ route, lead_minutes: line.lead_minutes });
    }
    try {
      await api("/api/alerts/templates", {
        method: "PUT",
        body: { id: tplId, name: tplName.trim(), is_default: tplDefault, lines },
      });
      toast("预警模板已保存", "ok");
      setTplOpen(false);
      void routes.refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  const deleteTemplate = async () => {
    if (!tplId) return;
    if (!window.confirm(`删除模板「${tplName}」？`)) return;
    try {
      await api(`/api/alerts/templates/${tplId}`, { method: "DELETE" });
      toast("模板已删除", "ok");
      setTplOpen(false);
      void routes.refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  const routeRows = routes.data?.rows || [];
  const warehouses = routes.data?.warehouses || [];
  const templates = routes.data?.templates || [];
  const defaultTemplate = templates.find((item) => item.id === (routes.data?.default_template_id ?? null));
  const overdue = routeRows.filter((row) => row.state === "overdue").length;
  const soon = routeRows.filter((row) => row.state === "due_soon").length;

  return (
    <>
      <PageHead
        title="预警中心"
        sub="按仓库下班时间与线路预警模板提醒；临近/超时自动通知线路负责人（复核完成率 100% 视为完成）"
      >
        <button className="btn" onClick={markAll}>全部已读</button>
        <button className="btn" onClick={refresh}>刷新</button>
      </PageHead>

      <KpiBand cols={3}>
        <Kpi label="未读预警" value={routes.data?.unread ?? messages.data?.unread ?? 0} unit="条"
          sub={(routes.data?.unread ?? messages.data?.unread ?? 0) > 0 ? "点右上铃铛查看明细" : "全部已读"} />
        <Kpi label="超时线路" value={overdue} unit="条"
          sub={overdue > 0 ? "已完成复核的不计入" : "下班时间前全部完成"} warn={overdue > 0} />
        <Kpi label="监控线路" value={routeRows.length} unit="条"
          sub={`临近 ${soon} 条 · 默认模板「${defaultTemplate?.name || "标准模板"}」`} />
      </KpiBand>

      <Panel
        title="我的预警消息"
        sub={
          messages.data
            ? `当日 ${messages.data.rows.length} 条 · 未读 ${messages.data.unread_today ?? messages.data.unread} 条`
            : undefined
        }
        flush
      >
        {messages.isLoading && <Loading />}
        {messages.data && messages.data.rows.length === 0 && <Empty text="暂无消息" />}
        {messages.data && messages.data.rows.length > 0 && (
          <div className="table-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>级别</th>
                  <th>线路</th>
                  <th>内容</th>
                  <th>状态</th>
                </tr>
              </thead>
              <tbody>
                {messages.data.rows.map((row) => (
                  <tr key={row.id} className={row.read_at ? "" : "unread-row"}>
                    <td className="nowrap">{row.created_at || ""}</td>
                    <td>
                      <Badge kind={row.level === "danger" ? "danger" : "warn"}>
                        {row.level === "danger" ? "超时" : "临近"}
                      </Badge>
                    </td>
                    <td>{row.route || ""}</td>
                    <td>
                      {row.title}
                      <div className="small muted">{row.body || ""}</div>
                    </td>
                    <td>{row.read_at ? "已读" : "未读"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {routes.data?.can_manage && (
        <div style={{ marginTop: 14 }}>
          <Panel
            title="今日仓库下班时间"
            sub="下班时间每天可变（正常 17:30，加班可改）；线路取当日行数最多的仓库，再按模板提前预警"
            flush
          >
            <div className="table-wrap">
              <table className="tbl">
                <thead>
                  <tr>
                    <th>仓库</th>
                    <th className="num">今日行数</th>
                    <th>下班时间</th>
                    <th>预警模板</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {warehouses.map((row) => {
                    const draft = shiftValue(row);
                    return (
                      <tr key={row.warehouse}>
                        <td>{row.warehouse}</td>
                        <td className="num">{row.lines}</td>
                        <td>
                          <input
                            className="input"
                            type="time"
                            value={draft.off_time}
                            onChange={(event) => setShift(row.warehouse, { off_time: event.target.value })}
                            style={{ width: 110 }}
                          />
                        </td>
                        <td>
                          <select
                            className="input"
                            value={draft.template_id ?? ""}
                            onChange={(event) =>
                              setShift(row.warehouse, {
                                template_id: event.target.value === "" ? null : Number(event.target.value),
                              })
                            }
                            style={{ minWidth: 140 }}
                          >
                            <option value="">默认模板</option>
                            {templates.map((template) => (
                              <option key={template.id} value={template.id}>
                                {template.name}
                                {template.is_default ? "（默认）" : ""}
                              </option>
                            ))}
                          </select>
                        </td>
                        <td>
                          <button className="btn btn-sm" onClick={() => saveShift(row)}>保存</button>
                        </td>
                      </tr>
                    );
                  })}
                  {warehouses.length === 0 && (
                    <tr><td colSpan={5}><Empty text="当日还没有作业仓库" /></td></tr>
                  )}
                </tbody>
              </table>
            </div>
          </Panel>

          <div style={{ marginTop: 14 }}>
            <Panel
              title="线路下班时间与负责人"
              sub={`按「仓库下班时间 − 提前分钟」提醒；超时后每 ${routes.data.repeat_minutes} 分钟重复`}
              actions={
                <button className="btn btn-sm" onClick={() => openTemplates()}>
                  管理预警模板
                </button>
              }
              flush
            >
              <div className="table-wrap">
                <table className="tbl">
                  <thead>
                    <tr>
                      <th>线路</th>
                      <th>主仓</th>
                      <th>下班时间</th>
                      <th>预警时间</th>
                      <th>负责人</th>
                      <th className="num">行数</th>
                      <th className="num">已复核</th>
                      <th className="num">完成率</th>
                      <th>状态</th>
                      <th>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {routeRows.map((row) => {
                      const stateInfo = STATE_TEXT[row.state] || { label: "-", kind: "" };
                      const names = (row.owners || []).map((owner) => owner.display_name || owner.username).join("、")
                        || "未指定（兜底管理员）";
                      return (
                        <tr key={row.route}>
                          <td>{row.route}</td>
                          <td>{row.warehouse || "-"}</td>
                          <td className="nowrap">{row.off_time || "-"}</td>
                          <td className="nowrap">
                            {row.warn_at || "-"}
                            {row.lead_minutes !== null && row.lead_minutes !== undefined && (
                              <div className="small muted">提前 {row.lead_minutes} 分钟</div>
                            )}
                          </td>
                          <td>{names}</td>
                          <td className="num">{row.lines}</td>
                          <td className="num">{row.checked}</td>
                          <td className="num">{row.rate === null || row.rate === undefined ? "-" : pct(row.rate)}</td>
                          <td>{stateInfo.kind ? <Badge kind={stateInfo.kind}>{stateInfo.label}</Badge> : stateInfo.label}</td>
                          <td>
                            <button className="btn btn-sm btn-ghost" onClick={() => openEditor(row, routes.data!.users)}>
                              编辑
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
        </div>
      )}

      {editing && (
        <Modal
          title={`线路预警设置 · ${editing.route.route}`}
          onClose={() => setEditing(null)}
          footer={
            <>
              <button className="btn" onClick={() => setEditing(null)}>取消</button>
              <button className="btn btn-primary" onClick={saveRoute}>保存</button>
            </>
          }
        >
          <div className="field">
            <label>主仓 / 下班时间</label>
            <div className="small muted">
              {editing.route.warehouse || "未识别"} · {editing.route.off_time || "-"} ·{" "}
              模板「{editing.route.template_name || "标准模板"}」 · 提前 {editing.route.lead_minutes ?? 30} 分钟
              （预警 {editing.route.warn_at || "-"}）
            </div>
            <div className="small muted">下班时间与模板在页面顶部「今日仓库下班时间」中调整。</div>
          </div>
          <div className="field">
            <label>启用预警</label>
            <label className="check">
              <input type="checkbox" checked={enabled} onChange={(event) => setEnabled(event.target.checked)} /> 启用
            </label>
          </div>
          <div className="field">
            <label>负责人（可多选）</label>
            {editing.users.map((user) => (
              <label key={user.id} className="check" style={{ display: "flex" }}>
                <input
                  type="checkbox"
                  checked={owners.includes(user.id)}
                  onChange={(event) =>
                    setOwners(event.target.checked ? [...owners, user.id] : owners.filter((id) => id !== user.id))
                  }
                />
                {user.display_name}（{user.username}）
              </label>
            ))}
          </div>
        </Modal>
      )}

      {tplOpen && (
        <Modal
          title="预警模板"
          onClose={() => setTplOpen(false)}
          footer={
            <>
              {tplId && (
                <button className="btn" onClick={deleteTemplate} style={{ marginRight: "auto" }}>
                  删除模板
                </button>
              )}
              <button className="btn" onClick={() => setTplOpen(false)}>取消</button>
              <button className="btn btn-primary" onClick={saveTemplate}>保存</button>
            </>
          }
        >
          <div className="field">
            <label>选择模板</label>
            <div className="row" style={{ gap: 8 }}>
              <select
                className="input"
                value={tplId ?? ""}
                onChange={(event) => {
                  if (event.target.value === "") openTemplates();
                  else switchTemplate(Number(event.target.value));
                }}
              >
                <option value="">新建模板</option>
                {templates.map((template) => (
                  <option key={template.id} value={template.id}>
                    {template.name}
                    {template.is_default ? "（默认）" : ""}
                  </option>
                ))}
              </select>
              <button className="btn btn-sm" onClick={() => openTemplates()}>新建</button>
            </div>
          </div>
          <div className="field">
            <label>模板名称</label>
            <input
              className="input"
              value={tplName}
              onChange={(event) => setTplName(event.target.value)}
              placeholder="如：正常下班 / 加班到 20:30"
            />
          </div>
          <div className="field">
            <label className="check">
              <input
                type="checkbox"
                checked={tplDefault}
                onChange={(event) => setTplDefault(event.target.checked)}
              />
              设为默认模板（仓库当天未单独选择时使用）
            </label>
          </div>
          <div className="field">
            <label>逐条线路设置（预警时间按默认 17:30 下班换算，与提前分钟联动）</label>
            <div className="table-wrap">
              <table className="tbl">
                <thead>
                  <tr>
                    <th>线路</th>
                    <th>预警时间</th>
                    <th>提前分钟</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {tplLines.map((line, index) => (
                    <tr key={`${line.route}-${index}`}>
                      <td>
                        <select
                          className="input"
                          value={line.route}
                          onChange={(event) =>
                            setTplLines((prev) =>
                              prev.map((item, i) => (i === index ? { ...item, route: event.target.value } : item)),
                            )
                          }
                        >
                          <option value="">兜底（未单独配置的线路）</option>
                          {routeRows.map((row) => (
                            <option key={row.route} value={row.route}>{row.route}</option>
                          ))}
                        </select>
                      </td>
                      <td>
                        <input
                          className="input"
                          type="time"
                          value={timeOf(REFERENCE_MINUTES - line.lead_minutes)}
                          onChange={(event) => {
                            const lead = REFERENCE_MINUTES - minutesOf(event.target.value);
                            setLineLead(index, lead);
                          }}
                          style={{ width: 110 }}
                        />
                      </td>
                      <td>
                        <input
                          className="input"
                          type="number"
                          min={0}
                          max={240}
                          value={line.lead_minutes}
                          onChange={(event) => setLineLead(index, Number(event.target.value))}
                          style={{ width: 90 }}
                        />
                      </td>
                      <td>
                        <button
                          className="btn btn-sm btn-ghost"
                          onClick={() => setTplLines((prev) => prev.filter((_, i) => i !== index))}
                        >
                          删除
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="row" style={{ marginTop: 8, gap: 8 }}>
              <button className="btn btn-sm" onClick={addTemplateLine}>添加线路</button>
              <span className="small muted">实际触发 = 今日下班时间 − 提前分钟；提前 0 分钟表示不提前提醒。</span>
            </div>
          </div>
        </Modal>
      )}
    </>
  );
}
