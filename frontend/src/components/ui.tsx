import { Children, useEffect, useId, useRef, useState, type ReactNode } from "react";

import { num } from "../lib/format";
import { useApp } from "../lib/store";

export function Loading({ text = "加载中" }: { text?: string }) {
  return (
    <div className="loading">
      <span className="spinner" />
      {text}
    </div>
  );
}

export function Empty({ text, title, hint, action }: { text?: string; title?: string; hint?: string; action?: ReactNode }) {
  const main = title || text || "暂无数据";
  return (
    <div className="empty">
      {main}
      {hint && <div className="empty-hint">{hint}</div>}
      {action && (
        <div style={{ marginTop: 12, display: "flex", justifyContent: "center", gap: 8, flexWrap: "wrap" }}>
          {action}
        </div>
      )}
    </div>
  );
}

export function Panel({
  title,
  sub,
  actions,
  flush,
  bare,
  children,
}: {
  title?: ReactNode;
  sub?: ReactNode;
  actions?: ReactNode;
  flush?: boolean;
  bare?: boolean;
  children: ReactNode;
}) {
  return (
    <section className={bare ? "panel bare" : "panel"}>
      {(title || sub || actions) && (
        <div className="panel-head">
          <div>
            {title && <div className="panel-title">{title}</div>}
            {sub && <div className="panel-sub">{sub}</div>}
          </div>
          {actions && <div className="panel-actions">{actions}</div>}
        </div>
      )}
      <div className={flush ? "panel-body flush" : "panel-body"}>{children}</div>
    </section>
  );
}

export function PageHead({
  title,
  sub,
  children,
}: {
  title: string;
  sub?: string;
  children?: ReactNode;
}) {
  return (
    <div className="page-head">
      <div>
        <h1 className="page-title">{title}</h1>
        {sub && <div className="page-sub">{sub}</div>}
      </div>
      {children && <div className="toolbar">{children}</div>}
    </div>
  );
}

export function Badge({ kind, children }: { kind?: string; children: ReactNode }) {
  return <span className={`badge${kind ? ` ${kind}` : ""}`}>{children}</span>;
}

/** 状态徽标：§7.3 状态色板唯一来源，状态必有文字（色盲安全）。 */
const STATUS_META: Record<string, { key: string; label: string }> = {
  draft: { key: "draft", label: "草稿" },
  queued: { key: "queued", label: "排队中" },
  computing: { key: "computing", label: "计算中" },
  ready: { key: "pending", label: "计算完成" },
  pending: { key: "pending", label: "计算完成" },
  archived: { key: "archived", label: "已归档" },
  failed: { key: "failed", label: "计算失败" },
};

export function StatusBadge({ status, className }: { status: string; className?: string }) {
  const meta = STATUS_META[status] || { key: "draft", label: status || "未知" };
  return (
    <span className={`status-badge status-${meta.key}${className ? ` ${className}` : ""}`}>
      {meta.key === "computing" && <span className="status-spin" aria-hidden="true" />}
      {meta.label}
    </span>
  );
}

/** 原因 tag：建议为 0 的可读原因，方形 2px 圆角（区别于 pill 状态徽标）。 */
const REASON_LABEL: Record<string, string> = {
  NO_TRANSFER: "不调拨",
  LOW_FREQ: "采购频次不足",
  NO_PRICE: "无批售价",
  NO_DEMAND: "近两月无销量",
  NO_FORECAST: "无预测量",
  STOCK_COVER: "库存已覆盖",
  OTHER: "其他",
};

export function ReasonTag({ code, onExplain }: { code: string; onExplain?: () => void }) {
  const label = REASON_LABEL[code] || code || "其他";
  return (
    <span className="reason-tag" title={label}>
      {label}
      {onExplain && (
        <button type="button" className="reason-explain" onClick={onExplain} aria-label={`解释「${label}」`}>
          ?
        </button>
      )}
    </span>
  );
}

/** 版本 chip：一律中性描边（#d1d5db 边 + #374151 字）。 */
export function VersionChip({ version, className }: { version: string; className?: string }) {
  return <span className={`version-chip${className ? ` ${className}` : ""}`}>{version}</span>;
}

/** KPI 数字带：与样卡 .kpis 一致，默认 6 列，可指定 3/4/5 列；超过 5 张自动折叠。 */
export function KpiBand({ cols, children }: { cols?: 3 | 4 | 5 | 6; children: ReactNode }) {
  const [expanded, setExpanded] = useState(false);
  const kids = Children.toArray(children);
  const overflow = kids.length > 5 && !expanded;
  const shown = overflow ? kids.slice(0, 5) : kids;
  return (
    <div className={`kpis${cols && cols !== 6 ? ` k${cols}` : ""}`} style={{ marginBottom: 14 }}>
      {shown}
      {overflow && (
        <button type="button" className="kpi-more" onClick={() => setExpanded(true)}>
          展开全部 {kids.length} 项
        </button>
      )}
    </div>
  );
}

/** 单张 KPI 卡：标题 / 数字+单位 / 副行，内容垂直居中。 */
export function Kpi({
  label,
  value,
  unit,
  sub,
  warn,
}: {
  label: string;
  value: ReactNode;
  unit?: string;
  sub?: ReactNode;
  warn?: boolean;
}) {
  return (
    <div className="kpi">
      <div className="kpi-label">{label}</div>
      <div className={`kpi-value${warn ? " warn" : ""}`}>
        {value}
        {unit && <span className="kpi-unit">{unit}</span>}
      </div>
      {sub !== undefined && <div className="kpi-sub">{sub}</div>}
    </div>
  );
}

/** 分段控件：等价于样卡的 .seg（模式切换 / 周期切换 / Tab），带 aria-pressed 与计数徽标。 */
export function Seg<T extends string>({
  items,
  value,
  onChange,
}: {
  items: { key: T; label: string; count?: number }[];
  value: T;
  onChange: (key: T) => void;
}) {
  return (
    <div className="seg" role="group">
      {items.map((item) => (
        <button
          key={item.key}
          type="button"
          aria-pressed={value === item.key}
          className={value === item.key ? "on" : ""}
          onClick={() => onChange(item.key)}
        >
          {item.label}
          {item.count !== undefined && <span className="seg-count">{num(item.count)}</span>}
        </button>
      ))}
    </div>
  );
}

/** 页签：role=tablist/tab，激活项 aria-selected + aria-current="page"（修 V-04）。 */
export function Tabs<T extends string>({
  items,
  value,
  onChange,
  className,
}: {
  items: { key: T; label: string; count?: number }[];
  value: T;
  onChange: (key: T) => void;
  className?: string;
}) {
  return (
    <nav className={`tabs${className ? ` ${className}` : ""}`} role="tablist" aria-label="页签">
      {items.map((item) => (
        <button
          key={item.key}
          type="button"
          role="tab"
          aria-selected={value === item.key}
          aria-current={value === item.key ? "page" : undefined}
          className={value === item.key ? "on" : ""}
          onClick={() => onChange(item.key)}
        >
          {item.label}
          {item.count !== undefined && <span className="tabs-count">{num(item.count)}</span>}
        </button>
      ))}
    </nav>
  );
}

/** 4 段状态机条：草稿→计算中→计算完成→已归档；失败段红；hover 显示操作人/时间。 */
const FLOW_STEPS: { key: string; label: string }[] = [
  { key: "draft", label: "草稿" },
  { key: "computing", label: "计算中" },
  { key: "ready", label: "计算完成" },
  { key: "archived", label: "已归档" },
];

export function StepFlow({
  status,
  events,
}: {
  status: string;
  events?: { status: string; at?: string; by?: string }[];
}) {
  const failed = status === "failed";
  const currentIdx = failed ? -1 : FLOW_STEPS.findIndex((step) => step.key === status);
  return (
    <div className="stepflow">
      {FLOW_STEPS.map((step, index) => {
        const done = currentIdx >= 0 && index < currentIdx;
        const current = index === currentIdx;
        const event = events?.find((item) => item.status === step.key);
        const tip = [step.label, event?.at, event?.by ? `操作人：${event.by}` : undefined]
          .filter(Boolean)
          .join(" · ");
        const cls = failed ? "failed" : done ? "done" : current ? "current" : "";
        return (
          <div key={step.key} className={`stepflow-step ${cls}`} title={tip}>
            <span className="stepflow-dot">{done ? "✓" : index + 1}</span>
            <span className="stepflow-label">{step.label}</span>
          </div>
        );
      })}
      {failed && (
        <div className="stepflow-step failed" title="计算失败">
          <span className="stepflow-dot">✕</span>
          <span className="stepflow-label">计算失败</span>
        </div>
      )}
    </div>
  );
}

/** 二次确认弹窗：必含影响范围；危险动作主按钮危险色且默认焦点在「取消」。 */
export function ConfirmDialog({
  title,
  impact,
  danger,
  confirmLabel = "确认",
  cancelLabel = "取消",
  onConfirm,
  onCancel,
  busy,
}: {
  title: string;
  impact?: ReactNode;
  danger?: boolean;
  confirmLabel?: string;
  cancelLabel?: string;
  onConfirm: () => void;
  onCancel: () => void;
  busy?: boolean;
}) {
  const confirmRef = useRef<HTMLButtonElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    (danger ? cancelRef : confirmRef).current?.focus();
  }, [danger]);

  return (
    <div className="modal-mask">
      <div className="modal confirm" role="alertdialog" aria-modal="true" aria-labelledby="confirm-title">
        <div className="modal-head">
          <div className="modal-title" id="confirm-title">{title}</div>
        </div>
        <div className="modal-body">
          {impact && <div className="confirm-impact">{impact}</div>}
        </div>
        <div className="modal-foot">
          <button type="button" className="btn" ref={cancelRef} disabled={busy} onClick={onCancel}>
            {cancelLabel}
          </button>
          <button
            type="button"
            className={`btn ${danger ? "btn-danger" : "btn-primary"}`}
            ref={confirmRef}
            disabled={busy}
            onClick={onConfirm}
          >
            {confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}

export function Modal({
  title,
  onClose,
  footer,
  wide,
  xl,
  bodyClassName,
  dirty,
  children,
}: {
  title: string;
  onClose: () => void;
  footer?: ReactNode;
  wide?: boolean;
  xl?: boolean;
  bodyClassName?: string;
  /** 有未保存修改时，关闭（×/Esc）先二次确认，避免误丢草稿。 */
  dirty?: boolean;
  children: ReactNode;
}) {
  const dialogRef = useRef<HTMLDivElement>(null);
  const restoreRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const titleId = useId();
  const [confirmClose, setConfirmClose] = useState(false);
  const dirtyRef = useRef(Boolean(dirty));
  dirtyRef.current = Boolean(dirty);
  const requestClose = () => {
    if (dirtyRef.current) setConfirmClose(true);
    else onCloseRef.current();
  };

  useEffect(() => {
    restoreRef.current = document.activeElement as HTMLElement | null;
    const dialog = dialogRef.current;
    const focusables = () =>
      Array.from(
        dialog?.querySelectorAll<HTMLElement>(
          'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])',
        ) ?? [],
      ).filter((el) => !el.hasAttribute("disabled") && el.getAttribute("aria-hidden") !== "true");

    const list = focusables();
    (list[0] ?? dialog)?.focus();

    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        if (dirtyRef.current) setConfirmClose(true);
        else onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const els = focusables();
      if (!els.length) return;
      const first = els[0];
      const last = els[els.length - 1];
      const active = document.activeElement;
      if (event.shiftKey && (active === first || !dialog?.contains(active))) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (active === last || !dialog?.contains(active))) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      restoreRef.current?.focus();
    };
  }, []);

  return (
    <>
      <div className="modal-mask">
        <div
          ref={dialogRef}
          className={`modal${wide ? " wide" : ""}${xl ? " xl" : ""}`}
          role="dialog"
          aria-modal="true"
          aria-labelledby={titleId}
        >
          <div className="modal-head">
            <div className="modal-title" id={titleId}>{title}</div>
            <button className="modal-close" onClick={requestClose} aria-label="关闭">
              ×
            </button>
          </div>
          <div className={`modal-body${bodyClassName ? ` ${bodyClassName}` : ""}`}>{children}</div>
          {footer && <div className="modal-foot">{footer}</div>}
        </div>
      </div>
      {confirmClose && (
        <ConfirmDialog
          title="放弃未保存的修改？"
          impact="关闭后本次修改将丢失，不会保存到服务器。"
          danger
          confirmLabel="放弃修改"
          onCancel={() => setConfirmClose(false)}
          onConfirm={() => {
            setConfirmClose(false);
            onCloseRef.current();
          }}
        />
      )}
    </>
  );
}

/** 抽屉：右侧滑出面板，替代 Modal 做行的就地编辑；初始焦点落在 body 内首个可聚焦元素。 */
export function Drawer({
  title,
  onClose,
  footer,
  children,
  width = 440,
}: {
  title: string;
  onClose: () => void;
  footer?: ReactNode;
  children: ReactNode;
  width?: number;
}) {
  const panelRef = useRef<HTMLDivElement>(null);
  const restoreRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const titleId = useId();

  useEffect(() => {
    restoreRef.current = document.activeElement as HTMLElement | null;
    const panel = panelRef.current;
    const body = panel?.querySelector(".drawer-body");
    const focusables = (root?: ParentNode | null) =>
      Array.from(
        (root ?? panel)?.querySelectorAll<HTMLElement>(
          'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])',
        ) ?? [],
      ).filter((el) => !el.hasAttribute("disabled") && el.getAttribute("aria-hidden") !== "true");
    const bodyList = focusables(body);
    (bodyList[0] ?? focusables(panel)[0] ?? panel)?.focus();

    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const els = focusables(panel);
      if (!els.length) return;
      const first = els[0];
      const last = els[els.length - 1];
      const active = document.activeElement;
      if (event.shiftKey && (active === first || !panel?.contains(active))) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (active === last || !panel?.contains(active))) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      restoreRef.current?.focus();
    };
  }, []);

  return (
    <div className="drawer-mask" onClick={onClose}>
      <div
        ref={panelRef}
        className="drawer"
        style={{ width }}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="drawer-head">
          <div className="drawer-title" id={titleId}>{title}</div>
          <button className="modal-close" onClick={onClose} aria-label="关闭">×</button>
        </div>
        <div className="drawer-body">{children}</div>
        {footer && <div className="drawer-foot">{footer}</div>}
      </div>
    </div>
  );
}

export function Toaster() {
  const toasts = useApp((state) => state.toasts);
  const dismiss = useApp((state) => state.dismiss);
  if (!toasts.length) return null;
  return (
    <div id="toasts" role="status" aria-live="polite">
      {toasts.map((item) => (
        <div
          key={item.id}
          role={item.kind === "err" ? "alert" : undefined}
          className={`toast ${item.kind}`}
          onClick={() => dismiss(item.id)}
        >
          {item.text}
        </div>
      ))}
    </div>
  );
}
