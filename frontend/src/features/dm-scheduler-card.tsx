import { useEffect, useRef, useState } from "react";

import { Badge, Panel } from "../components/ui";
import { api, ApiError } from "../lib/api";
import { useApp } from "../lib/store";

export interface SchedulerConfig {
  version: number;
  enabled: boolean;
  warehouse?: string;
  active_start?: string;
  active_end?: string;
  /** v1 字段；v2 配置由各仓 ship/receipt.window_days 代替，服务端不返回该字段。 */
  rolling_days?: {
    ship_tracking: number;
    receipt_putaway: number;
  };
  workers: number;
  schedule_utc_offset: string;
  /** v2（多仓）字段；v1 配置不存在。 */
  phase_count?: number;
  warehouses?: SchedulerWarehouseConfig[];
}

export interface SchedulerWarehouseConfig {
  code: string;
  enabled: boolean;
  phase: number;
  active_start: string;
  active_end: string;
  ship: { interval_min: number; window_days: number };
  receipt: { interval_min: number; offset_ticks: number; window_days: number };
}

export interface SchedulerEnvelope {
  configured: boolean;
  revision: number;
  updated_at: string | null;
  updated_by: string | null;
  config: SchedulerConfig | null;
  executor?: SchedulerExecutor;
}

export interface SchedulerExecutor {
  mode: "auto" | "manual";
  node_id: string | null;
}

interface WarehouseOption {
  code: string;
  name: string;
  enabled: number;
}

interface QueryOption {
  code: string;
  title: string;
  max_window_days: number;
}

function initialConfig(envelope: SchedulerEnvelope, warehouses: WarehouseOption[]): SchedulerConfig {
  if (envelope.config) return envelope.config;
  const firstEnabled = warehouses.find((item) => item.enabled);
  return {
    version: 1,
    enabled: false,
    warehouse: firstEnabled?.code || "",
    active_start: "08:05",
    active_end: "20:05",
    rolling_days: { ship_tracking: 3, receipt_putaway: 5 },
    workers: 2,
    schedule_utc_offset: "+08:00",
  };
}

function fingerprint(config: SchedulerConfig): string {
  if (config.version === 2) {
    return JSON.stringify([
      config.version,
      config.enabled,
      config.schedule_utc_offset,
      config.workers,
      config.phase_count,
      config.warehouses || [],
    ]);
  }
  return JSON.stringify([
    config.version,
    config.enabled,
    config.warehouse,
    config.active_start,
    config.active_end,
    config.rolling_days?.ship_tracking ?? null,
    config.rolling_days?.receipt_putaway ?? null,
    config.workers,
    config.schedule_utc_offset,
  ]);
}

export interface DmSyncStateRow {
  query_code: string;
  warehouse_code: string;
  last_attempt_at: string | null;
  last_success_at: string | null;
  last_error: string | null;
  consecutive_failures: number;
  last_run_id: string | null;
  updated_at: string | null;
}

function nextRunText(config: SchedulerConfig, serverNow: string): string {
  if (!config.enabled) return "未启用";
  if (config.version === 2) return "各仓按自己的时段/间隔执行（相位错峰，每 5 分钟检查一次）";
  if (!config.warehouse) return "未选择仓库";
  const base = Date.parse(serverNow.replace(" ", "T") + "+08:00");
  if (Number.isNaN(base)) return "每 5 分钟由下载机拉取";
  const offset = Number(config.schedule_utc_offset.slice(0, 3)) * 60 +
    Number(config.schedule_utc_offset.slice(0, 1) + config.schedule_utc_offset.slice(4, 6));
  const shift = Number.isFinite(offset) ? offset : 480;
  const inTz = (ms: number) => new Date(ms + shift * 60000);
  const mins = (value: string | undefined, fallback: number) => {
    const match = /^(\d{2}):(\d{2})$/.exec(value || "");
    return match ? Number(match[1]) * 60 + Number(match[2]) : fallback;
  };
  const start = mins(config.active_start, 8 * 60 + 5);
  const end = mins(config.active_end, 20 * 60 + 5);
  const nowDate = inTz(base);
  const nowMin = nowDate.getUTCHours() * 60 + nowDate.getUTCMinutes();
  let target: Date;
  if (nowMin >= start && nowMin <= end) {
    const next = Math.ceil((nowMin + 1) / 5) * 5;
    if (next <= end) {
      target = new Date(base + (next - nowMin - nowDate.getUTCSeconds() / 60) * 60000);
    } else {
      target = new Date(base + (1440 - nowMin + start) * 60000);
    }
  } else if (nowMin < start) {
    target = new Date(base + (start - nowMin - nowDate.getUTCSeconds() / 60) * 60000);
  } else {
    target = new Date(base + (1440 - nowMin + start) * 60000);
  }
  return target.toISOString().slice(11, 16) + `（${config.schedule_utc_offset}）· 每 5 分钟一轮`;
}

export function DmSchedulerCard({
  envelope,
  warehouses,
  queries,
  dmState,
  serverNow,
  onSaved,
}: {
  envelope: SchedulerEnvelope;
  warehouses: WarehouseOption[];
  queries: QueryOption[];
  dmState: DmSyncStateRow[];
  serverNow: string;
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const [config, setConfig] = useState<SchedulerConfig>(() => initialConfig(envelope, warehouses));
  const [baseConfig, setBaseConfig] = useState<SchedulerConfig>(() => envelope.config ?? initialConfig(envelope, warehouses));
  const [baseRevision, setBaseRevision] = useState(envelope.revision);
  const envelopeRevisionRef = useRef(envelope.revision);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  const options = warehouses.filter((item) => item.enabled || item.code === config.warehouse);
  const isV2 = config.version === 2;
  const v2Rows = config.warehouses || [];
  const rollingDays = config.rolling_days ?? { ship_tracking: 3, receipt_putaway: 5 };
  const enabledWarehouses = warehouses.filter((item) => item.enabled);
  const shipMax = queries.find((item) => item.code === "ship_tracking")?.max_window_days ?? 10;
  const recvMax = queries.find((item) => item.code === "receipt_putaway")?.max_window_days ?? 10;
  const dirty = fingerprint(config) !== fingerprint(baseConfig);
  useEffect(() => {
    if (envelope.revision === envelopeRevisionRef.current) return;
    envelopeRevisionRef.current = envelope.revision;
    if (fingerprint(config) !== fingerprint(baseConfig)) return;
    const incoming = envelope.config ?? initialConfig(envelope, warehouses);
    setConfig(incoming);
    setBaseConfig(incoming);
    setBaseRevision(envelope.revision);
    setConflict(false);
  }, [envelope, config, baseConfig, warehouses]);
  const badge = dirty
    ? { kind: "warn", text: "有未保存修改" }
    : envelope.configured
      ? { kind: envelope.config?.enabled ? "ok" : "muted", text: envelope.config?.enabled ? "已启用" : "已停用" }
      : { kind: "muted", text: "未配置" };
  const set = <K extends keyof SchedulerConfig>(key: K, value: SchedulerConfig[K]) => {
    setError("");
    setConfig((prev) => ({ ...prev, [key]: value }));
  };
  const updateRow = (code: string, patch: Partial<SchedulerWarehouseConfig>) => {
    set("warehouses", v2Rows.map((row) => (row.code === code ? { ...row, ...patch } : row)));
  };
  const toggleRow = (code: string, checked: boolean) => {
    if (!checked) {
      set("warehouses", v2Rows.filter((row) => row.code !== code));
      return;
    }
    if (v2Rows.some((row) => row.code === code)) return;
    const phases = Math.max(1, config.phase_count || 8);
    set("warehouses", [...v2Rows, {
      code, enabled: true, phase: v2Rows.length % phases, active_start: "08:05", active_end: "20:55",
      ship: { interval_min: 5, window_days: 3 },
      receipt: { interval_min: 20, offset_ticks: 1, window_days: 5 },
    }]);
  };
  const switchToV2 = () => {
    if (!config.warehouse) {
      toast("请先选择启用中的仓库，再切换多仓配置", "err");
      return;
    }
    const code = config.warehouse;
    setError("");
    setConfig((prev) => ({
      version: 2,
      enabled: prev.enabled,
      schedule_utc_offset: prev.schedule_utc_offset,
      workers: prev.workers,
      phase_count: 8,
      warehouses: [{
        code, enabled: true, phase: 0,
        active_start: prev.active_start || "08:05", active_end: prev.active_end || "20:55",
        ship: { interval_min: 5, window_days: prev.rolling_days?.ship_tracking ?? 3 },
        receipt: { interval_min: 20, offset_ticks: 1, window_days: prev.rolling_days?.receipt_putaway ?? 5 },
      }],
    }));
  };
  const switchToV1 = () => {
    const first = v2Rows[0];
    if (!first) {
      toast("请至少勾选一个参与调度的仓库", "err");
      return;
    }
    setError("");
    setConfig((prev) => {
      const { warehouses: _w, phase_count: _p, ...rest } = prev;
      return {
        ...rest, version: 1, warehouse: first.code,
        active_start: first.active_start, active_end: first.active_end,
        rolling_days: { ship_tracking: first.ship.window_days, receipt_putaway: first.receipt.window_days },
      };
    });
  };
  const bulkSetShip = (minutes: number) => {
    set("warehouses", v2Rows.map((row) => ({ ...row, ship: { ...row.ship, interval_min: minutes } })));
  };
  const bulkSetReceipt = (minutes: number) => {
    const maxOffset = Math.max(0, minutes / 5 - 1);
    set("warehouses", v2Rows.map((row) => ({
      ...row,
      receipt: {
        ...row.receipt,
        interval_min: minutes,
        offset_ticks: Math.min(row.receipt.offset_ticks, maxOffset),
      },
    })));
  };
  const resetDraft = () => {
    const saved = envelope.config ?? initialConfig(envelope, warehouses);
    setConfig(saved);
    setBaseConfig(saved);
    setBaseRevision(envelope.revision);
    setError("");
    setConflict(false);
  };
  const selectedStates = dmState
    .filter((item) => (isV2
      ? v2Rows.some((row) => row.code === item.warehouse_code)
      : (!config.warehouse || item.warehouse_code === config.warehouse)))
    .sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
  const latestAttempt = selectedStates.map((item) => item.last_attempt_at).filter(Boolean).sort().pop() || "";
  const latestSuccess = selectedStates.map((item) => item.last_success_at).filter(Boolean).sort().pop() || "";
  const failures = selectedStates.filter((item) => (item.consecutive_failures || 0) > 0);
  const lastError = failures[0]?.last_error || "";

  const save = async () => {
    setSaving(true);
    setError("");
    setConflict(false);
    try {
      const result = await api<{ ok: boolean; scheduler: SchedulerEnvelope }>("/api/dm-sync/scheduler-config", {
        method: "PUT",
        body: { revision: baseRevision, config },
      });
      const saved = result.scheduler;
      const savedCfg = saved.config ?? config;
      setConfig(savedCfg);
      setBaseConfig(savedCfg);
      setBaseRevision(saved.revision);
      toast(savedCfg.enabled ? "定时同步配置已保存并启用" : "定时同步配置已保存（当前停用）", "ok");
      onSaved();
    } catch (err) {
      const message = (err as Error).message;
      if (err instanceof ApiError && err.status === 409) {
        setConflict(true);
        onSaved();
      } else {
        setError(message);
        toast(message, "err");
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <Panel
      title="DM 定时同步"
      sub="由线上统一保存，运行机器每 5 分钟自动拉取；保存后下一次触发即生效，无需修改本机文件或重新注册计划任务。"
      actions={
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <Badge kind={badge.kind}>{badge.text}</Badge>
          {dirty && (
            <button className="btn btn-sm btn-ghost" disabled={saving} onClick={resetDraft}>
              恢复已保存值
            </button>
          )}
          <button className="btn btn-primary btn-sm" disabled={saving || !dirty} onClick={() => void save()}>
            {saving ? "保存中…" : "保存配置"}
          </button>
        </div>
      }
    >
      {error && (
        <div className="small" style={{ marginBottom: 10, padding: "8px 10px", borderRadius: 6,
          background: "#fff1f0", border: "1px solid #ffa39e", color: "#a8071a" }}>
          保存失败：{error}
        </div>
      )}
      {conflict && (
        <div className="small" style={{ marginBottom: 10, padding: "8px 10px", borderRadius: 6,
          background: "#fffbe6", border: "1px solid #ffe58f" }}>
          配置已被他人修改（当前服务器版本 v{envelope.revision}，你基于 v{baseRevision} 编辑），未覆盖服务器配置。
          <div style={{ marginTop: 6, display: "flex", gap: 8, flexWrap: "wrap" }}>
            <button
              className="btn btn-sm"
              onClick={() => {
                const incoming = envelope.config ?? initialConfig(envelope, warehouses);
                setConfig(incoming);
                setBaseConfig(incoming);
                setBaseRevision(envelope.revision);
                setConflict(false);
              }}
            >
              加载最新配置
            </button>
            <button
              className="btn btn-sm btn-primary"
              onClick={() => {
                setBaseConfig(envelope.config ?? initialConfig(envelope, warehouses));
                setBaseRevision(envelope.revision);
                setConflict(false);
              }}
            >
              保留我的修改（基于最新版本）
            </button>
          </div>
        </div>
      )}
      {!isV2 && (
      <div className="form-grid">
        <label>总开关
          <select
            className="select"
            value={config.enabled ? "1" : "0"}
            onChange={(event) => set("enabled", event.target.value === "1")}
          >
            <option value="0">停用</option>
            <option value="1">启用</option>
          </select>
        </label>
        <label>同步仓库
          <select
            className="select"
            value={config.warehouse || ""}
            onChange={(event) => set("warehouse", event.target.value)}
          >
            <option value="">请选择启用中的仓库</option>
            {options.map((item) => (
              <option key={item.code} value={item.code}>
                {item.code} · {item.name}{item.enabled ? "" : "（已停用）"}
              </option>
            ))}
          </select>
        </label>
        <label>运行时间段 · 开始
          <input
            className="input"
            type="time"
            value={config.active_start || ""}
            onChange={(event) => set("active_start", event.target.value)}
          />
        </label>
        <label>运行时间段 · 结束
          <input
            className="input"
            type="time"
            value={config.active_end || ""}
            onChange={(event) => set("active_end", event.target.value)}
          />
        </label>
        <label>运行时段时区
          <select
            className="select"
            value={config.schedule_utc_offset}
            onChange={(event) => set("schedule_utc_offset", event.target.value)}
          >
            <option value="+09:00">+09:00（日本 JST）</option>
            <option value="+08:00">+08:00（中国 CST）</option>
          </select>
        </label>
        <label>同步并发
          <select
            className="select"
            value={String(config.workers)}
            onChange={(event) => set("workers", Number(event.target.value))}
          >
            {[1, 2, 3, 4].map((value) => <option key={value} value={value}>{value}</option>)}
          </select>
        </label>
        <label>发运跟踪滚动天数
          <input
            className="input"
            type="number"
            min={1}
            max={shipMax}
            value={rollingDays.ship_tracking}
            onChange={(event) =>
              set("rolling_days", { ...rollingDays, ship_tracking: Number(event.target.value) })
            }
          />
        </label>
        <label>收货上架滚动天数
          <input
            className="input"
            type="number"
            min={1}
            max={recvMax}
            value={rollingDays.receipt_putaway}
            onChange={(event) =>
              set("rolling_days", { ...rollingDays, receipt_putaway: Number(event.target.value) })
            }
          />
        </label>
      </div>
      )}
      {!isV2 && (
        <div style={{ marginTop: 8 }}>
          <button className="btn btn-sm" disabled={saving} onClick={switchToV2}>开启多仓调度（v2）</button>
        </div>
      )}
      {isV2 && (
        <div>
          <div className="form-grid">
            <label>调度总开关
              <select className="select" value={config.enabled ? "1" : "0"}
                onChange={(event) => set("enabled", event.target.value === "1")}>
                <option value="0">停用</option>
                <option value="1">启用</option>
              </select>
            </label>
            <label>运行时段时区
              <select className="select" value={config.schedule_utc_offset}
                onChange={(event) => set("schedule_utc_offset", event.target.value)}>
                <option value="+09:00">+09:00（日本 JST）</option>
                <option value="+08:00">+08:00（中国 CST）</option>
              </select>
            </label>
            <label>同步并发
              <select className="select" value={String(config.workers)}
                onChange={(event) => set("workers", Number(event.target.value))}>
                {[1, 2, 3, 4].map((value) => <option key={value} value={value}>{value}</option>)}
              </select>
            </label>
            <label>相位数量（错峰分组）
              <select className="select" value={String(config.phase_count || 8)}
                onChange={(event) => set("phase_count", Number(event.target.value))}>
                {[1, 2, 4, 8, 16].map((value) => <option key={value} value={value}>{value}</option>)}
              </select>
            </label>
          </div>
          <div className="small muted" style={{ marginTop: 10 }}>
            多仓调度：每 5 分钟检查一次，各仓按自己的时段/间隔执行；相位决定错峰先后（相位号越小越先跑），同一相位先发运后入库。
            至少勾选一个仓库；保存前请确认各仓已启用且已绑定分公司。
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 8, marginTop: 8 }}>
            <span className="small muted">批量设置发运间隔（对当前参与的 {v2Rows.length} 个仓）：</span>
            {[5, 10, 15].map((minutes) => (
              <button key={minutes} className="btn btn-sm" disabled={saving || v2Rows.length === 0}
                onClick={() => bulkSetShip(minutes)}>
                {minutes} 分钟
              </button>
            ))}
            <span className="small muted" style={{ marginLeft: 8 }}>批量设置入库间隔：</span>
            <button className="btn btn-sm" disabled={saving || v2Rows.length === 0}
              onClick={() => bulkSetReceipt(20)}>
              20 分钟
            </button>
          </div>
          <div style={{ overflowX: "auto", marginTop: 8 }}>
            <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
              <thead>
                <tr>
                  {["参与", "仓库", "相位", "时段开始", "时段结束", "发运间隔(分)", "发运窗口(天)", "入库间隔(分)", "入库错位", "入库窗口(天)"].map((title) => (
                    <th key={title} style={{ textAlign: "left", padding: "4px 6px", borderBottom: "1px solid var(--rule)", whiteSpace: "nowrap" }}>{title}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {enabledWarehouses.map((wh) => {
                  const row = v2Rows.find((item) => item.code === wh.code);
                  return (
                    <tr key={wh.code}>
                      <td style={{ padding: "4px 6px", borderBottom: "1px solid var(--rule)" }}>
                        <input type="checkbox" checked={Boolean(row)} disabled={saving}
                          onChange={(event) => toggleRow(wh.code, event.target.checked)} />
                      </td>
                      <td style={{ padding: "4px 6px", borderBottom: "1px solid var(--rule)", whiteSpace: "nowrap" }}>
                        {wh.code}<div className="small muted">{wh.name}</div>
                      </td>
                      {row ? (
                        <>
                          <td style={{ padding: "4px 6px", borderBottom: "1px solid var(--rule)" }}>
                            <select className="select" style={{ width: 64 }} value={String(row.phase)}
                              onChange={(event) => updateRow(wh.code, { phase: Number(event.target.value) })}>
                              {Array.from({ length: Math.max(1, config.phase_count || 8) }, (_, i) => i).map((value) => (
                                <option key={value} value={value}>{value}</option>
                              ))}
                            </select>
                          </td>
                          <td style={{ padding: "4px 6px", borderBottom: "1px solid var(--rule)" }}>
                            <input className="input" style={{ width: 104 }} type="time" value={row.active_start}
                              onChange={(event) => updateRow(wh.code, { active_start: event.target.value })} />
                          </td>
                          <td style={{ padding: "4px 6px", borderBottom: "1px solid var(--rule)" }}>
                            <input className="input" style={{ width: 104 }} type="time" value={row.active_end}
                              onChange={(event) => updateRow(wh.code, { active_end: event.target.value })} />
                          </td>
                          <td style={{ padding: "4px 6px", borderBottom: "1px solid var(--rule)" }}>
                            <select className="select" style={{ width: 72 }} value={String(row.ship.interval_min)}
                              onChange={(event) => updateRow(wh.code, { ship: { ...row.ship, interval_min: Number(event.target.value) } })}>
                              {[5, 10, 15, 20, 30, 60].map((value) => <option key={value} value={value}>{value}</option>)}
                            </select>
                          </td>
                          <td style={{ padding: "4px 6px", borderBottom: "1px solid var(--rule)" }}>
                            <input className="input" style={{ width: 64 }} type="number" min={1} max={shipMax} value={row.ship.window_days}
                              onChange={(event) => updateRow(wh.code, { ship: { ...row.ship, window_days: Number(event.target.value) } })} />
                          </td>
                          <td style={{ padding: "4px 6px", borderBottom: "1px solid var(--rule)" }}>
                            <select className="select" style={{ width: 72 }} value={String(row.receipt.interval_min)}
                              onChange={(event) => {
                                const next = Number(event.target.value);
                                const maxOffset = Math.max(0, next / 5 - 1);
                                updateRow(wh.code, { receipt: { ...row.receipt, interval_min: next, offset_ticks: Math.min(row.receipt.offset_ticks, maxOffset) } });
                              }}>
                              {[5, 10, 15, 20, 30, 60].map((value) => <option key={value} value={value}>{value}</option>)}
                            </select>
                          </td>
                          <td style={{ padding: "4px 6px", borderBottom: "1px solid var(--rule)" }}>
                            <select className="select" style={{ width: 72 }} value={String(row.receipt.offset_ticks)}
                              onChange={(event) => updateRow(wh.code, { receipt: { ...row.receipt, offset_ticks: Number(event.target.value) } })}>
                              {Array.from({ length: Math.max(1, row.receipt.interval_min / 5) }, (_, i) => i).map((value) => (
                                <option key={value} value={value}>{value}</option>
                              ))}
                            </select>
                          </td>
                          <td style={{ padding: "4px 6px", borderBottom: "1px solid var(--rule)" }}>
                            <input className="input" style={{ width: 64 }} type="number" min={1} max={recvMax} value={row.receipt.window_days}
                              onChange={(event) => updateRow(wh.code, { receipt: { ...row.receipt, window_days: Number(event.target.value) } })} />
                          </td>
                        </>
                      ) : (
                        <td colSpan={8} className="small muted" style={{ padding: "4px 6px", borderBottom: "1px solid var(--rule)" }}>未参与调度</td>
                      )}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <div style={{ marginTop: 8 }}>
            <button className="btn btn-sm" disabled={saving} onClick={switchToV1}>改回单仓配置</button>
          </div>
        </div>
      )}
      <div className="small muted" style={{ marginTop: 10 }}>
        {isV2
          ? `多仓调度：每个仓有自己的时段与间隔，相位决定错峰先后；保存前请确认各仓已启用并绑定分公司。滚动窗口上限：发运跟踪 ${shipMax} 天、收货上架 ${recvMax} 天。`
          : `运行时段含起止时刻；滚动窗口上限：发运跟踪 ${shipMax} 天、收货上架 ${recvMax} 天（由查询注册表约束）。修改仓库需先启用该仓库。`}
      </div>
      <div className="small muted" style={{ marginTop: 6 }}>
        {envelope.configured
          ? `当前版本 v${envelope.revision} · 最近保存 ${envelope.updated_at || "—"}${envelope.updated_by ? ` · ${envelope.updated_by}` : ""}`
          : "尚未保存过配置；填写后保存才会启用线上配置。"}
      </div>
      <div
        style={{
          marginTop: 10,
          padding: "8px 10px",
          borderRadius: 6,
          background: "#f8fafc",
          border: "1px solid var(--rule)",
        }}
        className="small"
      >
        <b>同步状态</b>
        <span className="muted">（{isV2
          ? (v2Rows.length > 0 ? `多仓：${v2Rows.map((row) => row.code).join("、")}` : "未选择仓库")
          : (config.warehouse || "未选择仓库")}）</span>
        {" · "}上次运行：{latestAttempt || "暂无记录"}
        {" · "}上次成功：{latestSuccess || "—"}
        {" · "}下次触发约：{nextRunText(config, serverNow)}
        {failures.length > 0 && (
          <div style={{ color: "#a8071a", marginTop: 4 }}>
            最近失败：{lastError || "未知错误"}（连续失败 {failures[0].consecutive_failures} 次）
          </div>
        )}
      </div>
    </Panel>
  );
}
