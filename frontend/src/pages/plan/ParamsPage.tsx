import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation } from "react-router-dom";

import { Empty, Loading, PageHead, Panel } from "../../components/ui";
import { api } from "../../lib/api";
import { hasPerm, useApp } from "../../lib/store";
import { errText } from "./shared";

const FIELDS: {
  key: string;
  label: string;
  hint?: string;
  type?: "number" | "select" | "text";
  step?: string;
  options?: { value: string; label: string }[];
}[] = [
  {
    key: "demand_mode",
    label: "月均口径",
    hint: "默认“六月加权 + 当月折算”：完整月按 1-6 权重，当月按已覆盖天数折算后占 20%。",
    type: "select",
    options: [
      { value: "blend_current", label: "六月加权 + 当月折算（默认）" },
      { value: "complete_months", label: "只看完整月份（6-11月）" },
      { value: "current_scaled", label: "当月折算为整月" },
      { value: "current_raw", label: "当月原始数" },
    ],
  },
  { key: "current_weight", label: "当月权重", hint: "0～0.5，默认 0.2；只对 blend_current 生效。", type: "number", step: "0.05" },
  { key: "current_cap_ratio", label: "当月折算封顶", hint: "当月折算不超过最近完整月的倍数，默认 1.5。", type: "number", step: "0.1" },
  { key: "service_level", label: "目标服务水平", hint: "V1.5 安全库存使用；0.5～0.99，默认 0.95。", type: "number", step: "0.01" },
  { key: "lead_time_days", label: "补货提前期（天）", hint: "V1.5 安全库存使用；零件级 L/T 优先，未配置时按 30 天。", type: "number", step: "1" },
  { key: "review_period_days", label: "补货复核周期（天）", hint: "V1.5 使用，默认 7 天。", type: "number", step: "1" },
  { key: "min_safety_days", label: "最小安全库存天数", hint: "按预测日需求兜底，默认 7 天；间歇件不再出现 0 安全库存。", type: "number", step: "1" },
  {
    key: "forecast_method",
    label: "预测方法",
    hint: "V1.5 使用；auto 会按回测误差自动选择。",
    type: "select",
    options: [
      { value: "auto", label: "自动选择" },
      { value: "ses", label: "SES 指数平滑" },
      { value: "holt", label: "Holt 趋势" },
      { value: "holt_winters", label: "Holt-Winters 季节" },
      { value: "croston", label: "Croston 间歇需求" },
      { value: "lightgbm", label: "LightGBM（V2）" },
    ],
  },
  { key: "forecast_window_months", label: "预测回看月数", hint: "默认 6，范围 3～36。", type: "number", step: "1" },
  { key: "min_history_months", label: "最少历史月数", hint: "不足时回退完整月加权，默认 6。", type: "number", step: "1" },
  { key: "outlier_winsor_pct", label: "异常值缩尾分位", hint: "默认 0.99，V1.5 使用。", type: "number", step: "0.01" },
  { key: "max_transfer_ratio", label: "单次调拨上限倍数", hint: "相对标准库存，默认 1.5；V2 多仓使用。", type: "number", step: "0.1" },
  { key: "dc_reserve_ratio", label: "总仓留存比例", hint: "总仓至少保留可用库存的比例，默认 0.1；V2 使用。", type: "number", step: "0.01" },
  {
    key: "seasonality_enabled",
    label: "启用季节因子",
    hint: "V1.5 使用；历史不足 12 个月时自动忽略。",
    type: "select",
    options: [
      { value: "true", label: "是" },
      { value: "false", label: "否" },
    ],
  },
  {
    key: "pack_rule",
    label: "包装取值",
    hint: "默认调拨SNP优先；parity 对账时用翻包SNP优先。",
    type: "select",
    options: [
      { value: "transfer_first", label: "调拨SNP → 翻包SNP → 1" },
      { value: "wrap_first", label: "翻包SNP → 调拨SNP → 1" },
    ],
  },
  { key: "plan_freq", label: "计划频率", hint: "默认每周三、周六；其余时间可随时补充。", type: "text" },
  { key: "keep_runs", label: "保留批次数", hint: "默认 24。", type: "number", step: "1" },
  { key: "keep_sources", label: "保留源文件天数", hint: "默认 90。", type: "number", step: "1" },
];

const RULES: Record<string, [number, number, string]> = {
  current_weight: [0, 0.5, "当月权重需在 0～0.5"],
  current_cap_ratio: [1, 3, "当月折算封顶需在 1～3"],
  service_level: [0.5, 0.99, "服务水平需在 0.5～0.99"],
  lead_time_days: [1, 180, "提前期需在 1～180 天"],
  review_period_days: [0, 90, "复核周期需在 0～90 天"],
  min_safety_days: [0, 30, "最小安全库存天数需在 0～30"],
  forecast_window_months: [3, 36, "预测回看月数需在 3～36"],
  min_history_months: [1, 24, "最少历史月数需在 1～24"],
  outlier_winsor_pct: [0.5, 0.999, "缩尾分位需在 0.5～0.999"],
  max_transfer_ratio: [1, 3, "单次调拨上限倍数需在 1～3"],
  dc_reserve_ratio: [0, 0.5, "总仓留存比例需在 0～0.5"],
  keep_runs: [1, 120, "保留批次数需在 1～120"],
  keep_sources: [7, 365, "保留源文件天数需在 7～365"],
};

const FIELD_GROUPS: Record<string, string> = {
  demand_mode: "需求口径",
  current_weight: "需求口径",
  current_cap_ratio: "需求口径",
  forecast_method: "预测方法",
  forecast_window_months: "预测方法",
  min_history_months: "预测方法",
  outlier_winsor_pct: "预测方法",
  seasonality_enabled: "预测方法",
  service_level: "安全库存",
  lead_time_days: "安全库存",
  review_period_days: "安全库存",
  min_safety_days: "安全库存",
  max_transfer_ratio: "调拨与多仓",
  dc_reserve_ratio: "调拨与多仓",
  pack_rule: "调拨与多仓",
  plan_freq: "保留策略",
  keep_runs: "保留策略",
  keep_sources: "保留策略",
};

const GROUP_ORDER = ["需求口径", "预测方法", "安全库存", "调拨与多仓", "保留策略"];

function paramError(key: string, value: string | undefined, draft: Record<string, string>): string {
  if (value === undefined || value === "") return "必填";
  const rule = RULES[key];
  if (rule) {
    if (Number.isNaN(Number(value))) return "请输入数字";
    const number = Number(value);
    if (number < rule[0] || number > rule[1]) return rule[2];
  }
  if (key === "min_history_months") {
    const window = Number(draft.forecast_window_months);
    if (!Number.isNaN(window) && Number(value) > window) {
      return "最少历史月数不能大于预测回看月数";
    }
  }
  return "";
}

const SOURCE_LABEL: Record<string, { text: string; className: string }> = {
  default: { text: "默认", className: "badge" },
  global: { text: "全局", className: "badge ok" },
  warehouse: { text: "单仓", className: "badge warn" },
};

export default function ParamsPage() {
  const toast = useApp((state) => state.toast);
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const canEdit = hasPerm(me, "action.plan.params");
  const inV2 = useLocation().pathname.startsWith("/plan/v2");
  const [scope, setScope] = useState("");
  const [draft, setDraft] = useState<Record<string, string>>({});

  const meta = useQuery<{ warehouses: { code: string; name: string; kind: string }[] }>({
    queryKey: ["plan", "meta"],
    queryFn: () => api("/api/plan/meta"),
  });
  const params = useQuery<{ warehouse: string; values: Record<string, string>; sources?: Record<string, string> }>({
    queryKey: ["plan", "params", scope],
    queryFn: () => api(`/api/plan/params?warehouse=${encodeURIComponent(scope)}`),
  });

  useEffect(() => {
    if (params.data) setDraft({ ...params.data.values });
  }, [params.data]);

  const errors = Object.fromEntries(
    FIELDS.map((field) => [field.key, paramError(field.key, draft[field.key], draft)]).filter(([, text]) => Boolean(text)),
  );
  const invalid = Object.keys(errors).length > 0;

  const save = useMutation({
    mutationFn: () =>
      api<{ warehouse: string; values: Record<string, string> }>("/api/plan/params", {
        method: "PUT",
        body: { warehouse: scope, values: draft },
      }),
    onSuccess: (data) => {
      toast(scope ? `已保存 ${scope} 的单仓参数` : "全局参数已保存");
      setDraft({ ...data.values });
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });

  const restore = useMutation({
    mutationFn: (key: string) =>
      api(`/api/plan/params?warehouse=${encodeURIComponent(scope)}&key=${encodeURIComponent(key)}`, { method: "DELETE" }),
    onSuccess: () => {
      toast("已恢复继承全局");
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });

  if (params.isLoading) return <Loading text="正在加载参数" />;
  if (params.error) return <Empty title="参数加载失败" hint={errText(params.error)} />;

  return (
    <>
      <PageHead
        title={inV2 ? "V2 参数" : "参数"}
        sub="全局默认 + 分仓覆盖；保存后对新计算生效，已完成批次不自动变化。"
      />
      {invalid && (
        <div className="plan-warn">有参数超出允许范围，请按字段下方提示修正后再保存。</div>
      )}
      <Panel
      title="计划参数"
      sub="保存后对新计算生效；已完成的计划批次不会自动变化。"
      actions={
        <>
          <button className="btn" disabled={!canEdit} onClick={() => setDraft({ ...(params.data?.values || {}) })}>
            还原
          </button>
          <button className="btn btn-primary" disabled={!canEdit || invalid || save.isPending} onClick={() => save.mutate()}>
            {save.isPending ? "保存中…" : "保存参数"}
          </button>
        </>
      }
    >
      {inV2 && (
        <div className="plan-warn">
          全局默认供所有版本使用；单仓参数只覆盖该仓，未设置的项继续继承全局默认。已完成的批次不会自动变化。
        </div>
      )}
      <div className="form-row">
        <label>参数作用域</label>
        <select className="input" disabled={!canEdit} value={scope} onChange={(event) => setScope(event.target.value)}>
          <option value="">全局默认（所有仓库）</option>
          {(meta.data?.warehouses || []).filter((warehouse) => warehouse.kind === "branch").map((warehouse) => (
            <option key={warehouse.code} value={warehouse.code}>
              {warehouse.name}（{warehouse.code}）
            </option>
          ))}
        </select>
        <div className="plan-hint">
          建议先配全局默认，再只对提前期/服务水平确实不同的仓做单仓覆盖。当前查看：{scope || "全局默认"}；总仓作为上级仓库，不参与参数与预测。
        </div>
      </div>
      <div className="plan-params">
        {GROUP_ORDER.map((group) => {
          const groupFields = FIELDS.filter((field) => FIELD_GROUPS[field.key] === group);
          if (!groupFields.length) return null;
          const groupErrors = groupFields.filter((field) => errors[field.key]);
          return (
            <div className="plan-params-group" key={group}>
              <div className="plan-params-group-head">
                <span>{group}</span>
                {groupErrors.length > 0 && (
                  <span className="badge danger">{groupErrors.length} 项未通过</span>
                )}
              </div>
              {groupFields.map((field) => {
                const source = params.data?.sources?.[field.key];
                const sourceMeta = source ? SOURCE_LABEL[source] : undefined;
                const overridden = Boolean(scope) && source === "warehouse";
                return (
                  <div className="form-row" key={field.key}>
                    <label>
                      {field.label}
                      {sourceMeta && (
                        <span className={sourceMeta.className} style={{ marginLeft: 8 }}>
                          {sourceMeta.text}
                        </span>
                      )}
                    </label>
                    {field.type === "select" ? (
                      <select
                        className="input"
                        disabled={!canEdit}
                        value={draft[field.key] ?? ""}
                        onChange={(event) => setDraft({ ...draft, [field.key]: event.target.value })}
                      >
                        {(field.options || []).map((option) => (
                          <option key={option.value} value={option.value}>
                            {option.label}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        className="input"
                        type={field.type === "number" ? "number" : "text"}
                        step={field.step}
                        disabled={!canEdit}
                        value={draft[field.key] ?? ""}
                        onChange={(event) => setDraft({ ...draft, [field.key]: event.target.value })}
                      />
                    )}
                    {field.hint && <div className="plan-hint">{field.hint}</div>}
                    {errors[field.key] && <div className="plan-field-error">{errors[field.key]}</div>}
                    {overridden && (
                      <button
                        className="btn btn-sm"
                        style={{ marginTop: 6 }}
                        disabled={!canEdit || restore.isPending}
                        onClick={() => restore.mutate(field.key)}
                      >
                        恢复继承
                      </button>
                    )}
                  </div>
                );
              })}
            </div>
          );
        })}
      </div>
      <p className="muted" style={{ fontSize: 12, marginBottom: 0 }}>
        说明：安全库存 = 服务水平系数 × √(提前期 × 日需求方差 + 日均需求² × 提前期方差)。V1.5 按预测目标库存/安全库存计算；
        V1.0 仍按“标准库存 − 可用 − 在途”计算。
      </p>
    </Panel>
    </>
  );
}
