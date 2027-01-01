/**
 * 组件外观（字号 / 颜色 / 卡片样式）：存在 layout_json 的 widget.appearance 里。
 *
 * 只做「展示层」配置，不进 spec（spec 会被后端 normalize_spec 过滤）；
 * 前后端各做一次白名单校验：布局会渲染给所有有权限的人，颜色是内联样式，
 * 不能让任意字符串进 CSS。
 */
import { GRID_ROW_HEIGHT, gridRowPx } from "./grid";

export type WidgetVariant = "card" | "plain" | "accent" | "soft" | "stripe" | "tint";
export type WidgetAlign = "center" | "left";

export interface WidgetAppearance {
  /** 卡片样式：描边（默认）/ 无边框白底 / 顶部强调条 / 淡底 / 左侧色标 / 轻色底 */
  variant?: WidgetVariant;
  /** 内容对齐（KPI 与文本）：居中（默认）/ 靠左 */
  align?: WidgetAlign;
  /** 正文、图表坐标轴、表格字号（px） */
  baseSize?: number;
  /** 标题字号（px） */
  titleSize?: number;
  /** KPI 数字字号（px）；留空 = 随卡片高度自动 */
  valueSize?: number;
  /** KPI「较上日比较」那一行的字号（px） */
  subSize?: number;
  /** KPI「预计完成时间」那一行的字号（px） */
  etaSize?: number;
  titleColor?: string;
  textColor?: string;
  valueColor?: string;
  /** KPI「较上日比较」文字颜色 */
  subColor?: string;
  /** KPI「预计完成时间」文字颜色 */
  etaColor?: string;
  background?: string;
  accent?: string;
  /** 隐藏标题栏（图表占满卡片） */
  hideHead?: boolean;
}

export const WIDGET_VARIANTS: { key: WidgetVariant; label: string }[] = [
  { key: "card", label: "描边（默认）" },
  { key: "plain", label: "无边框白底" },
  { key: "accent", label: "顶部强调条" },
  { key: "stripe", label: "左侧色标" },
  { key: "tint", label: "轻色底" },
  { key: "soft", label: "淡底（旧）" },
];

export const WIDGET_ALIGNS: { key: WidgetAlign; label: string }[] = [
  { key: "center", label: "居中（默认）" },
  { key: "left", label: "靠左" },
];

const HEX = /^#[0-9a-fA-F]{6}$/;

const COLOR_KEYS = [
  "titleColor",
  "textColor",
  "valueColor",
  "subColor",
  "etaColor",
  "background",
  "accent",
] as const;
const SIZE_RANGES: Record<string, [number, number]> = {
  baseSize: [9, 24],
  titleSize: [10, 28],
  valueSize: [16, 72],
  subSize: [8, 24],
  etaSize: [8, 24],
};

export function isHexColor(value: unknown): value is string {
  return typeof value === "string" && HEX.test(value.trim());
}

export function clampSize(key: string, value: unknown): number | undefined {
  const range = SIZE_RANGES[key];
  if (!range) return undefined;
  const num = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(num)) return undefined;
  return Math.max(range[0], Math.min(Math.round(num), range[1]));
}

/** 后端 / 表单 / 渲染共用的白名单清洗：非法值静默丢弃，不整单报错。 */
export function sanitizeAppearance(raw: unknown): WidgetAppearance | undefined {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
  const source = raw as Record<string, unknown>;
  const clean: WidgetAppearance = {};

  const variant = source.variant;
  for (const allowed of WIDGET_VARIANTS) {
    if (variant === allowed.key) clean.variant = allowed.key;
  }
  const align = source.align;
  if (align === "center" || align === "left") clean.align = align;
  for (const key of Object.keys(SIZE_RANGES) as (keyof typeof SIZE_RANGES)[]) {
    const value = clampSize(key, source[key]);
    if (value !== undefined) (clean as unknown as Record<string, number>)[key] = value;
  }
  for (const key of COLOR_KEYS) {
    const value = source[key];
    if (isHexColor(value)) clean[key] = value.trim().toLowerCase();
  }
  if (source.hideHead === true) clean.hideHead = true;

  return Object.keys(clean).length ? clean : undefined;
}

/** 卡片样式变体类名：`.wv-card` / `.wv-stripe` / `.wv-tint` … */
export function appearanceClassName(app?: WidgetAppearance): string {
  const align = app?.align === "left" ? " al-left" : "";
  return `wv-${app?.variant || "card"}${align}`;
}

/** 外观 → CSS 变量；未配置的项不输出，交给 CSS 默认值。 */
export function appearanceVars(app?: WidgetAppearance): Record<string, string> {
  const vars: Record<string, string> = {};
  if (!app) return vars;
  if (app.baseSize) vars["--w-base-size"] = `${app.baseSize}px`;
  if (app.titleSize) vars["--w-title-size"] = `${app.titleSize}px`;
  if (app.subSize) vars["--w-sub-size"] = `${app.subSize}px`;
  if (app.etaSize) vars["--w-eta-size"] = `${app.etaSize}px`;
  if (app.titleColor) vars["--w-title-color"] = app.titleColor;
  if (app.textColor) vars["--w-text-color"] = app.textColor;
  if (app.valueColor) vars["--w-value-color"] = app.valueColor;
  if (app.subColor) vars["--w-sub-color"] = app.subColor;
  if (app.etaColor) vars["--w-eta-color"] = app.etaColor;
  if (app.background) vars["--w-bg"] = app.background;
  if (app.accent) {
    vars["--w-accent"] = app.accent;
    vars["--w-accent-display"] = "block";
  }
  if (app.hideHead) vars["--w-head-display"] = "none";
  return vars;
}

/**
 * KPI 数字字号：没配置时按卡片高度自适应，避免 216px 高的卡只写 26px 的字。
 * 结果与网格几何同源，编辑器与页面一致。
 */
export function resolveKpiValueSize(
  app: WidgetAppearance | undefined,
  h: number,
  rowHeight: number = GRID_ROW_HEIGHT,
): number {
  if (app?.valueSize) return app.valueSize;
  const cardHeight = gridRowPx(Math.max(1, h || 2), rowHeight);
  return Math.max(22, Math.min(48, Math.round(cardHeight * 0.22)));
}

/** 图表文字字号：组件外观 > 页面/大屏的自适应默认。 */
export function resolveChartFontSize(app: WidgetAppearance | undefined, fallback?: number): number {
  return app?.baseSize || fallback || 12;
}

/**
 * KPI 数字颜色：外观里单独设的「数字颜色」优先，其次才用「配色」选中的颜色。
 * 之前只把配色传给图表，KPI 完全没消费 palette，所以设置配色看起来没效果。
 */
export function resolveKpiColor(
  app: WidgetAppearance | undefined,
  palette?: string[] | null,
): string | undefined {
  if (app?.valueColor) return app.valueColor;
  if (palette && palette.length) return palette[0];
  return undefined;
}

/** 组件级配色：默认单色，马卡龙/多巴胺为可选色系（与旧版 COLOR_SCHEMES 一致）。 */
const COLOR_SCHEMES: Record<string, string[]> = {
  "": ["#1d5fbf"],
  macaron: ["#b25c7a", "#4a7ba7", "#4f8f6a", "#b3832e", "#7c67a8", "#3f8e93"],
  dopamine: ["#ff5d8f", "#ff9f1c", "#e0b100", "#2ec4b6", "#3a86ff", "#8e44ad"],
};

export function paletteFor(spec?: Record<string, unknown>): string[] | null {
  if (!spec) return null;
  const scheme = spec.color_scheme as string | undefined;
  const single = spec.color as string | undefined;
  if (!scheme && !single) return null;
  const colors = COLOR_SCHEMES[scheme || ""] || null;
  if (single) {
    return colors ? [single, ...colors.filter((c) => c !== single)] : [single];
  }
  return colors;
}
