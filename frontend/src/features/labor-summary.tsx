import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api, download } from "../lib/api";
import { num } from "../lib/format";
import type { LaborSummaryData } from "../lib/types";
import { Empty, Loading, Seg } from "../components/ui";
import { WidgetGrid, usePageLayout, type Layout, type WidgetContext } from "./dashboard";

const PERIODS = [
  { key: "week" as const, label: "周" },
  { key: "month" as const, label: "月" },
  { key: "quarter" as const, label: "季度" },
];

/** 无金额权限时，汇总布局里纯金额组件隐藏，混合组件移除金额列。 */
function stripAmountWidgets(layout: Layout, withAmount: boolean): Layout {
  if (withAmount) return layout;
  const widgets = (layout.widgets || [])
    .map((widget) => {
      const spec = (widget.spec || {}) as Record<string, unknown>;
      const raw = Array.isArray(spec.metrics) ? (spec.metrics as string[]) : [];
      const metrics = raw.filter(
        (metric) => metric !== "amount" && !metric.endsWith("_amount"),
      );
      if (raw.length > 0 && metrics.length === 0) return null;
      return { ...widget, spec: { ...spec, metrics } };
    })
    .filter((widget): widget is NonNullable<typeof widget> => Boolean(widget));
  return { ...layout, widgets };
}

export function LaborSummaryPanel({ date, onOpenGroups }: { date: string; onOpenGroups: () => void }) {
  const [period, setPeriod] = useState<"week" | "month" | "quarter">("week");
  const [offset, setOffset] = useState(0);

  useEffect(() => {
    setOffset(0);
  }, [date]);

  const { data, isLoading, error } = useQuery({
    queryKey: ["labor-summary", date, period, offset],
    queryFn: () => api<LaborSummaryData>("/api/labor/summary", { query: { date, period, offset } }),
    enabled: Boolean(date),
  });
  const layoutQuery = usePageLayout("labor_summary");
  const context: WidgetContext = { period, offset };

  if (isLoading || layoutQuery.isLoading) return <Loading text="汇总计算中" />;
  if (error) return <div className="widget-error">{(error as Error).message}</div>;
  if (layoutQuery.error) return <div className="widget-error">{(layoutQuery.error as Error).message}</div>;
  if (!data) return null;

  if (!data.configured) {
    return (
      <div className="empty-state">
        <div className="t">人员分组未配置</div>
        <div className="d">
          周/月/季度汇总需要按拣货组 / 复核组 / 收货组 / 机动组拆分。请先在「人员分组」里配置名单（一人只能归一个组），再看汇总。
        </div>
        <button className="btn btn-primary" onClick={onOpenGroups}>去配置人员分组</button>
      </div>
    );
  }

  const layout = layoutQuery.data
    ? stripAmountWidgets(layoutQuery.data.layout, Boolean(data.with_amount))
    : null;

  return (
    <>
      <div className="period-bar">
        <Seg
          items={PERIODS.map((item) => ({ key: item.key, label: item.label }))}
          value={period}
          onChange={(key) => {
            setPeriod(key);
            setOffset(0);
          }}
        />
        <button className="btn btn-sm" onClick={() => setOffset((value) => value - 1)}>◀</button>
        <span className="period-label">{data.range?.label}</span>
        <button className="btn btn-sm" disabled={offset >= 0} onClick={() => setOffset((value) => Math.min(0, value + 1))}>▶</button>
        <span className="period-meta">
          统计 {data.range?.start} ~ {data.range?.clipped_end} · 有作业 {data.coverage?.days ?? 0} 天 · 实时汇总 · 对比 {data.range?.prev_label}
        </span>
        <span style={{ flex: 1 }} />
        <button
          className="btn"
          disabled={!data.configured}
          onClick={() => download("/api/export/labor-summary", { date, period, offset })}
        >
          导出 XLSX
        </button>
      </div>

      {data.ungrouped && (
        data.ungrouped.people > 0 ||
        data.ungrouped.pick_rows > 0 ||
        data.ungrouped.check_rows > 0 ||
        data.ungrouped.receive_rows > 0 ||
        data.ungrouped.putaway_rows > 0
      ) && (
        <div className="banner">
          本期已排除 {data.ungrouped.people} 人（拣货 {num(data.ungrouped.pick_rows)} 行 / 复核 {num(data.ungrouped.check_rows)} 行 / 收货 {num(data.ungrouped.receive_rows)} 行 / 上架 {num(data.ungrouped.putaway_rows)} 行）；
          名单外人员的作业不计入下方汇总。
          <button className="btn btn-sm" onClick={onOpenGroups}>查看名单</button>
        </div>
      )}

      {layout && layout.widgets.length > 0 ? (
        <WidgetGrid layout={layout} date={date} mode="live" context={context} />
      ) : (
        <Empty text="汇总布局还没有组件。请到「看板总台 → 人工作业量 · 汇总」添加或恢复默认。" />
      )}

      <div className="small muted" style={{ lineHeight: 1.9, marginTop: 12 }}>
        口径说明：一人只归一个组，分组完全按名单；同一人做了多种作业时，各作业量分别计入其所属组。
        组级“工作量”= 该组人员的拣货 + 复核 + 收货 + 上架行，因各组互斥，合计 = 四组相加；
        人效 = 行数 ÷ 有效作业工时（相邻间隔累计、扣除休息时段）；上期按“截至同一天数”对齐；
        金额只统计拣货与复核（发运明细），收货/上架的金额字段为「–」；个别人员工时不足 0.1h 时个人人效显示「–」。
        <br />
        说明：复核人员通常覆盖多个订单组，个人复核行可能大于拣货行；收货/上架来自 WMS「收货上架跟踪」报表，行数按报表行计；人员图已按组拆分，本组作业段排在第一段（横向在左 / 纵向在底）。
        汇总页组件统一在「看板总台 → 人工作业量 · 汇总」编辑、发布。
      </div>
    </>
  );
}
