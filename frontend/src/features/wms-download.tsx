import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { queryClient } from "../lib/query";
import { hasPerm, useApp } from "../lib/store";
import { Badge, ConfirmDialog, Empty, Loading, Modal, Panel } from "../components/ui";
import { PageConfigModal, TaskCard } from "./wms-task";
import { toTaskConfig, WmsConfig, WmsLastRun, WmsState, WmsTaskConfig } from "./wms-types";

interface WmsForm {
  url: string;
  deliverDir: string;
  tasks: WmsTaskConfig[];
}

const DEFAULT_MENU = "出库流程节点时间跟踪";

function toForm(cfg: WmsConfig): WmsForm {
  const fallbackMenu = cfg.tasks?.[0]?.page?.menuItemText || DEFAULT_MENU;
  const rawTasks = cfg.tasks && cfg.tasks.length
    ? cfg.tasks
    : [{
      id: "default",
      name: "默认任务",
      enabled: true,
      page: { menuItemText: fallbackMenu },
      dateMode: cfg.dateMode || "today",
      fixedDate: cfg.fixedDate || "",
      relativeDays: cfg.relativeDays ?? 0,
      rangeStartDays: cfg.rangeStartDays ?? -3,
      rangeEndDays: cfg.rangeEndDays ?? 1,
      schedule: cfg.schedule || {},
    }];
  return {
    url: cfg.url || "",
    deliverDir: cfg.deliverDir || "",
    tasks: rawTasks.map((task, index) => toTaskConfig(task, index, fallbackMenu)),
  };
}

function nextTaskId(tasks: WmsTaskConfig[]): string {
  let index = tasks.length + 1;
  const used = new Set(tasks.map((task) => task.id));
  while (used.has(`task-${index}`)) index += 1;
  return `task-${index}`;
}

const TASK_ID_RE = /^[a-z0-9][a-z0-9_-]{0,31}$/;
const TIME_RE = /^(?:[01]\d|2[0-3]):[0-5]\d$/;

function minutesOf(value: string): number {
  const [hour, minute] = value.split(":").map(Number);
  return hour * 60 + minute;
}

function nextDailyTime(tasks: WmsTaskConfig[]): string {
  const used = new Set<string>();
  tasks.forEach((task) => {
    if (task.schedule?.mode === "daily") {
      (task.schedule.times || []).forEach((time) => used.add(time));
    }
  });
  let minutes = 21 * 60 + 30;
  while (used.has(`${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`)) {
    minutes += 10;
    if (minutes >= 23 * 60 + 60) {
      minutes = 21 * 60 + 30;
      break;
    }
  }
  return `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;
}

function taskProblem(task: WmsTaskConfig): string | null {
  const label = `任务「${task.name.trim() || task.id}」`;
  if (!TASK_ID_RE.test(task.id)) return `${label} 的 id 不合法（只能用小写字母、数字、-、_）`;
  if (!task.name.trim()) return `${label} 的任务名不能为空`;
  if (!task.page?.menuItemText?.trim() && !task.page?.queryUrl?.trim()) {
    return `${label} 需要填写页面菜单或页面地址`;
  }
  if (task.dateMode === "fixed" && !/^\d{4}-\d{2}-\d{2}$/.test(task.fixedDate || "")) {
    return `${label} 的固定日期格式应为 YYYY-MM-DD`;
  }
  if (task.dateMode === "range") {
    const start = Number(task.rangeStartDays ?? -3);
    const end = Number(task.rangeEndDays ?? 1);
    if (!Number.isInteger(start) || !Number.isInteger(end)) return `${label} 的区间天数必须是整数`;
    if (start < -30 || start > 30 || end < -30 || end > 30) return `${label} 的区间天数需在 -30 到 30 之间`;
    if (start > end) return `${label} 的区间开始不能晚于结束`;
  }
  const schedule = task.schedule || {};
  if (schedule.mode === "daily") {
    const times = (schedule.times || []).filter(Boolean);
    if (!times.length || times.length > 10) return `${label} 需要 1–10 个每天时间点`;
    const bad = times.find((time) => !TIME_RE.test(time));
    if (bad) return `${label} 的时间点「${bad}」格式不正确（HH:MM）`;
  } else {
    const interval = Number(schedule.intervalMinutes ?? 10);
    if (!Number.isInteger(interval) || interval < 1 || interval > 1440) {
      return `${label} 的间隔分钟需为 1–1440`;
    }
    const start = schedule.startTime || "08:00";
    const end = schedule.endTime || "21:00";
    if (!TIME_RE.test(start) || !TIME_RE.test(end)) return `${label} 的开始/结束时间格式不正确`;
    if (minutesOf(end) <= minutesOf(start)) return `${label} 的结束时间必须晚于开始时间`;
  }
  return null;
}

function validateForm(form: WmsForm): string | null {
  if (!form.url.trim()) return "请填写 WMS 地址";
  if (!/^https?:\/\//i.test(form.url.trim())) return "WMS 地址必须以 http:// 或 https:// 开头";
  if (!form.deliverDir.trim()) return "请填写下载目录";
  if (!form.tasks.length) return "至少需要一个下载任务";
  const ids = new Set<string>();
  for (const task of form.tasks) {
    const problem = taskProblem(task);
    if (problem) return problem;
    if (ids.has(task.id)) return `任务 id「${task.id}」重复`;
    ids.add(task.id);
  }
  return null;
}

function statusText(data: WmsState): string {
  if (data.host && data.host.windows === false) {
    const parts = ["线上服务器：仅查看"];
    if (data.latest && data.latest.file) parts.push("最近导入 " + (data.latest.file.imported_at || ""));
    return parts.join(" · ");
  }
  const task = data.task || {};
  const tasks = task.tasks || [];
  const last = data.lastRun || {};
  const parts: string[] = [`${tasks.length} 个任务`];
  if (task.legacy) parts.push("旧任务待清理");
  const installed = tasks.filter((item) => item.installed).length;
  parts.push(`已安装 ${installed}`);
  if (task.nextRun) parts.push("下次 " + task.nextRun);
  if (last.running) parts.push("当前运行中");
  else if (last.exitCode === 0) parts.push("最近：成功");
  else if (last.exitCode !== undefined && last.exitCode !== null) parts.push("最近：失败");
  else parts.push("最近：暂无运行");
  if (task.lastResult !== undefined && task.lastResult !== null) parts.push("任务结果 " + task.lastResult);
  if (task.needs_reinstall) parts.push("启动器缺失，请重新应用定时任务");
  if (data.latest && data.latest.file) parts.push("最近文件 " + (data.latest.file.imported_at || ""));
  return parts.join(" · ");
}

export default function WmsPanel() {
  const me = useApp((state) => state.me);
  const toast = useApp((state) => state.toast);
  const canScan = hasPerm(me, "action.scan");

  const state = useQuery({
    queryKey: ["wms-state"],
    queryFn: () => api<WmsState>("/api/wms-download", { query: { tail: 120 } }),
  });

  const [form, setForm] = useState<WmsForm | null>(null);
  const inited = useRef(false);
  useEffect(() => {
    if (state.data && !inited.current) {
      inited.current = true;
      setForm(toForm(state.data.config || {}));
    }
  }, [state.data]);

  const [busy, setBusy] = useState(false);
  const [hint, setHint] = useState("");
  const [confirmDialog, setConfirmDialog] = useState<{
    title: string;
    impact: string;
    confirmLabel: string;
    danger?: boolean;
    action: () => void | Promise<void>;
  } | null>(null);
  const [logsOpen, setLogsOpen] = useState(false);
  const [tokenOpen, setTokenOpen] = useState(false);
  const [token, setToken] = useState("");
  const [pageIndex, setPageIndex] = useState<number | null>(null);

  const logs = useQuery({
    queryKey: ["wms-logs"],
    queryFn: () => api<{ run: string }>("/api/wms-download/log", { query: { tail: 200 } }),
    enabled: logsOpen,
  });

  const setField = (patch: Partial<WmsForm>) =>
    setForm((prev) => (prev ? { ...prev, ...patch } : prev));

  const updateTask = (index: number, patch: Partial<WmsTaskConfig>) => {
    setForm((prev) => prev
      ? { ...prev, tasks: prev.tasks.map((task, i) => (i === index ? { ...task, ...patch } : task)) }
      : prev);
  };

  const updateSchedule = (index: number, patch: Partial<WmsTaskConfig["schedule"]>) => {
    setForm((prev) => prev
      ? {
        ...prev,
        tasks: prev.tasks.map((task, i) => (i === index ? { ...task, schedule: { ...task.schedule, ...patch } } : task)),
      }
      : prev);
  };

  const addTask = () => {
    if (!form) return;
    const fallbackMenu = form.tasks[0]?.page?.menuItemText || DEFAULT_MENU;
    const id = nextTaskId(form.tasks);
    const task = toTaskConfig({
      id,
      name: `任务 ${form.tasks.length + 1}`,
      enabled: true,
      page: { menuItemText: fallbackMenu },
      dateMode: "today",
      fixedDate: "",
      rangeStartDays: -3,
      rangeEndDays: 1,
      relativeDays: 0,
      schedule: {
        mode: "daily",
        times: [nextDailyTime(form.tasks)],
        intervalMinutes: 10,
        startTime: "08:00",
        endTime: "21:00",
      },
    }, form.tasks.length, fallbackMenu);
    setField({ tasks: [...form.tasks, task] });
  };

  const removeTask = (index: number) => {
    if (!form) return;
    if (form.tasks.length <= 1) {
      toast("至少保留一个下载任务", "warn");
      return;
    }
    const task = form.tasks[index];
    setConfirmDialog({
      title: `删除任务「${task.name || task.id}」？`,
      impact: "任务会从当前配置中移除，点击「保存配置」后生效；已下载文件和日志不受影响。",
      confirmLabel: "删除任务",
      danger: true,
      action: () => setField({ tasks: form.tasks.filter((_, i) => i !== index) }),
    });
  };

  const saveConfig = async (silent: boolean): Promise<WmsState> => {
    if (!form) throw new Error("表单尚未加载");
    const problem = validateForm(form);
    if (problem) throw new Error(problem);
    const formIds = form.tasks.map((task) => task.id).sort().join(",");
    const saved = await api<WmsState>("/api/wms-download/config", {
      method: "PUT",
      body: {
        url: form.url.trim(),
        deliverDir: form.deliverDir.trim(),
        tasks: form.tasks.map((task) => ({
          ...task,
          name: task.name.trim() || task.id,
          page: {
            ...(task.page || {}),
            menuItemText: (task.page?.menuItemText || "").trim(),
          },
        })),
      },
    });
    const savedIds = (saved.config?.tasks || []).map((task) => task.id).sort().join(",");
    if (saved.config?.schema !== 2 || savedIds !== formIds) {
      throw new Error("看板后端未加载多任务版本（配置未保存），请重启看板服务后再试");
    }
    if (!silent) toast("WMS 配置已保存", "ok");
    void state.refetch();
    return saved;
  };

  const onSave = async () => {
    setBusy(true);
    try {
      await saveConfig(false);
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setBusy(false);
    }
  };

  const applySchedule = async (action: "install" | "remove") => {
    setBusy(true);
    try {
      if (action === "install") {
        const saved = await saveConfig(true);
        if (saved.config?.schema !== 2) {
          throw new Error("看板后端未加载多任务版本（配置未保存），请重启看板服务后再试");
        }
      }
      await api<{ state?: WmsState }>("/api/wms-download/schedule", { method: "POST", body: { action } });
      toast(action === "install" ? "全部定时任务已应用" : "全部定时任务已移除", "ok");
      void state.refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setBusy(false);
    }
  };

  const onRemoveAll = () => {
    setConfirmDialog({
      title: "移除全部 WMS 定时任务？",
      impact: "会移除 Windows 下载机上的全部旧 WMS 定时任务；已保存配置和已下载文件不受影响。",
      confirmLabel: "移除全部",
      danger: true,
      action: () => applySchedule("remove"),
    });
  };

  const stopRun = async () => {
    setBusy(true);
    try {
      await api("/api/wms-download/run/stop", { method: "POST" });
      toast("已停止当前下载", "ok");
      void state.refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setBusy(false);
    }
  };

  const runDownload = async (task: WmsTaskConfig) => {
    if (!form) return;
    setBusy(true);
    setHint(`正在下载「${task.name || task.id}」，请稍候…`);
    try {
      await saveConfig(true);
      await api("/api/wms-download/run", { method: "POST", body: { date: "", taskId: task.id } });
      const deadline = Date.now() + 180000;
      let status: WmsLastRun | null = null;
      while (Date.now() < deadline) {
        await new Promise<void>((resolve) => window.setTimeout(() => resolve(), 2500));
        const run = await api<{ run: WmsLastRun }>("/api/wms-download/run");
        status = run.run || {};
        if (!status.running) break;
        const started = Date.parse(status.startedAt || new Date().toISOString());
        setHint(`正在下载「${task.name || task.id}」（${Math.round((Date.now() - started) / 1000)}s）…`);
      }
      if (status && status.running) {
        setHint("仍在运行，请稍后在日志查看");
        toast("下载仍在运行", "warn");
      } else if (status && status.exitCode === 0) {
        const sync = state.data?.config?.serverSync;
        const uploaded = Boolean(sync?.enabled && sync.transport === "http");
        if (uploaded) {
          setHint("已完成；文件已由下载机上传并即时入库，无需重复扫描");
        } else {
          setHint("已完成，正在扫描导入…");
          await api("/api/scan", { method: "POST" }).catch(() => {});
        }
        void queryClient.invalidateQueries();
        toast(`「${task.name || task.id}」下载完成`, "ok");
        void state.refetch();
      } else {
        setHint("失败，请查看日志");
        toast("WMS 下载失败，请查看日志", "err");
        void state.refetch();
      }
    } catch (error) {
      setHint("");
      toast((error as Error).message, "err");
    } finally {
      setBusy(false);
    }
  };

  const syncNow = async () => {
    setBusy(true);
    setHint("正在把交付目录的文件补传到服务器…");
    try {
      const result = await api<{ output?: string }>("/api/wms-download/sync", { method: "POST" });
      const tail = (result.output || "").trim().split("\n").slice(-1)[0] || "同步完成";
      setHint(tail);
      toast("已补传服务器", "ok");
      void state.refetch();
    } catch (error) {
      setHint("");
      toast((error as Error).message, "err");
    } finally {
      setBusy(false);
    }
  };

  const rotateToken = async () => {
    setBusy(true);
    try {
      const result = await api<{ token: string; created_at?: string }>("/api/wms-download/ingest-token", {
        method: "POST",
      });
      setToken(result.token);
      setTokenOpen(true);
      void state.refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setBusy(false);
    }
  };

  const requestRotate = () => {
    setConfirmDialog({
      title: data?.ingest?.configured ? "重置上传令牌？" : "生成上传令牌？",
      impact: "生成新令牌后，旧的下载机会立刻失效，需要把新令牌填到它的 secrets.local.json。",
      confirmLabel: "继续",
      danger: Boolean(data?.ingest?.configured),
      action: () => rotateToken(),
    });
  };

  const data = state.data;
  const cfg = data?.config || {};
  const task = data?.task || {};
  const latestFile = data?.latest?.file;
  const lastText = (data?.lastSummary || "").replace(/^\[[^\]]+\]\s*/, "");
  const taskStates = new Map((task.tasks || []).map((item) => [item.id, item]));
  const localHost = data?.host?.windows !== false;
  const editable = canScan && localHost;
  const installedAny = Boolean(task.installed || task.legacy);
  const savedForm = data ? toForm(data.config || {}) : null;
  const dirty = Boolean(form && savedForm && JSON.stringify(form) !== JSON.stringify(savedForm));

  return (
    <>
      <Panel
        title="WMS 自动下载（应急备用）"
        sub={data ? statusText(data) : "加载中…"}
        actions={
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {dirty && <Badge kind="warn">有未保存修改</Badge>}
            {!canScan && <span className="small muted">只读（缺少扫描权限）</span>}
          </div>
        }
      >
        {state.isLoading && <Loading text="加载 WMS 状态" />}
        {state.error && (
          <Empty
            text={(state.error as Error).message}
            action={<button className="btn btn-sm" onClick={() => void state.refetch()}>重试</button>}
          />
        )}
        {data && form && (
          <>
            {data.legacyBlocked && (
              <div className="small" style={{ marginBottom: 10, padding: "8px 10px", borderRadius: 6,
                background: "rgba(180, 83, 9, 0.10)", border: "1px solid rgba(180, 83, 9, 0.35)" }}>
                旧 WMS 自动下载已停用并作为应急备用保留：WMWHSE1 已有 DM 权威数据，旧文件导入会被跳过，也不再允许重新安装或立即运行旧下载任务。
                DM 正常时请保持停用，禁止与 DM 同时写入同一仓库；仅在确认 DM 长时间不可用时按《DM 故障应急回退旧 WMS 下载 SOP》由管理员切换。
              </div>
            )}
            {!localHost && (
              <div className="small muted" style={{ marginBottom: 10 }}>
                当前是线上服务器（Linux）：WMS 下载只能在装了 aTrust 的 Windows 下载机上执行，这里只能查看状态、
                生成上传令牌与查看日志。下载机把文件上传到 <code>/api/ingest/upload</code> 后，
                服务器落到 <code>/opt/work-atlas/share</code> 并立即入库。
              </div>
            )}
            <div className="small muted" style={{ marginBottom: 10 }}>
              登录方式：{cfg.loginMode || "aTrust SSO / 复用已登录会话"}
              {" · "}
              {cfg.serverSync?.enabled
                ? cfg.serverSync.transport === "scp"
                  ? `服务器同步：scp ${cfg.serverSync.target}:${cfg.serverSync.remoteDir}`
                  : `服务器同步：上传入库 ${cfg.serverSync.url || ""}/api/ingest/upload`
                : "服务器同步：未配置（仅交付到本机/共享盘）"}
              {" · "}
              {latestFile
                ? `最近导入：${latestFile.name || ""} · ${num(latestFile.rows)} 行 · ${latestFile.imported_at || ""}`
                : "还没有导入过出库文件"}
              {lastText ? ` · 最近日志：${lastText.slice(0, 120)}` : ""}
            </div>
            <div className="small muted" style={{ marginBottom: 10 }}>
              上传令牌：
              {data.ingest?.configured ? (
                <>
                  已配置（生成于 {data.ingest.created_at || "未知"}）
                  {data.ingest.last_upload_at ? ` · 最近上传 ${data.ingest.last_upload_name || ""} ${data.ingest.last_upload_at}` : ""}
                </>
              ) : (
                "未配置，下载机还无法上传"
              )}
              {" · "}
              下载机把文件 POST 到 <code>/api/ingest/upload</code>，服务器落盘后立即扫描入库，无需等 60 秒。
            </div>
            <div className="grid cols-2">
              <div className="field">
                <label>WMS 地址</label>
                <input className="input" value={form.url} disabled={!editable}
                  onChange={(event) => setField({ url: event.target.value })} />
              </div>
              <div className="field">
                <label>下载目录</label>
                <input className="input" value={form.deliverDir} disabled={!editable}
                  onChange={(event) => setField({ deliverDir: event.target.value })} />
              </div>
            </div>

            <div className="wms-tasks">
              {form.tasks.map((item, index) => (
                <TaskCard
                  key={`${item.id}-${index}`}
                  task={item}
                  state={taskStates.get(item.id)}
                  editable={editable}
                  busy={busy}
                  onChange={(patch) => updateTask(index, patch)}
                  onScheduleChange={(patch) => updateSchedule(index, patch)}
                  onRemove={() => removeTask(index)}
                  onRun={() => void runDownload(item)}
                  onEditPage={() => setPageIndex(index)}
                />
              ))}
            </div>

            <div className="toolbar" style={{ marginTop: 2 }}>
              <button className="btn" disabled={!editable || busy} onClick={addTask}>新增任务</button>
              <button className="btn btn-primary" disabled={!editable || busy || !dirty} onClick={() => void onSave()}>
                保存配置
              </button>
              <button className="btn" disabled={!editable || busy} onClick={() => void applySchedule("install")}>
                应用全部任务
              </button>
              <button className="btn btn-ghost" disabled={!editable || busy || !installedAny} onClick={() => void onRemoveAll()}>
                移除全部任务
              </button>
              <button className="btn" disabled={!editable || !cfg.serverSync?.enabled || busy}
                onClick={() => void syncNow()}>
                补传服务器
              </button>
              <button className="btn" disabled={!editable || !data.lastRun?.running || busy} onClick={() => void stopRun()}>
                停止下载
              </button>
              <button className="btn btn-ghost" onClick={() => setLogsOpen(true)}>查看日志</button>
              <button className="btn btn-ghost" disabled={!canScan || busy}
                onClick={requestRotate}>
                {data.ingest?.configured ? "重置上传令牌" : "生成上传令牌"}
              </button>
              <span className="small muted" aria-live="polite">{hint}</span>
            </div>
          </>
        )}
      </Panel>

      {pageIndex !== null && form?.tasks[pageIndex] && (
        <PageConfigModal
          task={form.tasks[pageIndex]}
          onClose={() => setPageIndex(null)}
          onSave={(page) => {
            updateTask(pageIndex, { page });
            setPageIndex(null);
          }}
        />
      )}

      {tokenOpen && (
        <Modal
          title="上传令牌"
          onClose={() => setTokenOpen(false)}
          footer={<button className="btn btn-sm" onClick={() => setTokenOpen(false)}>已复制，关闭</button>}
        >
          <div className="small muted" style={{ marginBottom: 6 }}>
            令牌只显示这一次。把它填到下载机 <code>tools/wms_download/secrets.local.json</code> 的
            <code> dashboardToken</code> 字段，下载机就能用 <code>POST /api/ingest/upload</code> 直接上传入库。
          </div>
          <pre className="wms-log" style={{ userSelect: "all" }}>{token}</pre>
        </Modal>
      )}

      {logsOpen && (
        <Modal
          title="WMS 下载日志"
          wide
          onClose={() => setLogsOpen(false)}
          footer={<button className="btn btn-sm" onClick={() => void logs.refetch()}>刷新</button>}
        >
          <div className="small muted" style={{ marginBottom: 6 }}>最近运行日志（尾部 200 行）</div>
          {logs.isLoading && <Loading text="加载日志" />}
          {logs.error && (
            <Empty
              text={(logs.error as Error).message}
              action={<button className="btn btn-sm" onClick={() => void logs.refetch()}>重试</button>}
            />
          )}
          {logs.data && <pre className="wms-log">{logs.data.run || "（暂无）"}</pre>}
        </Modal>
      )}
      {confirmDialog && (
        <ConfirmDialog
          title={confirmDialog.title}
          impact={confirmDialog.impact}
          danger={confirmDialog.danger}
          confirmLabel={confirmDialog.confirmLabel}
          onCancel={() => setConfirmDialog(null)}
          onConfirm={() => {
            const action = confirmDialog.action;
            setConfirmDialog(null);
            void action();
          }}
        />
      )}
    </>
  );
}
