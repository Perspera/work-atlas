import { useState } from "react";

import { Badge, Panel } from "../components/ui";
import { api, ApiError } from "../lib/api";
import { useApp } from "../lib/store";

export interface SchedulerConfig {
  version: number;
  enabled: boolean;
  warehouse: string;
  active_start: string;
  active_end: string;
  rolling_days: {
    ship_tracking: number;
    receipt_putaway: number;
  };
  workers: number;
  schedule_utc_offset: string;
}

export interface SchedulerEnvelope {
  configured: boolean;
  revision: number;
  updated_at: string | null;
  updated_by: string | null;
  config: SchedulerConfig | null;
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
    schedule_utc_offset: "+09:00",
  };
}

function fingerprint(config: SchedulerConfig): string {
  return JSON.stringify([
    config.version,
    config.enabled,
    config.warehouse,
    config.active_start,
    config.active_end,
    config.rolling_days.ship_tracking,
    config.rolling_days.receipt_putaway,
    config.workers,
    config.schedule_utc_offset,
  ]);
}

export function DmSchedulerCard({
  envelope,
  warehouses,
  queries,
  onSaved,
}: {
  envelope: SchedulerEnvelope;
  warehouses: WarehouseOption[];
  queries: QueryOption[];
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const [config, setConfig] = useState<SchedulerConfig>(() => initialConfig(envelope, warehouses));
  const [saving, setSaving] = useState(false);
  const options = warehouses.filter((item) => item.enabled || item.code === config.warehouse);
  const shipMax = queries.find((item) => item.code === "ship_tracking")?.max_window_days ?? 10;
  const recvMax = queries.find((item) => item.code === "receipt_putaway")?.max_window_days ?? 10;
  const dirty = fingerprint(config) !== fingerprint(envelope.config ?? initialConfig(envelope, warehouses));
  const badge = dirty
    ? { kind: "warn", text: config.enabled ? "待启用" : "待停用" }
    : envelope.configured
      ? { kind: envelope.config?.enabled ? "ok" : "muted", text: envelope.config?.enabled ? "已启用" : "已停用" }
      : { kind: "muted", text: "未配置" };
  const set = <K extends keyof SchedulerConfig>(key: K, value: SchedulerConfig[K]) =>
    setConfig((prev) => ({ ...prev, [key]: value }));

  const save = async () => {
    setSaving(true);
    try {
      await api("/api/dm-sync/scheduler-config", {
        method: "PUT",
        body: { revision: envelope.revision, config },
      });
      toast(config.enabled ? "定时同步配置已保存并启用" : "定时同步配置已保存（当前停用）", "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
      if (error instanceof ApiError && error.status === 409) onSaved();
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
          <button className="btn btn-primary btn-sm" disabled={saving} onClick={() => void save()}>
            {saving ? "保存中…" : "保存配置"}
          </button>
        </div>
      }
    >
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
            value={config.warehouse}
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
            value={config.active_start}
            onChange={(event) => set("active_start", event.target.value)}
          />
        </label>
        <label>运行时间段 · 结束
          <input
            className="input"
            type="time"
            value={config.active_end}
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
            value={config.rolling_days.ship_tracking}
            onChange={(event) =>
              set("rolling_days", { ...config.rolling_days, ship_tracking: Number(event.target.value) })
            }
          />
        </label>
        <label>收货上架滚动天数
          <input
            className="input"
            type="number"
            min={1}
            max={recvMax}
            value={config.rolling_days.receipt_putaway}
            onChange={(event) =>
              set("rolling_days", { ...config.rolling_days, receipt_putaway: Number(event.target.value) })
            }
          />
        </label>
      </div>
      <div className="small muted" style={{ marginTop: 10 }}>
        运行时段含起止时刻；滚动窗口上限：发运跟踪 {shipMax} 天、收货上架 {recvMax} 天（由查询注册表约束）。修改仓库需先启用该仓库。
      </div>
      <div className="small muted" style={{ marginTop: 6 }}>
        {envelope.configured
          ? `当前版本 v${envelope.revision} · 最近保存 ${envelope.updated_at || "—"}${envelope.updated_by ? ` · ${envelope.updated_by}` : ""}`
          : "尚未保存过配置；填写后保存才会启用线上配置。"}
      </div>
    </Panel>
  );
}
