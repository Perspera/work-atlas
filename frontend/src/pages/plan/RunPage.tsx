import type { CSSProperties } from "react";
import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";

import { Badge, ConfirmDialog, Drawer, Empty, Kpi, KpiBand, Loading, Modal, Panel, Seg, StepFlow, Tabs } from "../../components/ui";
import { api, downloadResult } from "../../lib/api";
import { money, num } from "../../lib/format";
import { hasPerm, useApp } from "../../lib/store";
import { errText, KIND_LABEL, statusBadge } from "./shared";
import CardMode from "./CardMode";

type Section = "lines" | "quality" | "records";

const QUALITY_HINT: Record<string, string> = {
  missing_master: "补“仓储备件主数据”，确认零件编码存在。",
  missing_price: "补“销售价格表”，确认零件有批售价、销售状态不是“是”。",
  negative_stock: "核对“供应链库存”，可用数不能为负。",
  no_transfer: "已在不做调拨清单中，确认是否符合本次计划。",
  current_capped: "当月折算已封顶，核对订单池是否异常放量。",
  old_code_missing: "补“替换件管理”，确认替代前编码存在。",
};

const REASON_LABEL: Record<string, string> = {
  NO_TRANSFER: "不调拨",
  LOW_FREQ: "采购频次不足",
  NO_PRICE: "无批售价",
  NO_DEMAND: "近两月无销量",
  NO_FORECAST: "无预测量",
  STOCK_COVER: "库存已覆盖",
  OTHER: "其他",
};

/** 明细筛选条件：字段 + 运算符 + 值（between 用 value/value2 两端）。 */
type FilterCond = { id: number; field: string; op: string; value: string; value2: string };
let nextCondId = 1;

const NUM_OPS = [
  { value: "gt", label: "大于" },
  { value: "gte", label: "大于等于" },
  { value: "lt", label: "小于" },
  { value: "lte", label: "小于等于" },
  { value: "between", label: "介于" },
  { value: "eq", label: "等于" },
  { value: "ne", label: "不等于" },
  { value: "not_empty", label: "有值" },
  { value: "empty", label: "为空" },
];
const TEXT_OPS = [
  { value: "eq", label: "等于" },
  { value: "ne", label: "不等于" },
  { value: "contains", label: "包含" },
  { value: "in", label: "属于多个（逗号分隔）" },
  { value: "not_empty", label: "有值" },
  { value: "empty", label: "为空" },
];
const NO_VALUE_OPS = new Set(["empty", "not_empty"]);

const QUALITY_GROUPS: Record<string, string> = {
  missing_master: "输入数据",
  missing_price: "输入数据",
  old_code_missing: "输入数据",
  negative_stock: "输入数据",
  no_transfer: "计划口径",
  current_capped: "计划口径",
  current_month_partial: "计划口径",
};

const QUALITY_SOURCE: Record<string, string> = {
  missing_master: "master",
  missing_price: "price",
  negative_stock: "stock",
  no_transfer: "supply",
  current_capped: "orders",
  current_month_partial: "orders",
  old_code_missing: "substitution",
};

const MODE_LABEL: Record<string, string> = {
  blend_current: "六月加权 + 当月折算（默认）",
  complete_months: "只看完整月份（6-11月）",
  current_scaled: "当月按天数折算为整月",
  current_raw: "当月原始数",
};

const CHECK_WIDTH = 32;
const MENU_WIDTH = 40;
/** 明细表列配置：显示哪些字段、顺序、各列宽度。 */
function LinesColumnsConfig({
  runId,
  onClose,
  onSaved,
}: {
  runId: number;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [picked, setPicked] = useState<string[]>([]);
  const [widths, setWidths] = useState<Record<string, string>>({});
  const [pool, setPool] = useState<{ field: string; header: string }[]>([]);
  const [defaults, setDefaults] = useState<Record<string, number>>({});
  const [pinned, setPinned] = useState<string[]>([]);
  const [defaultFields, setDefaultFields] = useState<string[]>([]);
  const [limits, setLimits] = useState({ min: 24, max: 320 });
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let alive = true;
    api<any>("/api/plan/lines-prefs", { query: { run_id: runId } })
      .then((data) => {
        if (!alive) return;
        setPool(data.pool || []);
        setDefaults(data.defaults || {});
        setPinned(data.pinned || []);
        setDefaultFields(data.default_fields || []);
        setLimits({ min: data.min_width || 24, max: data.max_width || 320 });
        setPicked(data.prefs?.fields || []);
        const w: Record<string, string> = {};
        Object.entries(data.prefs?.widths || {}).forEach(([k, v]) => {
          w[k] = String(v);
        });
        setWidths(w);
        setLoading(false);
      })
      .catch(() => setLoading(false));
    return () => {
      alive = false;
    };
  }, [runId]);

  const headerOf = (f: string) => pool.find((x) => x.field === f)?.header || f;
  const rest = pool.filter((x) => !picked.includes(x.field));

  const move = (field: string, delta: number) =>
    setPicked((prev) => {
      const i = prev.indexOf(field);
      const j = i + delta;
      if (i < 0 || j < 0 || j >= prev.length) return prev;
      const next = [...prev];
      [next[i], next[j]] = [next[j], next[i]];
      return next;
    });
  const toggle = (field: string) =>
    setPicked((prev) => (prev.includes(field) ? prev.filter((x) => x !== field) : [...prev, field]));

  const save = async () => {
    const numeric: Record<string, number> = {};
    Object.entries(widths).forEach(([k, v]) => {
      const n = Number(v);
      if (v !== "" && Number.isFinite(n)) numeric[k] = n;
    });
    await api("/api/plan/lines-prefs", { method: "PUT", body: { fields: picked, widths: numeric } });
    onSaved();
  };

  return (
    <Modal wide title="配置明细表列" onClose={onClose}>
      {loading ? (
        <Loading text="正在读取列配置" />
      ) : (
        <>
          <div className="muted" style={{ fontSize: 12, marginBottom: 10 }}>
            零件号 / 零件名称固定在最前，不能取消。列宽留空 = 按本批数据自动算
            （{limits.min}–{limits.max}px）。
          </div>
          <div style={{ display: "flex", gap: 8, marginBottom: 10 }}>
            <button className="btn btn-sm" onClick={() => setPicked(defaultFields)}>载入精简列</button>
            <button className="btn btn-sm" onClick={() => setPicked(pool.map((x) => x.field))}>载入全列</button>
            <button className="btn btn-sm" onClick={() => setWidths({})}>列宽全部恢复自动</button>
          </div>
          <div className="plan-card-cfg">
            <div>
              <div className="plan-package-sub">显示顺序与列宽（{picked.length}）</div>
              <ul className="plan-card-order">
                {picked.map((f, i) => {
                  const isPinned = pinned.includes(f);
                  return (
                    <li key={f}>
                      <span className="n">{i + 1}</span>
                      <span className="t">
                        {headerOf(f)}
                        {isPinned ? <span className="muted">（固定）</span> : null}
                      </span>
                      <input
                        className="input"
                        style={{ width: 74, height: 24, padding: "0 6px", fontSize: 12 }}
                        type="number"
                        min={limits.min}
                        max={limits.max}
                        placeholder={defaults[f] ? String(defaults[f]) : "自动"}
                        value={widths[f] ?? ""}
                        onChange={(e) => setWidths((p) => ({ ...p, [f]: e.target.value }))}
                        aria-label={`${headerOf(f)} 列宽`}
                      />
                      <button className="up" disabled={i === 0 || isPinned} onClick={() => move(f, -1)}>↑</button>
                      <button className="dn" disabled={i === picked.length - 1 || isPinned} onClick={() => move(f, 1)}>↓</button>
                      <button className="rm" disabled={isPinned} onClick={() => toggle(f)}>×</button>
                    </li>
                  );
                })}
              </ul>
            </div>
            <div>
              <div className="plan-package-sub">可添加（{rest.length}）</div>
              <div className="plan-card-add">
                {rest.map((x) => (
                  <button key={x.field} className="btn btn-sm" onClick={() => toggle(x.field)}>
                    + {x.header}
                  </button>
                ))}
              </div>
            </div>
          </div>
          <div style={{ display: "flex", gap: 8, justifyContent: "flex-end", marginTop: 14 }}>
            <button className="btn" onClick={onClose}>取消</button>
            <button className="btn btn-primary" onClick={() => void save()}>保存</button>
          </div>
        </>
      )}
    </Modal>
  );
}

export default function RunPage({ section }: { section: Section }) {
  const { runId } = useParams();
  const id = Number(runId);
  const location = useLocation();
  const navigate = useNavigate();
  const base = `${location.pathname.startsWith("/plan/v2") ? "/plan/v2" : "/plan"}/runs/${id}`;
  const me = useApp((state) => state.me);
  const toast = useApp((state) => state.toast);
  const queryClient = useQueryClient();

  const run = useQuery({
    queryKey: ["plan", "run", id],
    queryFn: () => api<any>(`/api/plan/runs/${id}`),
    enabled: Number.isFinite(id) && id > 0,
    refetchInterval: (query) => (query.state.data?.status === "computing" ? 2000 : false),
  });

  const action = useMutation({    mutationFn: (input: { path: string; body?: any; message?: string }) =>
      api<any>(input.path, { method: "POST", body: input.body }),
    onSuccess: (_data, input) => {
      toast(input.message || "操作完成");
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });

  const [exportOpen, setExportOpen] = useState(false);
  const [cardOpen, setCardOpen] = useState(false);

  const duplicateMutation = useMutation({
    mutationFn: () =>
      api<{ ok: boolean; run: { id: number } }>(`/api/plan/runs/${id}/duplicate`, { method: "POST" }),
    onSuccess: (result) => {
      toast(`已复制为 #${result.run.id}，人工调整未带入`);
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
      navigate(`/plan/runs/${result.run.id}`);
    },
    onError: (error) => toast(errText(error), "err"),
  });

  if (!Number.isFinite(id) || id <= 0) return <Empty title="计划不存在" />;
  if (run.isLoading) return <Loading text="正在加载计划详情" />;
  if (run.error) return <Empty title="计划详情加载失败" hint={errText(run.error)} />;
  if (!run.data) return <Empty title="计划不存在" hint="可能已被删除或归档。" />;

  const data = run.data;
  const summary = data.summary || {};
  const counts = data.counts || {};
  const quality = data.quality || [];
  const status = String(data.status || "");
  const busy = action.isPending || duplicateMutation.isPending;
  const canEdit = hasPerm(me, "action.plan.override") && status === "ready";
  const canRun = hasPerm(me, "action.plan.run");
  const weight = Number(summary.current_weight ?? 0);
  const observed = summary.observed_days ?? 0;
  const days = summary.days_in_month ?? 0;

  const doAction = (path: string, message: string, body?: any) =>
    action.mutate({ path, body, message });

  const compute = () => {
    if (status !== "draft" && !window.confirm("重新计算会覆盖当前建议量，确定继续？")) {
      return;
    }
    doAction(`/api/plan/runs/${id}/compute`, "已开始计算，请稍候");
  };
  const duplicate = () => duplicateMutation.mutate();
  const archive = () => {
    if (!window.confirm("归档后计划将锁定，不能再改量。确定归档？")) return;
    doAction(`/api/plan/runs/${id}/archive`, "计划已归档");
  };

  return (
    <>
      <div className="plan-crumb">
        <Link to={data.plan_version === "v2.0" ? "/plan/v2/runs" : "/plan"}>
          计划批次
        </Link>
        <span>/</span>
        <strong>
          {data.period} {data.warehouse}
        </strong>
        {statusBadge(status)}
        <Badge kind={data.plan_version === "v2.0" ? "warn" : data.plan_version === "v1.5" ? "ok" : ""}>
          {data.plan_version || "v1.0"}
        </Badge>
      </div>

      {["v1.5", "v2.0"].includes(data.plan_version) && (
        <div className="plan-warn" style={{ marginBottom: 8 }}>
          <strong>预测绑定：</strong>本批次的目标库存/安全库存来自 {data.period} 的“预测与安全库存”。
          <Link to="/plan/forecast" style={{ marginLeft: 6 }}>查看预测</Link>
          ；预测重算后请重新计算本批次。
        </div>
      )}

      <div className="plan-run-head">
        <div>
          <h2 className="plan-run-title">
            {data.period} {data.warehouse}
          </h2>
          <div className="muted">
            版本 {data.plan_version || "v1.0"} · 公式 {summary.formula_version || data.formula_version || "—"} · 源文件{" "}
            {(data.sources || []).length} 个
          </div>
        </div>
        <div className="plan-actions">
          {canRun && status !== "computing" && ["draft", "ready", "failed"].includes(status) && (
            <button className="btn btn-primary" disabled={busy} title={busy ? "操作进行中，请稍候" : undefined} onClick={compute}>
              {status === "draft" ? "开始计算" : "重新计算"}
            </button>
          )}
          {canRun && status === "ready" && (
            <button className="btn btn-primary" disabled={busy} title={busy ? "操作进行中，请稍候" : undefined} onClick={archive}>
              归档
            </button>
          )}
          {canRun && status !== "computing" && (
            <button
              className="btn"
              disabled={busy}
              title="复制成一个新的草稿批次（不含人工调整），原批次保持不变"
              onClick={duplicate}
            >
              复制计划
            </button>
          )}
          {status !== "computing" && (
            <>
              <button
                className="btn"
                onClick={() => setCardOpen(true)}
                title="逐条卡片改量：只走有建议的行，纯键盘操作"
              >
                卡片改量
              </button>
              <button
                className="btn"
                disabled={!hasPerm(me, "action.export")}
                title={hasPerm(me, "action.export") ? undefined : "无导出权限"}
                onClick={() => setExportOpen(true)}
              >
                导出
              </button>
              <Link className="btn" to={`/plan/exports/${id}`}>导出记录</Link>
            </>
          )}
        </div>
      </div>

      <StepFlow status={status} events={[{ status: "draft", at: data.created_at, by: data.created_by_name }]} />

      <details className="plan-meta">
        <summary>创建信息与源文件口径</summary>
        <div className="plan-meta-body">
          <div className="plan-meta-grid">
            <span>创建人</span>
            <strong>{data.created_by_name || "—"}</strong>
            <span>创建时间</span>
            <strong>{data.created_at || "—"}</strong>
            <span>计算完成</span>
            <strong>{data.finished_at || "—"}</strong>
          </div>
          <div className="plan-meta-list">
            {(data.sources || []).length === 0 ? (
              <span className="muted">暂无源文件</span>
            ) : (
              (data.sources || []).map((source: any) => (
                <div key={source.source_id || source.kind} className="plan-meta-item">
                  {KIND_LABEL[source.kind] || source.kind}：{source.name || "—"}
                  {source.uploaded_at ? ` · ${source.uploaded_at}` : ""}
                </div>
              ))
            )}
          </div>
        </div>
      </details>

      <KpiBand cols={5}>
        <Kpi label="建议零件" value={num(counts.suggest_parts)} unit="个" />
        <Kpi label="建议数量" value={num(counts.suggest_qty)} unit="件" />
        <Kpi label="总体积" value={num(counts.suggest_volume, 2)} unit="m³" />
        <Kpi label="金额" value={money(counts.amount_wan)} />
        <Kpi label="人工调整" value={num(counts.overrides)} unit="行" />
      </KpiBand>

      {status === "computing" && (
        <div className="plan-progress">
          <div className="plan-progress-bar" style={{ width: `${Number(data.progress || 0)}%` }} />
          <span>{data.progress_message || "正在计算…"}</span>
        </div>
      )}
      {status === "failed" && (
        <div className="plan-error">计算失败：{data.error || data.progress_message || "请查看服务日志后重试"}</div>
      )}
      {summary.demand_mode && (
        <div className="plan-note">
          月均口径：{MODE_LABEL[String(summary.demand_mode)] || summary.demand_mode}
          {summary.demand_mode === "blend_current" ? `（当月权重 ${Math.round(weight * 100)}%）` : ""}
          {days ? `；当月覆盖 ${observed}/${days} 天` : ""}
          {summary.current_cap_ratio ? `；折算上限 ${summary.current_cap_ratio}×` : ""}
          。建议量按“标准库存 − 可用库存 − 在途”计算，不直接等于月均销量。
        </div>
      )}
      {quality.length > 0 && (
        <div className="plan-warn">
          有 {quality.length} 类 {num(quality.reduce((sum: number, row: any) => sum + Number(row.codes_total || row.count || 0), 0))} 个编码的数据质量提醒，详见
          <Link to={`${base}/quality`}> 数据质量</Link>。
        </div>
      )}

      <Panel flush>
        <Tabs
          items={[
            { key: "lines", label: "建议明细", count: Number(counts.lines || 0) },
            { key: "quality", label: "数据质量", count: quality.length },
            { key: "records", label: "调整记录", count: Number(counts.overrides || 0) },
          ]}
          value={section}
          onChange={(key) => navigate(key === "lines" ? base : `${base}/${key}`)}
        />
        {section === "lines" && <LinesSection run={data} canEdit={canEdit} />}
        {section === "quality" && <QualitySection rows={quality} sources={data.sources || []} />}
        {section === "records" && (
          <RecordsSection runId={id} base={base} status={status} canOverride={hasPerm(me, "action.plan.override")} />
        )}
      </Panel>

      {exportOpen && <ExportDialog run={data} onClose={() => setExportOpen(false)} />}
      {cardOpen && <CardMode runId={id} editable={canEdit} onClose={() => setCardOpen(false)} />}
    </>
  );
}

function ExportDialog({ run, onClose }: { run: any; onClose: () => void }) {
  const [scope, setScope] = useState<"suggest" | "all" | "adjusted">("all");
  const [fmt, setFmt] = useState<"xlsx" | "csv">("xlsx");
  const [split, setSplit] = useState<"none" | "warehouse">("none");
  const [content, setContent] = useState({ values: true, adjust: true, calc: true });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const counts = run.counts || {};
  const rowCount =
    scope === "suggest"
      ? Number(counts.suggest_parts || 0)
      : scope === "adjusted"
        ? Number(counts.overrides || 0)
        : Number(counts.all_parts || counts.lines || 0);
  const selectedGroups = (Object.keys(content) as Array<keyof typeof content>).filter((key) => content[key]);
  const unsupported = fmt === "csv" && split === "warehouse";

  const submit = async () => {
    setBusy(true);
    setError("");
    const result = await downloadResult(`/api/plan/runs/${run.id}/export`, {
      scope,
      fmt,
      split,
      content: JSON.stringify(content),
    });
    setBusy(false);
    if (!result.ok) setError(result.message);
    else onClose();
  };

  return (
    <Modal
      title="导出计划明细"
      onClose={onClose}
      footer={
        <>
          <span className="muted" style={{ marginRight: "auto", fontSize: 12 }}>
            将导出 {num(rowCount)} 行（= 屏幕可见行）
          </span>
          <button className="btn" onClick={onClose}>
            取消
          </button>
          <button
            className="btn btn-primary"
            disabled={busy || unsupported || selectedGroups.length === 0}
            title={selectedGroups.length === 0 ? "至少勾选一个内容组" : undefined}
            onClick={() => void submit()}
          >
            {busy ? "导出中…" : "导出"}
          </button>
        </>
      }
    >
      <div className="export-form">
        <div className="form-row">
          <label>导出范围</label>
          <Seg
            items={[
              { key: "suggest", label: "仅建议行" },
              { key: "all", label: "全部行" },
              { key: "adjusted", label: "仅已调整" },
            ]}
            value={scope}
            onChange={(key) => setScope(key as "suggest" | "all" | "adjusted")}
          />
        </div>
        <div className="form-row">
          <label>格式</label>
          <Seg
            items={[
              { key: "xlsx", label: "xlsx" },
              { key: "csv", label: "csv" },
            ]}
            value={fmt}
            onChange={(key) => setFmt(key as "xlsx" | "csv")}
          />
        </div>
        <div className="form-row">
          <label>拆分</label>
          <Seg
            items={[
              { key: "none", label: "不分仓" },
              { key: "warehouse", label: "按仓拆 sheet" },
            ]}
            value={split}
            onChange={(key) => setSplit(key as "none" | "warehouse")}
          />
        </div>
        <div className="form-row">
          <label>内容</label>
          <div className="export-checks">
            <label>
              <input
                type="checkbox"
                checked={content.values}
                onChange={(event) => setContent({ ...content, values: event.target.checked })}
              />
              建议值 / 最终值 / 差额
            </label>
            <label>
              <input
                type="checkbox"
                checked={content.adjust}
                onChange={(event) => setContent({ ...content, adjust: event.target.checked })}
              />
              调整人 / 原因 / 时间
            </label>
            <label>
              <input
                type="checkbox"
                checked={content.calc}
                onChange={(event) => setContent({ ...content, calc: event.target.checked })}
              />
              计算中间列
            </label>
          </div>
        </div>
        <div className="export-meta">
          快照：{run.period || "—"} · 行数 = 屏幕可见 {num(rowCount)} 行
        </div>
        {unsupported ? (
          <p className="export-error">csv 格式不支持按仓拆 sheet，请改用 xlsx 或选择「不分仓」。</p>
        ) : null}
        {error ? <p className="export-error">{error}</p> : null}
      </div>
    </Modal>
  );
}

function cellText(line: any, field: string) {
  const value = line[field];
  if (value == null || value === "") return "—";
  if (field === "reason_code") return REASON_LABEL[String(value)] || String(value);
  if (["an_amount", "af_volume_total", "ak_price", "ae_volume"].includes(field)) {
    return num(Number(value), 2);
  }
  if (typeof value === "number" && !Number.isInteger(value)) return num(value, 2);
  return String(value);
}

const ADJUST_REASONS = [
  "库存口径调整",
  "客户临时订单",
  "促销活动",
  "供应商交期变更",
  "仓间调拨计划变更",
  "新品上市",
  "停售清仓",
  "数据错误修正",
  "盘点调整",
  "系统建议不合理",
  "包装规格调整",
  "其他（需备注）",
];

function AdjustDrawer({
  run,
  line,
  lines,
  onClose,
  onSaved,
}: {
  run: any;
  line: any | null;
  lines: any[] | null;
  onClose: () => void;
  onSaved?: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const queryClient = useQueryClient();
  const single = line != null;
  const batchLines = (lines || []).filter(Boolean);

  const [finalValue, setFinalValue] = useState(single ? String(line?.ab_final ?? 0) : "");
  const [reason, setReason] = useState("");
  const [note, setNote] = useState("");
  const [op, setOp] = useState<"set0" | "restore" | "percent" | "round" | "exclude">("set0");
  const [pct, setPct] = useState("0");
  const [confirmOpen, setConfirmOpen] = useState(false);

  const suggest = single ? Number(line?.aa_suggest ?? 0) : 0;
  const current = single ? Number(line?.ab_final ?? 0) : 0;
  const pack = single ? Number(line?.ac_pack ?? 0) || 1 : 1;
  const price = single ? Number(line?.ak_price ?? 0) : 0;
  const unitVol = single ? Number(line?.ae_volume ?? 0) : 0;
  const avail = single ? Number(line?.q_hn ?? 0) : 0;
  const intransit = single ? Number(line?.u_intransit ?? 0) : 0;
  const forecast = single ? Number(line?.forecast_demand ?? 0) : 0;
  const availablePlus = avail + intransit;

  const nextQty = single ? Math.max(0, Math.round(Number(finalValue) || 0)) : 0;
  const diff = nextQty - current;
  const diffVsSuggest = nextQty - suggest;
  const pctVsSuggest = suggest > 0 ? Math.round((diffVsSuggest / suggest) * 100) : 0;
  const deltaCartons = diff / pack;
  const deltaAmountWan = (diff * price) / 10000;
  const deltaVolume = diff * unitVol;
  const coverageDays = forecast > 0 ? Math.round(availablePlus / (forecast / 30)) : null;

  const batchItems = batchLines.map((l) => {
    const s = Number(l.aa_suggest ?? 0);
    const c = Number(l.ab_final ?? 0);
    const p = Number(l.ac_pack ?? 0) || 1;
    let qty = c;
    if (op === "set0") qty = 0;
    else if (op === "restore") qty = s;
    else if (op === "percent") qty = Math.max(0, Math.round(s * (1 + Number(pct || 0) / 100)));
    else if (op === "round") qty = Math.round(c / p) * p;
    else if (op === "exclude") qty = 0;
    return { line: l, qty };
  });
  const batchSuggest = batchLines.reduce((sum, l) => sum + Number(l.aa_suggest ?? 0), 0);
  const batchAmountWan = batchLines.reduce((sum, l) => sum + Number(l.an_amount ?? 0), 0);
  const batchDeltaQty = batchItems.reduce((sum, it) => sum + (it.qty - Number(it.line.ab_final ?? 0)), 0);
  const batchDeltaAmountWan = batchItems.reduce(
    (sum, it) => sum + ((it.qty - Number(it.line.ab_final ?? 0)) * Number(it.line.ak_price ?? 0)) / 10000,
    0,
  );
  const batchDeltaVolume = batchItems.reduce(
    (sum, it) => sum + (it.qty - Number(it.line.ab_final ?? 0)) * Number(it.line.ae_volume ?? 0),
    0,
  );

  const dirty = single && String(nextQty) !== String(current);
  const reasonText = () => (note.trim() ? `${reason}：${note.trim()}` : reason);

  const singleSave = useMutation({
    mutationFn: (input: { qty: number; reason: string }) =>
      api(`/api/plan/lines/${line!.id}`, { method: "PUT", body: { qty: input.qty, reason: input.reason } }),
    onSuccess: () => {
      toast("最终量已更新");
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
      onSaved?.();
      onClose();
    },
    onError: (error) => toast(errText(error), "err"),
  });

  const batchSave = useMutation({
    mutationFn: (input: { items: { line_id: number; qty: number }[]; reason: string }) =>
      api(`/api/plan/runs/${run.id}/bulk-override`, { method: "POST", body: input }),
    onSuccess: () => {
      toast(`已批量调整 ${batchItems.length} 行`, "ok");
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
      onSaved?.();
      onClose();
    },
    onError: (error) => toast(errText(error), "err"),
  });

  const busy = singleSave.isPending || batchSave.isPending;

  const save = () => {
    if (busy) return;
    if (!reason.trim()) {
      toast("请选择调整原因", "err");
      return;
    }
    if (single) {
      if (nextQty === current) {
        toast("最终量未变化", "err");
        return;
      }
      singleSave.mutate({ qty: nextQty, reason: reasonText() });
    } else {
      if (!batchItems.length) {
        toast("没有要调整的行", "err");
        return;
      }
      batchSave.mutate({ items: batchItems.map((it) => ({ line_id: it.line.id, qty: it.qty })), reason: reasonText() });
    }
  };

  const quickAction = (qty: number, label: string) => {
    if (busy || !single) return;
    singleSave.mutate({ qty, reason: label });
  };

  const saveRef = useRef(save);
  saveRef.current = save;
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
        event.preventDefault();
        saveRef.current();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const requestClose = () => {
    if (dirty) setConfirmOpen(true);
    else onClose();
  };

  const overAvail = single && nextQty > availablePlus;
  const belowPack = single && nextQty > 0 && pack > 1 && nextQty < pack;

  const signed = (value: number) => (value > 0 ? "+" : value < 0 ? "-" : "");
  const impactCls = (value: number) => (value > 0 ? "pos" : value < 0 ? "neg" : "");

  const title = single ? `调整建议值 · ${line?.part_code || ""}` : `批量调整 · ${batchLines.length} 行`;

  return (
    <>
      <Drawer
        title={title}
        onClose={requestClose}
        footer={
          single ? (
            <>
              <button className="btn" type="button" disabled={busy} onClick={() => quickAction(suggest, "恢复建议值")}>
                恢复建议值
              </button>
              <button className="btn" type="button" disabled={busy} onClick={() => quickAction(0, "本次排除")}>
                本次排除该零件
              </button>
              <span className="adjust-spacer" />
              <button className="btn" type="button" onClick={requestClose}>取消</button>
              <button className="btn btn-primary" type="button" disabled={busy} onClick={save}>
                {singleSave.isPending ? "保存中…" : "保存"}
              </button>
            </>
          ) : (
            <>
              <button className="btn" type="button" onClick={requestClose}>取消</button>
              <button className="btn btn-primary" type="button" disabled={busy} onClick={save}>
                {batchSave.isPending ? "保存中…" : `保存（${batchLines.length} 行）`}
              </button>
            </>
          )
        }
      >
        {single ? (
          <>
            <div className="adjust-part">{line?.part_code} {line?.part_name || ""}</div>
            <div className="adjust-sub">仓库 {line?.warehouse || "—"} ｜ 单位包装 {pack} 件/箱</div>
            <div className="adjust-stats">
              <div><span>需求</span><strong>{num(forecast)}</strong></div>
              <div><span>可用</span><strong>{num(avail)}</strong></div>
              <div><span>在途</span><strong>{num(intransit)}</strong></div>
              <div><span>标准库存</span><strong>{num(line?.y_std)}</strong></div>
              <div><span>覆盖天数</span><strong>{coverageDays == null ? "—" : num(coverageDays)}</strong></div>
            </div>
            <div className="adjust-suggest">
              <span>建议值（系统）</span>
              <strong>{num(suggest)} 件</strong>
            </div>
            <label className="adjust-field">
              <span>最终值 *</span>
              <input
                className="input"
                type="number"
                min={0}
                step={1}
                value={finalValue}
                onChange={(event) => setFinalValue(event.target.value)}
              />
            </label>
            {diffVsSuggest !== 0 && (
              <div className="adjust-diff">
                与建议相差{" "}
                <strong className={impactCls(diffVsSuggest)}>
                  {signed(diffVsSuggest)}{num(Math.abs(diffVsSuggest))}（{signed(pctVsSuggest)}{Math.abs(pctVsSuggest)}%）
                </strong>
              </div>
            )}
            <div className="adjust-impact">
              <div><span>数量</span><strong className={impactCls(diff)}>{signed(diff)}{num(Math.abs(diff))} 件</strong></div>
              <div><span>箱数</span><strong className={impactCls(deltaCartons)}>{signed(deltaCartons)}{num(Math.abs(deltaCartons), 2)} 箱</strong></div>
              <div><span>体积</span><strong className={impactCls(deltaVolume)}>{signed(deltaVolume)}{num(Math.abs(deltaVolume), 2)} m³</strong></div>
              <div><span>金额</span><strong className={impactCls(deltaAmountWan)}>{signed(deltaAmountWan)}{num(Math.abs(deltaAmountWan), 2)} 万元</strong></div>
            </div>
            <label className="adjust-field">
              <span>原因 *</span>
              <select className="input" value={reason} onChange={(event) => setReason(event.target.value)}>
                <option value="">请选择原因</option>
                {ADJUST_REASONS.map((item) => (
                  <option key={item} value={item}>{item}</option>
                ))}
              </select>
            </label>
            <label className="adjust-field">
              <span>备注</span>
              <input className="input" value={note} onChange={(event) => setNote(event.target.value)} placeholder="可选" />
            </label>
            <div className="adjust-validate">
              {overAvail ? (
                <span className="err">✗ 超出 可用+在途（{num(availablePlus)}）</span>
              ) : (
                <span className="ok">✓ 不超过 可用+在途（{num(availablePlus)}）</span>
              )}
              {belowPack && <span className="warn">⚠ 低于包装规格（{pack}），需备注</span>}
            </div>
          </>
        ) : (
          <>
            <div className="plan-adjust-summary">
              已选 <strong>{batchLines.length}</strong> 行，合计建议{" "}
              <strong>{num(batchSuggest)} 件 / {num(batchAmountWan, 2)} 万元</strong>
            </div>
            <label className="adjust-field">
              <span>操作</span>
              <Seg
                items={[
                  { key: "set0", label: "置 0" },
                  { key: "restore", label: "恢复建议值" },
                  { key: "percent", label: "按比例 %" },
                  { key: "round", label: "按包装取整" },
                  { key: "exclude", label: "本次排除" },
                ]}
                value={op}
                onChange={(key) => setOp(key)}
              />
            </label>
            {op === "percent" && (
              <label className="adjust-field">
                <span>比例（可为负）</span>
                <input className="input" type="number" step="1" value={pct} onChange={(event) => setPct(event.target.value)} />
              </label>
            )}
            <label className="adjust-field">
              <span>原因 *</span>
              <select className="input" value={reason} onChange={(event) => setReason(event.target.value)}>
                <option value="">请选择原因</option>
                {ADJUST_REASONS.map((item) => (
                  <option key={item} value={item}>{item}</option>
                ))}
              </select>
            </label>
            <label className="adjust-field">
              <span>备注</span>
              <input className="input" value={note} onChange={(event) => setNote(event.target.value)} placeholder="可选" />
            </label>
            <div className="adjust-impact">
              <div><span>数量影响</span><strong className={impactCls(batchDeltaQty)}>{signed(batchDeltaQty)}{num(Math.abs(batchDeltaQty))} 件</strong></div>
              <div><span>金额影响</span><strong className={impactCls(batchDeltaAmountWan)}>{signed(batchDeltaAmountWan)}{num(Math.abs(batchDeltaAmountWan), 2)} 万元</strong></div>
              <div><span>体积影响</span><strong className={impactCls(batchDeltaVolume)}>{signed(batchDeltaVolume)}{num(Math.abs(batchDeltaVolume), 2)} m³</strong></div>
            </div>
          </>
        )}
      </Drawer>
      {confirmOpen && (
        <ConfirmDialog
          title="放弃本次调整？"
          impact="有未保存的改动，关闭后将丢失。"
          danger
          confirmLabel="放弃改动"
          onConfirm={() => { setConfirmOpen(false); onClose(); }}
          onCancel={() => setConfirmOpen(false)}
        />
      )}
    </>
  );
}

function LinesSection({ run, canEdit }: { run: any; canEdit: boolean }) {
  const [onlySuggest, setOnlySuggest] = useState(true);
  const [q, setQ] = useState("");
  const [page, setPage] = useState(1);
  const [sort, setSort] = useState("");
  const [sortDir, setSortDir] = useState<"asc" | "desc">("desc");
  const [conds, setConds] = useState<FilterCond[]>([]);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [adjustOpen, setAdjustOpen] = useState(false);
  const [colsOpen, setColsOpen] = useState(false);
  const [adjustLine, setAdjustLine] = useState<any | null>(null);
  const toast = useApp((state) => state.toast);
  const queryClient = useQueryClient();
  const quickOverride = useMutation({
    mutationFn: (input: { id: number; qty: number; reason: string }) =>
      api(`/api/plan/lines/${input.id}`, { method: "PUT", body: { qty: input.qty, reason: input.reason } }),
    onSuccess: () => {
      toast("已更新");
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const clearFilters = () => {
    setOnlySuggest(true);
    setQ("");
    setSort("");
    setSortDir("desc");
    setConds([]);
    setPage(1);
  };
  const pageSize = 100;
  const counts = run.counts || {};

  // 列池、默认列宽、当前用户的列配置都来自同一个接口
  const columns = useQuery({
    queryKey: ["plan", "columns", run.id],
    queryFn: () => api<any>("/api/plan/lines-prefs", { query: { run_id: run.id } }),
  });

  const pool: { field: string; header: string; kind: string }[] = columns.data?.pool || [];
  const facets: Record<string, string[]> = columns.data?.facets || {};
  const kindOf = (field: string) => pool.find((item) => item.field === field)?.kind || "num";
  /** 条件没填完就不下发，避免半截条件把结果筛空。 */
  const apiFilters = conds
    .filter((c) => c.field && (NO_VALUE_OPS.has(c.op) || (c.value !== "" && (c.op !== "between" || c.value2 !== ""))))
    .map((c) => ({ field: c.field, op: c.op, value: c.op === "between" ? `${c.value},${c.value2}` : c.value }));

  const lines = useQuery({
    queryKey: ["plan", "lines", run.id, onlySuggest, q, page, sort, sortDir, apiFilters],
    queryFn: () =>
      api<any>(`/api/plan/runs/${run.id}/lines`, {
        query: {
          only_suggest: onlySuggest ? 1 : 0,
          q,
          page,
          page_size: pageSize,
          sort: sort || undefined,
          sort_dir: sortDir,
          filters: apiFilters.length ? JSON.stringify(apiFilters) : undefined,
        },
      }),
  });

  const rows = lines.data?.rows || [];
  const headerOf: Record<string, string> = Object.fromEntries(
    pool.map((item) => [item.field, item.header])
  );
  const defaultW: Record<string, number> = columns.data?.defaults || {};
  const prefs = columns.data?.prefs || { fields: [], widths: {} };
  const shownFields: string[] = prefs.fields || [];
  const userW: Record<string, number> = prefs.widths || {};
  /** 列宽：用户手工覆盖优先，否则用按本批数据算出的默认宽。 */
  const widthOf = (field: string): number => userW[field] || defaultW[field] || 60;
  /** 冻结列的 left 必须跟着实际列宽走，否则用户改宽后会错位。 */
  const colW = (field: string): CSSProperties => {
    const px = widthOf(field);
    const style: CSSProperties = { width: px, minWidth: px };
    if (field === "part_code") style.left = CHECK_WIDTH;
    if (field === "part_name") style.left = CHECK_WIDTH + widthOf("part_code");
    return style;
  };
  const tableWidth = shownFields.reduce((sum, f) => sum + widthOf(f), CHECK_WIDTH + MENU_WIDTH);
  const selectedLines = rows.filter((line: any) => selected.has(Number(line.id)));
  const toggleLine = (id: number) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };
  const allChecked = rows.length > 0 && rows.every((line: any) => selected.has(Number(line.id)));

  // 依赖只放稳定的状态引用：apiFilters 每次渲染都会重建新数组（filter/map），
  // 放进依赖里会让 setSelected 在每次渲染后再次触发渲染，形成死循环（CPU 打满、点击无响应），
  // 周期性地重置勾选也没有意义，所以只在筛选/按钮/排序等真实条件变化时清空。
  useEffect(() => {
    setSelected(new Set());
  }, [page, q, onlySuggest, sort, sortDir, conds]);

  const addCond = () => {
    const first = pool[0]?.field || "part_code";
    setConds((prev) => [...prev, { id: nextCondId++, field: first, op: "eq", value: "", value2: "" }]);
  };
  const patchCond = (id: number, patch: Partial<FilterCond>) => {
    setConds((prev) => prev.map((c) => (c.id === id ? { ...c, ...patch } : c)));
    setPage(1);
  };
  const dropCond = (id: number) => {
    setConds((prev) => prev.filter((c) => c.id !== id));
    setPage(1);
  };

  return (
    <>
      <div className="plan-linebar">
        <div className="plan-view-tabs">
          <button className={onlySuggest ? "on" : ""} onClick={() => { setOnlySuggest(true); setPage(1); }}>
            建议明细 <span>{num(counts.suggest_parts)}</span>
          </button>
          <button className={!onlySuggest ? "on" : ""} onClick={() => { setOnlySuggest(false); setPage(1); }}>
            全部明细 <span>{num(counts.all_parts ?? counts.lines)}</span>
          </button>
        </div>
        <button className="btn btn-sm" onClick={() => setColsOpen(true)}>配置列</button>
        <select
          className="input"
          aria-label="排序字段"
          value={sort}
          onChange={(event) => {
            setSort(event.target.value);
            setPage(1);
          }}
        >
          <option value="">默认排序（建议调拨）</option>
          {pool.filter((item) => item.kind === "num").map((item) => (
            <option key={item.field} value={item.field}>{item.header}</option>
          ))}
        </select>
        <button
          className="btn btn-sm"
          disabled={!sort}
          onClick={() => { setSortDir((d) => (d === "desc" ? "asc" : "desc")); setPage(1); }}
          aria-label="切换升序降序"
        >
          {sortDir === "desc" ? "降序 ↓" : "升序 ↑"}
        </button>
        <input
          className="input"
          placeholder="搜索零件号 / 名称"
          value={q}
          onChange={(event) => {
            setQ(event.target.value);
            setPage(1);
          }}
        />
        <span className="muted">
          {lines.isLoading ? "加载中…" : `共 ${num(lines.data?.total)} 行`}
        </span>
        {canEdit && (
          <button
            className="btn"
            disabled={selected.size === 0}
            onClick={() => setAdjustOpen(true)}
          >
            批量调整{selected.size ? `（${selected.size}）` : ""}
          </button>
        )}
      </div>

      <div className="plan-filter-bar">
        {conds.map((cond) => {
          const kind = kindOf(cond.field);
          const ops = kind === "text" ? TEXT_OPS : NUM_OPS;
          const options = facets[cond.field];
          const noValue = NO_VALUE_OPS.has(cond.op);
          return (
            <div className="plan-filter-row" key={cond.id}>
              <select
                className="input"
                aria-label="筛选字段"
                value={cond.field}
                onChange={(event) => {
                  const field = event.target.value;
                  patchCond(cond.id, { field, op: kindOf(field) === "text" ? "eq" : "gt", value: "", value2: "" });
                }}
              >
                {pool.map((item) => (
                  <option key={item.field} value={item.field}>{item.header}</option>
                ))}
              </select>
              <select
                className="input"
                aria-label="筛选条件"
                value={cond.op}
                onChange={(event) => patchCond(cond.id, { op: event.target.value })}
              >
                {ops.map((op) => (
                  <option key={op.value} value={op.value}>{op.label}</option>
                ))}
              </select>
              {!noValue && (options && (cond.op === "eq" || cond.op === "ne") ? (
                <select
                  className="input"
                  aria-label="筛选值"
                  value={cond.value}
                  onChange={(event) => patchCond(cond.id, { value: event.target.value })}
                >
                  <option value="">请选择…</option>
                  {options.map((option) => (
                    <option key={option} value={option}>
                      {cond.field === "reason_code" ? REASON_LABEL[option] || option : option}
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  className="input"
                  type={kind === "text" ? "text" : "number"}
                  placeholder={cond.op === "in" ? "多个值用逗号分隔" : cond.op === "between" ? "下限" : "值"}
                  value={cond.value}
                  onChange={(event) => patchCond(cond.id, { value: event.target.value })}
                  aria-label="筛选值"
                />
              ))}
              {!noValue && cond.op === "between" && (
                <input
                  className="input"
                  type="number"
                  placeholder="上限"
                  value={cond.value2}
                  onChange={(event) => patchCond(cond.id, { value2: event.target.value })}
                  aria-label="筛选上限"
                />
              )}
              <button
                className="btn btn-sm"
                onClick={() => dropCond(cond.id)}
                aria-label="删除该筛选条件"
              >
                ×
              </button>
            </div>
          );
        })}
        <button className="btn btn-sm" onClick={addCond}>+ 添加筛选条件</button>
        {(conds.length > 0 || sort || q) && (
          <button className="btn btn-sm" onClick={clearFilters}>清除全部</button>
        )}
      </div>

      {lines.isLoading || columns.isLoading ? (
        <Loading text="明细加载中" />
      ) : lines.error ? (
        <Empty title="明细加载失败" hint={errText(lines.error)} />
      ) : columns.error ? (
        <Empty title="列配置加载失败" hint={errText(columns.error)} />
      ) : (
        <>
          <div className="plan-scroll-hint">表格较宽，可横向滚动查看全部列 →</div>
          <div className="tbl-wrap plan-table-wrap">
          <table
            className="tbl plan-table"
            style={{ width: tableWidth, minWidth: tableWidth }}
          >
            <thead>
              <tr>
                <th className="plan-check">
                  <input
                    type="checkbox"
                    aria-label="全选本页"
                    checked={allChecked}
                    disabled={!canEdit}
                    onChange={() =>
                      setSelected(allChecked ? new Set() : new Set(rows.map((line: any) => Number(line.id))))
                    }
                  />
                </th>
                {shownFields.map((field) => (
                  <th
                    key={field}
                    className={
                      field === "part_code"
                        ? "plan-part"
                        : field === "part_name"
                        ? "plan-name"
                        : "num"
                    }
                    style={colW(field)}
                  >
                    {headerOf[field] || field}
                  </th>
                ))}
                <th className="plan-row-menu" aria-label="操作" />
              </tr>
            </thead>
            <tbody>
              {rows.map((line: any) => (
                <tr key={line.id} className={(line.override_reason || "").startsWith("本次排除") ? "is-excluded" : line.override_qty != null ? "is-adjusted" : ""}>
                  <td className="plan-check">
                    <input
                      type="checkbox"
                      aria-label={`选择 ${line.part_code}`}
                      checked={selected.has(Number(line.id))}
                      disabled={!canEdit}
                      onChange={() => toggleLine(Number(line.id))}
                    />
                  </td>
                  {shownFields.map((field) =>
                    field === "ab_final" ? (
                      <td key={field} className="num" style={colW(field)}>
                        <FinalQtyCell line={line} editable={canEdit} onAdjust={setAdjustLine} onRestore={(l) => quickOverride.mutate({ id: l.id, qty: Number(l.aa_suggest ?? 0), reason: "恢复建议值" })} />
                      </td>
                    ) : field === "part_name" ? (
                      <td key={field} className="plan-name" style={colW(field)} title={line.part_name || undefined}>
                        <span>{line.part_name || "—"}</span>
                        {line.ag_no_transfer ? (
                          <>
                            {" "}
                            <Badge kind="muted">不调拨</Badge>
                          </>
                        ) : null}
                      </td>
                    ) : (
                      <td
                        key={field}
                        className={field === "part_code" ? "mono plan-part" : "num"}
                        style={colW(field)}
                      >
                        {cellText(line, field)}
                      </td>
                    )
                  )}
                  <td className="plan-row-menu">
                    <RowMenu line={line} onAdjust={setAdjustLine} onExclude={(l) => quickOverride.mutate({ id: l.id, qty: 0, reason: "本次排除" })} />
                  </td>
                </tr>
              ))}
              {rows.length === 0 && (
                <tr>
                  <td colSpan={shownFields.length + 2}>
                    <Empty
                      title="没有符合条件的明细"
                      hint={onlySuggest ? "可切换到“全部明细”查看。" : "调整搜索条件。"}
                      action={<button className="btn" onClick={clearFilters}>清空筛选</button>}
                    />
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        </>
      )}

      <Pager
        page={page}
        pageSize={pageSize}
        total={Number(lines.data?.total || 0)}
        onPage={setPage}
      />

      {colsOpen && (
        <LinesColumnsConfig
          runId={run.id}
          onClose={() => setColsOpen(false)}
          onSaved={() => {
            setColsOpen(false);
            void queryClient.invalidateQueries({ queryKey: ["plan", "columns", run.id] });
          }}
        />
      )}
      {(adjustLine || adjustOpen) && (
        <AdjustDrawer
          key={adjustLine ? adjustLine.id : "batch"}
          run={run}
          line={adjustLine}
          lines={adjustOpen ? selectedLines : null}
          onClose={() => {
            setAdjustLine(null);
            setAdjustOpen(false);
          }}
          onSaved={adjustOpen ? () => setSelected(new Set()) : undefined}
        />
      )}
    </>
  );
}

function FinalQtyCell({ line, editable, onAdjust, onRestore }: { line: any; editable: boolean; onAdjust?: (line: any) => void; onRestore?: (line: any) => void }) {
  const initial = Number(line.ab_final ?? 0);
  const excluded = (line.override_reason || "").startsWith("本次排除");
  const adjusted = line.override_qty != null && !excluded;
  const delta = adjusted ? initial - Number(line.aa_suggest ?? 0) : 0;
  if (excluded) {
    return (
      <span className="qty-cell-excluded">
        <Badge kind="muted">本次排除</Badge>
        <button type="button" className="btn btn-sm" onClick={() => onRestore?.(line)}>
          恢复
        </button>
      </span>
    );
  }
  return (
    <button
      type="button"
      className={`qty-cell${editable ? " editable" : ""}`}
      aria-disabled={!editable}
      title={editable ? "打开调整抽屉" : "仅计算完成的计划可改量"}
      aria-label={editable ? undefined : `${num(initial)}，不可修改：仅计算完成的计划可改量`}
      onClick={() => {
        if (!editable) return;
        onAdjust?.(line);
      }}
    >
      {adjusted ? <strong>{num(initial)}</strong> : num(initial)}
      {adjusted && delta !== 0 ? (
        <span className={`qty-delta${delta > 0 ? " pos" : " neg"}`}>{delta > 0 ? "+" : ""}{num(delta)}</span>
      ) : null}
      {adjusted ? <span className="qty-dot" title="已人工调整" /> : null}
    </button>
  );
}

function RowMenu({ line, onAdjust, onExclude }: { line: any; onAdjust: (line: any) => void; onExclude: (line: any) => void }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDoc = (event: MouseEvent) => {
      if (ref.current && !ref.current.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", onDoc);
    return () => document.removeEventListener("mousedown", onDoc);
  }, [open]);
  return (
    <div className="row-menu" ref={ref}>
      <button type="button" className="row-menu-btn" aria-label={`操作 ${line.part_code}`} onClick={() => setOpen((value) => !value)}>
        ⋯
      </button>
      {open && (
        <div className="row-menu-pop">
          <button type="button" onClick={() => { setOpen(false); onAdjust(line); }}>调整</button>
          <button type="button" onClick={() => { setOpen(false); onExclude(line); }}>本次排除</button>
          <button type="button" disabled title="暂无计算过程数据">计算过程</button>
          <button type="button" disabled title="暂无历史数据">历史</button>
        </div>
      )}
    </div>
  );
}

function QualitySection({ rows, sources }: { rows: any[]; sources: any[] }) {
  const toast = useApp((state) => state.toast);
  const [view, setView] = useState<any>(null);
  const [q, setQ] = useState("");
  const [severity, setSeverity] = useState("all");
  if (!rows.length) return <Empty title="没有数据质量提醒" hint="主数据、价格、不做调拨清单均已匹配。" />;
  const codes: string[] = view?.codes || [];
  const shown = codes.filter((code) => !q.trim() || code.toLowerCase().includes(q.trim().toLowerCase()));
  const totalCodes = rows.reduce((sum, row) => sum + Number(row.codes_total || row.count || 0), 0);
  const filtered = severity === "all" ? rows : rows.filter((row) => row.level === severity);
  const exportCodes = () => {
    const header = "类型,严重度,编码";
    const lines: string[] = [];
    for (const row of filtered) {
      for (const code of (row.codes || []) as string[]) {
        lines.push([row.title || row.code, row.level, code].join(","));
      }
    }
    const csv = [header, ...lines].join("\n");
    const blob = new Blob(["\ufeff" + csv], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "质量编码清单.csv";
    anchor.click();
    URL.revokeObjectURL(url);
  };

  const copyAll = async () => {
    const text = codes.join("\n");
    try {
      if (!navigator.clipboard?.writeText) throw new Error("clipboard unavailable");
      await navigator.clipboard.writeText(text);
    } catch {
      const area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      document.body.removeChild(area);
    }
    toast("编码已复制");
  };
  return (
    <>
      <div className="plan-quality-head">
        <span className="muted">
          {num(rows.length)} 类 {num(totalCodes)} 个编码
        </span>
        <div className="plan-quality-tools">
          <Seg
            items={[
              { key: "all", label: "全部" },
              { key: "warn", label: "警告", count: rows.filter((row) => row.level === "warn").length },
              { key: "info", label: "提示", count: rows.filter((row) => row.level === "info").length },
              { key: "error", label: "错误", count: rows.filter((row) => row.level === "error").length },
            ]}
            value={severity}
            onChange={setSeverity}
          />
          <button className="btn" onClick={exportCodes}>导出编码</button>
        </div>
      </div>
      {!filtered.length ? (
        <Empty title="没有匹配严重度的提醒" hint="调整严重度筛选后再看。" />
      ) : (
        <div className="plan-quality-list">
          {filtered.map((row) => {
            const srcKind = QUALITY_SOURCE[row.code];
            const src = srcKind ? sources.find((source: any) => source.kind === srcKind) : null;
            return (
              <div className="plan-quality-item" key={row.id}>
                <div className="plan-quality-item-head">
                  <Badge kind={row.level === "error" ? "danger" : row.level === "info" ? "info" : "warn"}>
                    {row.title || row.code}
                  </Badge>
                  <span className="muted">
                    {QUALITY_GROUPS[row.code] || "其他"} · {row.code}
                  </span>
                  <button className="btn small" onClick={() => { setQ(""); setView(row); }}>
                    查看编码（{num(row.codes_total || 0)}）
                  </button>
                </div>
                <p className="plan-quality-item-msg">{row.message || row.detail || "—"}</p>
                <div className="plan-quality-item-metrics">
                  <span>编码数 <strong>{num(row.codes_total || row.count || 0)}</strong></span>
                  <span>影响零件 <strong>{num(row.codes_total || row.count || 0)}</strong></span>
                  <span>影响金额 <strong>—</strong></span>
                  <span>严重度 <strong>{row.level === "error" ? "错误" : row.level === "info" ? "提示" : "警告"}</strong></span>
                </div>
                <div className="plan-quality-item-foot">
                  <span className="muted">{QUALITY_HINT[row.code] || "核对对应数据源。"}</span>
                  <Link to="/plan/sources" className="plan-hint">
                    去{src ? `「${KIND_LABEL[src.kind] || srcKind}${src.name ? ` · ${src.name}` : ""}」` : "数据源"}处理 →
                  </Link>
                </div>
              </div>
            );
          })}
        </div>
      )}
      {view && (
        <Modal
          title={`${view.title || view.code} · ${num(view.codes_total || 0)} 个异常编码`}
          onClose={() => setView(null)}
          wide
          footer={
            <>
              <button
                className="btn"
                onClick={() => void copyAll()}
              >
                复制全部
              </button>
              <button className="btn btn-primary" onClick={() => setView(null)}>关闭</button>
            </>
          }
        >
          <input
            className="input"
            placeholder="搜索编码"
            value={q}
            onChange={(event) => setQ(event.target.value)}
          />
          {view.codes_truncated ? (
            <p className="muted" style={{ fontSize: 12 }}>
              仅展示已保存的前 {num(codes.length)} 个编码，完整编码请从源文件复核。
            </p>
          ) : null}
          <div className="plan-code-list">
            {shown.map((code: string) => (
              <div key={code} className="mono">{code}</div>
            ))}
            {shown.length === 0 && <Empty title="没有匹配的编码" />}
          </div>
        </Modal>
      )}
    </>
  );
}

function RecordsSection({
  runId,
  base,
  status,
  canOverride,
}: {
  runId: number;
  base: string;
  status: string;
  canOverride: boolean;
}) {
  const overrides = useQuery({
    queryKey: ["plan", "run-overrides", runId],
    queryFn: () => api<any>(`/api/plan/runs/${runId}/overrides`),
  });
  const queryClient = useQueryClient();
  const toast = useApp((state) => state.toast);
  const undo = useMutation({
    mutationFn: (row: any) =>
      api(`/api/plan/lines/${row.line_id}`, { method: "PUT", body: { qty: row.old_qty, reason: "撤销调整" } }),
    onSuccess: () => {
      toast("已撤销调整");
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });
  if (overrides.isLoading) return <Loading text="正在加载调整记录" />;
  if (overrides.error) return <Empty title="调整记录加载失败" hint={errText(overrides.error)} />;
  const rows = overrides.data?.rows || [];
  const summary = overrides.data?.summary || { count: 0, delta_part: 0, delta_amount: 0 };
  if (!rows.length)
    return (
      <Empty
        title="还没有人工调整"
        hint="在“建议明细”的最终量上点击即可修改。"
        action={<Link className="btn" to={base}>去建议明细改量</Link>}
      />
    );
  const undoable = canOverride && (status === "draft" || status === "ready");
  return (
    <>
      <div className="plan-records-summary">
        <span className="muted">{num(summary.count)} 条调整，净影响</span>
        <strong className={summary.delta_part > 0 ? "pos" : summary.delta_part < 0 ? "neg" : ""}>
          {summary.delta_part > 0 ? "+" : ""}
          {num(summary.delta_part)} 件
        </strong>
        <span className="muted"> / </span>
        <strong className={summary.delta_amount > 0 ? "pos" : summary.delta_amount < 0 ? "neg" : ""}>
          {summary.delta_amount > 0 ? "+" : ""}
          {money(summary.delta_amount)}
        </strong>
      </div>
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th>零件</th>
              <th className="num">建议值</th>
              <th className="num">最终值</th>
              <th className="num">差额</th>
              <th className="num">影响（件/箱/m³/万元）</th>
              <th>原因</th>
              <th>调整人</th>
              <th>时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row: any) => {
              const imp = row.impact || { part: 0, carton: 0, volume: 0, amount: 0 };
              return (
                <tr key={row.id}>
                  <td className="mono">{row.part_code || "—"}</td>
                  <td className="num">{num(row.old_qty)}</td>
                  <td className="num">{num(row.new_qty)}</td>
                  <td className="num">
                    <span className={row.delta > 0 ? "qty-delta pos" : row.delta < 0 ? "qty-delta neg" : ""}>
                      {row.delta > 0 ? "+" : ""}
                      {num(row.delta)}
                    </span>
                  </td>
                  <td className="num">
                    {imp.part > 0 ? "+" : ""}
                    {num(imp.part)} / {imp.carton > 0 ? "+" : ""}
                    {num(imp.carton)} / {imp.volume > 0 ? "+" : ""}
                    {num(imp.volume, 2)} / {imp.amount > 0 ? "+" : ""}
                    {money(imp.amount)}
                  </td>
                  <td>{row.reason || "—"}</td>
                  <td>{row.username || "—"}</td>
                  <td className="muted">{row.created_at || "—"}</td>
                  <td>
                    {undoable ? (
                      <button className="btn small" disabled={undo.isPending} onClick={() => undo.mutate(row)}>
                        撤销
                      </button>
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </>
  );
}

function Pager({
  page,
  pageSize,
  total,
  onPage,
}: {
  page: number;
  pageSize: number;
  total: number;
  onPage: (page: number) => void;
}) {
  const pages = Math.max(1, Math.ceil(total / pageSize));
  return (
    <div className="plan-pager">
      <span className="muted">
        第 {num(page)} / {num(pages)} 页，共 {num(total)} 行
      </span>
      <button className="btn" disabled={page <= 1} onClick={() => onPage(page - 1)}>
        上一页
      </button>
      <button className="btn" disabled={page >= pages} onClick={() => onPage(page + 1)}>
        下一页
      </button>
    </div>
  );
}
