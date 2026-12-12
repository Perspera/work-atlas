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

/** 轴上限取整到 1/2/5 × 10^n，避免出现 454、882 这类刻度。 */
function niceCeil(value: number): number {
  if (!Number.isFinite(value) || value <= 0) return 1;
  const pow = Math.pow(10, Math.floor(Math.log10(value)));
  const mantissa = value / pow;
  const step = mantissa <= 1 ? 1 : mantissa <= 2 ? 2 : mantissa <= 5 ? 5 : 10;
  return step * pow;
}

function baseOption(
  categories: string[],
  series: Series[],
  horizontal?: boolean,
  palette?: string[],
  showValues?: boolean,
  fontSize = 12,
  labelColor?: string,
  stacked?: boolean,
  labelSuffix?: string,
) {
  const labelInk = labelColor || "#5b6472";
  const multiSeries = series.length > 1;
  // 窄卡里的多序列横向柱：图例放到底部，避免和标题/刻度挤在顶部
  const legendAtBottom = Boolean(horizontal) && multiSeries;
  // 横向多序列且要显示数值时，每个类目被拆成多条窄柱，标签需缩小并把右侧留白加宽
  const denseLabels = Boolean(horizontal) && multiSeries && Boolean(showValues);
  return {
    color: palette?.length ? palette : PALETTE,
    animation: false,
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
      ? {
          type: "value",
          axisLabel: { color: labelInk, fontSize },
          // 柱端右侧要放数值，轴上限留 16% 余量并取整到好看的刻度
          max: (value: { max: number }) => niceCeil(value.max > 0 ? value.max * 1.16 : 1),
        }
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
          axisLabel: { color: labelInk, fontSize, width: 240, overflow: "truncate" },
          axisTick: { show: false },
        }
      : { type: "value", axisLabel: { color: labelInk, fontSize }, splitLine: { lineStyle: { color: "#eef1f6" } } },
    ...(() => {
      const placedBoxes: { x1: number; y1: number; x2: number; y2: number }[] = [];
      return {
        series: series.map((item, index) => ({
      name: item.name,
      type: horizontal ? "bar" : "bar",
      data: item.values,
      stack: stacked ? "total" : undefined,
      barMaxWidth: multiSeries ? 16 : 26,
      emphasis: { focus: "series" },
      label: {
        // 堆叠柱只由最后一段统一画一个「值列表」，避免同一根柱子里多个数值互相重叠
        show: Boolean(showValues) && (!horizontal || !stacked || index === series.length - 1),
        position: horizontal ? "right" : "top",
        distance: 8,
        color: labelInk,
        fontSize: denseLabels ? Math.max(9, fontSize - 2) : fontSize,
        ...(horizontal && stacked
          ? {
              rich: Object.fromEntries(
                series.map((_, i) => [
                  `v${i}`,
                  {
                    color: ((palette && palette.length ? palette : PALETTE)[i % (palette && palette.length ? palette.length : PALETTE.length)]) || labelInk,
                    fontSize: denseLabels ? Math.max(9, fontSize - 2) : fontSize,
                  },
                ]),
              ),
            }
          : {}),
        formatter: (params: { value?: number | string; dataIndex?: number }) => {
          if (horizontal && stacked) {
            const idx = params.dataIndex ?? 0;
            const text = series
              .map((item, i) => {
                const v = Number(item.values[idx]);
                return v ? `{v${i}|${v}}` : "";
              })
              .filter(Boolean)
              .join("  ");
            return text;
          }
          const value = Number(params.value);
          return value ? `${String(params.value)}${labelSuffix || ""}` : "";
        },
      },
    })),
        // 数值统一由这里排版：重叠时横向向右让（柱状）或向上让（分组/折线），让不开才隐藏
        labelLayout: (params: { labelRect: { x: number; y: number; width: number; height: number } }) => {
          // 水平堆叠柱每行只有一个「值列表」标签，不再参与碰撞排版
          if (!showValues || (horizontal && stacked)) return;
          const { x, y, width, height } = params.labelRect;
          if (!width || !height) return;
          // 横向留 5px 间隙、纵向只留 2px：分组柱相邻两根只差十几像素，纵向放太宽会误判为重叠
          const gx = 5;
          const gy = 2;
          const free = (bx: number, by: number) => {
            const box = { x1: bx - gx, y1: by - gy, x2: bx + width + gx, y2: by + height + gy };
            return !placedBoxes.some(
              (p) => !(box.x2 < p.x1 || box.x1 > p.x2 || box.y2 < p.y1 || box.y1 > p.y2),
            );
          };
          const put = (bx: number, by: number) => {
            placedBoxes.push({ x1: bx - gx, y1: by - gy, x2: bx + width + gx, y2: by + height + gy });
            return { x: bx, y: by };
          };
          // 优先原位；被占用时在同一根柱子的方向上错开，最多 3 次（≤30px）
          for (let step = 0; step <= 3; step += 1) {
            const bx = horizontal ? x + step * 10 : x;
            const by = horizontal ? y : y - step * 10;
            if (free(bx, by)) return put(bx, by);
          }
          // 仅堆叠柱（一根柱子含多段）允许在柱内上下错开；分组柱上下会落到别的柱子上，改为隐藏
          if (horizontal && stacked) {
            for (const shift of [-height - 4, height + 4]) {
              if (free(x, y + shift)) return put(x, y + shift);
            }
          }
          return { hide: true };
        },
      };
    })(),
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
  labelSuffix,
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
  labelSuffix?: string;
}) {
  if (!categories.length) return <div className="empty">暂无数据</div>;
  return (
    <ReactEChartsCore
      echarts={echarts}
      notMerge
      style={{ height }}
      option={baseOption(
        categories,
        series,
        horizontal,
        palette,
        showValues,
        fontSize,
        labelColor,
        stacked,
        labelSuffix
      )}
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
  labelSuffix,
  markLines,
  yMin,
  yMax,
}: {
  categories: string[];
  series: Series[];
  height?: number | string;
  palette?: string[];
  showValues?: boolean;
  fontSize?: number;
  labelColor?: string;
  /** 数值标签后缀，如 "%"（百分比图避免标签只剩数字看不出单位） */
  labelSuffix?: string;
  /** 参考线（如目标值），只画在第一条线上 */
  markLines?: { value: number; label?: string }[];
  /** 纵轴范围：拦截率这类高位窄幅数据必须收窄，否则线全挤在顶部 */
  yMin?: number;
  yMax?: number;
}) {
  if (!categories.length) return <div className="empty">暂无数据</div>;
  const option = baseOption(categories, series, false, palette, showValues, fontSize, labelColor);
  const colors = palette?.length ? palette : PALETTE;
  // 同一名称拆成多段（如实线的历史预测 + 虚线的未来预测）时，图例只保留一项
  const names = series.map((item) => item.name);
  const uniqueNames = Array.from(new Set(names));
  const lineOption = {
    ...option,
    ...(yMin !== undefined || yMax !== undefined
      ? {
          yAxis: {
            ...option.yAxis,
            ...(yMin !== undefined ? { min: yMin } : {}),
            ...(yMax !== undefined ? { max: yMax } : {}),
          },
        }
      : {
          // 自动纵轴留一点顶部空间，否则最高点的数值标签会贴边/压线
          yAxis: {
            ...option.yAxis,
            max: (v: { max: number; min: number }) =>
              v.max === v.min ? v.max + 1 : v.max + (v.max - v.min) * 0.12 + 0.5,
          },
        }),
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
          distance: 8,
          color: labelColor || "#5b6472",
          fontSize,
          // 0 与缺月不标数值，避免 12 个「0」把线压住
          formatter: (params: { value?: number | string | null }) => {
            if (params.value === null || params.value === undefined) return "";
            const value = Number(params.value);
            if (!value) return "";
            return `${Number.isInteger(value) ? String(value) : value.toFixed(1)}${labelSuffix || ""}`;
          },
        },
        // 同一时刻多条线的数值只向上错开（向下会压到线上）：值越高越靠上
        labelLayout: (params: { dataIndex: number }) => {
          const at = params.dataIndex;
          const mine = Number(item.values[at] ?? 0);
          let rank = 0;
          series.forEach((other, otherIndex) => {
            if (otherIndex === index) return;
            const value = Number(other.values[at] ?? 0);
            if (value > mine || (value === mine && otherIndex < index)) rank += 1;
          });
          return { dy: -(Math.min(rank, 3) * 16 + 4) };
        },
        ...(index === 0 && markLines && markLines.length
          ? {
              markLine: {
                silent: true,
                symbol: "none",
                lineStyle: { color: "#be123c", type: "dashed", width: 1 },
                label: { show: true, color: "#be123c", position: "insideEndTop" },
                data: markLines.map((line) => ({
                  yAxis: line.value,
                  label: { formatter: line.label || String(line.value) },
                })),
              },
            }
          : {}),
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
