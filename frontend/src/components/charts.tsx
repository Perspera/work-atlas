import ReactEChartsCore from "echarts-for-react/lib/core";
import * as echarts from "echarts/core";
import { BarChart as EBar, FunnelChart as EFunnel, LineChart as ELine, PieChart as EPie } from "echarts/charts";
import { GridComponent, LegendComponent, TooltipComponent } from "echarts/components";
import { LabelLayout } from "echarts/features";
import { CanvasRenderer } from "echarts/renderers";
import type { ReactNode } from "react";

import { num, pct } from "../lib/format";
import type { Series } from "../lib/types";

// 只注册用到的图表与组件，避免整包 echarts 进首屏。
// LabelLayout 必须注册，否则 labelLayout（错开重叠数值）不生效，标签会叠在一起。
echarts.use([
  EBar,
  ELine,
  EPie,
  EFunnel,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  CanvasRenderer,
  LabelLayout,
]);

const PALETTE = ["#1d5fbf", "#0f766e", "#b45309", "#7c3aed", "#be123c", "#0e7490"];

function baseOption(
  categories: string[],
  series: Series[],
  horizontal?: boolean,
  palette?: string[],
  showValues?: boolean,
  fontSize = 12,
  labelColor?: string,
  stacked?: boolean,
) {
  const labelInk = labelColor || "#5b6472";
  const multiSeries = series.length > 1;
  // 窄卡里的多序列横向柱：图例放到底部，避免和标题/刻度挤在顶部
  const legendAtBottom = Boolean(horizontal) && multiSeries;
  // 横向多序列且要显示数值时，每个类目被拆成多条窄柱，标签需缩小并把右侧留白加宽
  const denseLabels = Boolean(horizontal) && multiSeries && Boolean(showValues);
  return {
    color: palette?.length ? palette : PALETTE,
    tooltip: { trigger: "axis", axisPointer: { type: "shadow" }, textStyle: { color: labelInk } },
    legend: {
      ...(legendAtBottom ? { left: 0, right: 0, bottom: 0 } : { right: 8, top: 0 }),
      type: "scroll",
      textStyle: { color: labelInk, fontSize },
    },
    grid: {
      left: 12,
      right: denseLabels ? 58 : 46,
      top: 34,
      bottom: legendAtBottom ? 26 : 8,
      containLabel: true,
    },
    xAxis: horizontal
      ? { type: "value", axisLabel: { color: labelInk, fontSize } }
      : {
          type: "category",
          data: categories,
          axisLabel: { color: labelInk, interval: 0, fontSize, rotate: categories.length > 10 ? 30 : 0 },
          axisTick: { show: false },
        },
    yAxis: horizontal
      ? {
          type: "category",
          data: categories,
          // ECharts 的类目轴默认把第一项画在最下方；旧版 web/charts.js drawBarH 把第一项画在最上方。
          inverse: true,
          axisLabel: { color: labelInk, fontSize },
          axisTick: { show: false },
        }
      : { type: "value", axisLabel: { color: labelInk, fontSize }, splitLine: { lineStyle: { color: "#eef1f6" } } },
    series: series.map((item, index) => ({
      name: item.name,
      type: horizontal ? "bar" : "bar",
      data: item.values,
      stack: stacked ? "total" : undefined,
      barMaxWidth: multiSeries ? 16 : 26,
      emphasis: { focus: "series" },
      label: {
        show: Boolean(showValues),
        position: horizontal
          ? (stacked ? (index === 0 ? "insideLeft" : "right") : "right")
          : "top",
        color: horizontal && stacked && index === 0 ? "#ffffff" : labelInk,
        fontSize: denseLabels ? Math.max(9, fontSize - 2) : fontSize,
        // 堆叠段为 0 时不画标签，避免和相邻段的值叠在一起
        formatter: (params: { value?: number | string }) => {
          const value = Number(params.value);
          return value ? String(params.value) : "";
        },
      },
      // 数值全部保留，重叠时沿垂直方向错开，避免多个数挤成一串
      labelLayout: { moveOverlap: "shiftY" },
    })),
  };
}

export function BarChart({
  categories,
  series,
  height = 240,
  horizontal,
  stacked,
  palette,
  showValues,
  fontSize,
  labelColor,
}: {
  categories: string[];
  series: Series[];
  height?: number | string;
  horizontal?: boolean;
  stacked?: boolean;
  palette?: string[];
  showValues?: boolean;
  fontSize?: number;
  labelColor?: string;
}) {
  if (!categories.length) return <div className="empty">暂无数据</div>;
  return (
    <ReactEChartsCore
      echarts={echarts}
      notMerge
      style={{ height }}
      option={baseOption(categories, series, horizontal, palette, showValues, fontSize, labelColor, stacked)}
    />
  );
}

export function LineChart({
  categories,
  series,
  height = 240,
  palette,
  showValues,
  fontSize,
  labelColor,
}: {
  categories: string[];
  series: Series[];
  height?: number | string;
  palette?: string[];
  showValues?: boolean;
  fontSize?: number;
  labelColor?: string;
}) {
  if (!categories.length) return <div className="empty">暂无数据</div>;
  const option = baseOption(categories, series, false, palette, showValues, fontSize, labelColor);
  const colors = palette?.length ? palette : PALETTE;
  // 同一名称拆成多段（如实线的历史预测 + 虚线的未来预测）时，图例只保留一项
  const names = series.map((item) => item.name);
  const uniqueNames = Array.from(new Set(names));
  const lineOption = {
    ...option,
    ...(uniqueNames.length < names.length
      ? { legend: { ...option.legend, data: uniqueNames } }
      : {}),
    series: series.map((item, index) => {
      const ink = item.color || colors[index % colors.length];
      return {
        name: item.name,
        type: "line",
        data: item.values,
        smooth: true,
        symbol: item.dashed ? "emptyCircle" : "circle",
        symbolSize: 6,
        itemStyle: { color: ink },
        lineStyle: {
          color: ink,
          width: item.dashed ? 2 : 2.5,
          type: item.dashed ? "dashed" : "solid",
        },
        areaStyle: item.dashed ? undefined : { opacity: 0.08, color: ink },
        label: {
          show: Boolean(showValues) && item.labels !== false,
          position: "top",
          color: labelColor || "#5b6472",
          fontSize,
          // 0 与缺月不标数值，避免 12 个「0」把线压住
          formatter: (params: { value?: number | string | null }) => {
            if (params.value === null || params.value === undefined) return "";
            const value = Number(params.value);
            if (!value) return "";
            return Number.isInteger(value) ? String(value) : value.toFixed(1);
          },
        },
        // 同一时刻多条线的数值按大小排序上下错开：值越高越靠上，相邻至少 22px
        labelLayout: (params: { dataIndex: number }) => {
          const at = params.dataIndex;
          const mine = Number(item.values[at] ?? 0);
          let rank = 0;
          series.forEach((other, otherIndex) => {
            if (otherIndex === index) return;
            const value = Number(other.values[at] ?? 0);
            if (value > mine || (value === mine && otherIndex < index)) rank += 1;
          });
          return { dy: (rank - (series.length - 1) / 2) * 22 };
        },
      };
    }),
  };
  return <ReactEChartsCore echarts={echarts} notMerge style={{ height }} option={lineOption} />;
}

export function DonutChart({
  rows,
  height = 240,
  palette,
  showValues,
  fontSize,
  labelColor,
}: {
  rows: { label: string; value: number }[];
  height?: number | string;
  palette?: string[];
  showValues?: boolean;
  fontSize?: number;
  labelColor?: string;
}) {
  if (!rows.length) return <div className="empty">暂无数据</div>;
  const labelInk = labelColor || "#5b6472";
  return (
    <ReactEChartsCore
      echarts={echarts}
      notMerge
      style={{ height }}
      option={{
        color: palette?.length ? palette : PALETTE,
        tooltip: { trigger: "item", formatter: "{b}: {c}（{d}%）", textStyle: { color: labelInk } },
        legend: { orient: "vertical", right: 6, top: "middle", type: "scroll", textStyle: { color: labelInk, fontSize } },
        series: [
          {
            type: "pie",
            radius: ["46%", "70%"],
            center: ["38%", "52%"],
            avoidLabelOverlap: true,
            label: {
              show: Boolean(showValues),
              position: "outside",
              formatter: "{b} {c}",
              color: labelInk,
              fontSize,
            },
            labelLine: { show: Boolean(showValues), length: 10, length2: 8 },
            // 饼图扇区多时把重叠的数值标签上下错开，而不是隐藏
            labelLayout: { moveOverlap: "shiftY" },
            data: rows.map((row) => ({ name: row.label, value: row.value })),
          },
        ],
      }}
    />
  );
}

export function FunnelChart({
  rows,
  height = 260,
  palette,
  fontSize,
  labelColor,
}: {
  rows: { label: string; value: number }[];
  height?: number | string;
  palette?: string[];
  fontSize?: number;
  labelColor?: string;
}) {
  if (!rows.length) return <div className="empty">暂无数据</div>;
  return (
    <ReactEChartsCore
      echarts={echarts}
      notMerge
      style={{ height }}
      option={{
        color: palette?.length ? palette : PALETTE,
        tooltip: { trigger: "item", formatter: "{b}: {c}", textStyle: { color: labelColor || "#5b6472" } },
        series: [
          {
            type: "funnel",
            left: "8%",
            right: "8%",
            top: 12,
            bottom: 12,
            minSize: "26%",
            label: {
              show: true,
              position: "inside",
              formatter: "{b} {c}",
              fontSize,
              color: labelColor || "#fff",
            },
            data: rows.map((row) => ({ name: row.label, value: row.value })),
          },
        ],
      }}
    />
  );
}

export function KpiCard({
  label,
  value,
  unit,
  sub,
  tone,
  children,
}: {
  label: string;
  value: ReactNode;
  unit?: string;
  sub?: ReactNode;
  tone?: "up" | "down";
  children?: ReactNode;
}) {
  return (
    <div className="kpi-card">
      <div className="kpi-label">{label}</div>
      <div className="kpi-value">
        {value}
        {unit && <span className="kpi-unit">{unit}</span>}
      </div>
      {sub !== undefined && (
        <div className={`kpi-sub${tone ? ` kpi-${tone}` : ""}`}>{sub}</div>
      )}
      {children}
    </div>
  );
}

/** KPI 环比：正增长在单量场景用暖色，回落用绿色。 */
export function deltaText(current: number | undefined, prev: number | undefined) {
  if (current === undefined || prev === undefined || !prev) return "-";
  const diff = current - prev;
  return `${diff >= 0 ? "+" : ""}${num(diff)}（${diff >= 0 ? "+" : ""}${pct(diff / prev)}）`;
}
