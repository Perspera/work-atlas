import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { Empty, Loading, Modal } from "../components/ui";
import { api } from "../lib/api";
import { useApp } from "../lib/store";

interface AlertSpec {
  key: string;
  title: string;
  unit: string;
  unit_label: string;
  default_value: number;
}

interface WarehouseAlertItem {
  key: string;
  title: string;
  threshold_value: number;
  unit: string;
  unit_label: string;
  enabled: boolean;
  default_value: number;
  effective_value: number | null;
  effective_enabled: boolean | null;
  updated_at: string;
}

interface WarehouseAlertState {
  warehouse_code: string;
  warehouse_name: string;
  confirmed: boolean;
  confirmed_at: string;
  confirmed_by: string;
  confirmed_by_name: string;
  revision: number;
  dirty: boolean;
  items: WarehouseAlertItem[];
}

interface AlertConfigPayload {
  alerts: AlertSpec[];
  warehouses: WarehouseAlertState[];
}

interface DraftRow {
  key: string;
  title: string;
  unit: string;
  default_value: number;
  threshold_value: string;
  enabled: boolean;
}

const MAX_THRESHOLD = 100000;

function toRows(warehouse: WarehouseAlertState): DraftRow[] {
  return warehouse.items.map((item) => ({
    key: item.key,
    title: item.title,
    unit: item.unit,
    default_value: item.default_value,
    threshold_value: String(item.threshold_value),
    enabled: item.enabled,
  }));
}

function numberText(value: number | null | undefined): string {
  if (value == null) return "—";
  return Number.isInteger(value) ? String(value) : String(Number(value.toFixed(4)));
}

function stampText(value: string): string {
  return value ? value.slice(0, 16) : "—";
}

function rowsDirty(warehouse: WarehouseAlertState, rows: DraftRow[] | undefined): boolean {
  if (!rows || rows.length !== warehouse.items.length) return true;
  return rows.some((row) => {
    const base = warehouse.items.find((item) => item.key === row.key);
    if (!base) return true;
    if (row.enabled !== base.enabled) return true;
    const text = row.threshold_value.trim();
    if (!text) return true;
    const value = Number(text);
    return !Number.isFinite(value) || Math.abs(value - base.threshold_value) > 1e-9;
  });
}

function validateRows(rows: DraftRow[]): string | null {
  for (const row of rows) {
    const text = row.threshold_value.trim();
    const value = Number(text);
    if (!text || !Number.isFinite(value) || value <= 0 || value > MAX_THRESHOLD) {
      return `${row.title}：阈值需大于 0 且不超过 ${MAX_THRESHOLD} ${row.unit}`;
    }
  }
  return null;
}

export function InboundAlertConfigModal({
  onClose,
  initialWarehouse,
}: {
  onClose: () => void;
  initialWarehouse?: string;
}) {
  const toast = useApp((state) => state.toast);
  const queryClient = useQueryClient();
  const [selected, setSelected] = useState(initialWarehouse || "");
  const [drafts, setDrafts] = useState<Record<string, DraftRow[]>>({});
  const [busy, setBusy] = useState<"save" | "confirm" | null>(null);
  const [formError, setFormError] = useState("");

  const { data, isLoading, error, refetch } = useQuery<AlertConfigPayload>({
    queryKey: ["inbound-alert-config"],
    queryFn: () => api<AlertConfigPayload>("/api/inbound/alert-config"),
    staleTime: 0,
    refetchOnWindowFocus: false,
  });

  useEffect(() => {
    if (!data) return;
    setDrafts((prev) => {
      const next = { ...prev };
      let changed = false;
      for (const warehouse of data.warehouses) {
        if (!next[warehouse.warehouse_code]) {
          next[warehouse.warehouse_code] = toRows(warehouse);
          changed = true;
        }
      }
      return changed ? next : prev;
    });
    setSelected((prev) => {
      if (prev && data.warehouses.some((warehouse) => warehouse.warehouse_code === prev)) return prev;
      if (initialWarehouse && data.warehouses.some((warehouse) => warehouse.warehouse_code === initialWarehouse)) {
        return initialWarehouse;
      }
      return data.warehouses[0]?.warehouse_code || "";
    });
  }, [data, initialWarehouse]);

  const warehouses = data?.warehouses || [];
  const current = warehouses.find((warehouse) => warehouse.warehouse_code === selected);
  const rows = current ? drafts[current.warehouse_code] || toRows(current) : [];
  const isDirty = (warehouse: WarehouseAlertState) =>
    rowsDirty(warehouse, drafts[warehouse.warehouse_code] || toRows(warehouse));
  const anyDirty = warehouses.some(isDirty);
  const currentDirty = current ? isDirty(current) : false;
  const statusOf = (warehouse: WarehouseAlertState) => {
    if (!warehouse.confirmed) return { key: "pending", label: "待确认" };
    if (isDirty(warehouse)) return { key: "dirty", label: "草稿已改" };
    return { key: "active", label: "已生效" };
  };
  const currentStatus = current ? statusOf(current) : null;
  const statusLine = current
    ? !current.confirmed
      ? "尚未确认：当前入库总览不显示该仓的阈值预警，也不计入超期单。"
      : currentStatus?.key === "dirty"
        ? `已生效：第 ${current.revision} 版 · ${current.confirmed_by_name || current.confirmed_by} 于 ${stampText(current.confirmed_at)} 确认。当前草稿已改，尚未生效。`
        : `已生效：第 ${current.revision} 版 · ${current.confirmed_by_name || current.confirmed_by} 于 ${stampText(current.confirmed_at)} 确认。`
    : "";

  const updateRow = (key: string, patch: Partial<DraftRow>) => {
    if (!current) return;
    setFormError("");
    setDrafts((prev) => {
      const list = (prev[selected] || toRows(current)).map((row) => ({ ...row }));
      for (const row of list) {
        if (row.key === key) Object.assign(row, patch);
      }
      return { ...prev, [selected]: list };
    });
  };

  const resetDefaults = () => {
    if (!current || busy) return;
    setFormError("");
    setDrafts((prev) => ({
      ...prev,
      [current.warehouse_code]: current.items.map((item) => ({
        key: item.key,
        title: item.title,
        unit: item.unit,
        default_value: item.default_value,
        threshold_value: String(item.default_value),
        enabled: true,
      })),
    }));
  };

  const submit = async (kind: "save" | "confirm") => {
    if (!current || busy) return;
    const invalid = validateRows(rows);
    if (invalid) {
      setFormError(invalid);
      toast(invalid, "err");
      return;
    }
    setBusy(kind);
    setFormError("");
    const code = current.warehouse_code;
    try {
      await api<{ ok: boolean }>("/api/inbound/alert-config", {
        method: "PUT",
        body: {
          warehouse_code: code,
          items: rows.map((row) => ({
            key: row.key,
            threshold_value: Number(row.threshold_value),
            enabled: row.enabled,
          })),
        },
      });
      if (kind === "confirm") {
        await api<{ ok: boolean }>("/api/inbound/alert-config/confirm", {
          method: "POST",
          body: { warehouse_code: code },
        });
      }
      const res = await refetch();
      const fresh = res.data?.warehouses.find((warehouse) => warehouse.warehouse_code === code);
      if (fresh) setDrafts((prev) => ({ ...prev, [code]: toRows(fresh) }));
      if (kind === "confirm") {
        toast(`已确认 ${current.warehouse_name} 阈值`, "ok");
        void queryClient.invalidateQueries({ queryKey: ["inbound-overview"] });
        void queryClient.invalidateQueries({ queryKey: ["inbound-board"] });
      } else {
        toast("草稿已保存，确认前不生效", "ok");
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      setFormError(message);
      toast(message, "err");
    } finally {
      setBusy(null);
    }
  };

  const footer = (
    <>
      <button type="button" className="btn" onClick={onClose} disabled={busy !== null}>关闭</button>
      <button type="button" className="btn" onClick={resetDefaults} disabled={!current || busy !== null}>恢复默认</button>
      <button type="button" className="btn" onClick={() => void submit("save")} disabled={!current || busy !== null}>
        {busy === "save" ? "保存中…" : "保存草稿"}
      </button>
      <button type="button" className="btn btn-primary" onClick={() => void submit("confirm")} disabled={!current || busy !== null}>
        {busy === "confirm"
          ? "确认中…"
          : current && !current.confirmed
            ? "确认本仓阈值"
            : currentDirty
              ? "保存并重新确认"
              : "重新确认"}
      </button>
    </>
  );

  return (
    <Modal
      title="入库预警阈值"
      wide
      onClose={onClose}
      dirty={anyDirty && busy === null}
      footer={footer}
      bodyClassName="ib-ac-modal-body"
    >
      {isLoading && <Loading />}
      {error && <Empty text={(error as Error).message} />}
      {data && !warehouses.length && <Empty text="暂无可配置的仓库" />}
      {data && current && (
        <div className="ib-ac">
          <div className="ib-ac-list" role="tablist" aria-label="仓库">
            {warehouses.map((warehouse) => {
              const state = statusOf(warehouse);
              const active = warehouse.warehouse_code === selected;
              return (
                <button
                  key={warehouse.warehouse_code}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  className={`ib-ac-wh${active ? " on" : ""}`}
                  onClick={() => {
                    if (busy) return;
                    setSelected(warehouse.warehouse_code);
                    setFormError("");
                  }}
                >
                  <span className="ib-ac-wh-main">
                    <b>{warehouse.warehouse_name}</b>
                    <span>{warehouse.warehouse_code}</span>
                  </span>
                  <span className={`ib-ac-badge ${state.key}`}>{state.label}</span>
                </button>
              );
            })}
          </div>
          <div className="ib-ac-main">
            <div className="ib-ac-titlebar">
              <div className="ib-ac-title">
                <b>{current.warehouse_name}</b>
                <span>{current.warehouse_code}</span>
              </div>
              {currentStatus ? <span className={`ib-ac-badge ${currentStatus.key}`}>{currentStatus.label}</span> : null}
            </div>
            <div className={`ib-ac-status ${currentStatus?.key || ""}`}>{statusLine}</div>
            <div className="ib-ac-rows">
              {rows.map((row) => {
                const base = current.items.find((item) => item.key === row.key);
                return (
                <div key={row.key} className={`ib-ac-row${row.enabled ? "" : " off"}`}>
                  <label className="ib-ac-check">
                    <input
                      type="checkbox"
                      checked={row.enabled}
                      disabled={busy !== null}
                      onChange={(event) => updateRow(row.key, { enabled: event.target.checked })}
                    />
                    <span>{row.title}</span>
                  </label>
                  <div className="ib-ac-value">
                    <input
                      className="input ib-ac-input"
                      type="number"
                      min="0"
                      step="0.1"
                      inputMode="decimal"
                      aria-label={`${row.title}（${row.unit}）`}
                      value={row.threshold_value}
                      disabled={!row.enabled || busy !== null}
                      onChange={(event) => updateRow(row.key, { threshold_value: event.target.value })}
                    />
                    <span className="ib-ac-unit">{row.unit}</span>
                  </div>
                  <div className="ib-ac-meta">
                    <span>默认 {numberText(row.default_value)}{row.unit}</span>
                    {current.confirmed ? (
                      <span>
                        生效 {base?.effective_enabled
                          ? `${numberText(base.effective_value)}${row.unit}`
                          : "已关闭"}
                      </span>
                    ) : null}
                  </div>
                </div>
                );
              })}
            </div>
            {formError ? <div className="ib-ac-error" role="alert">{formError}</div> : null}
          </div>
        </div>
      )}
    </Modal>
  );
}
