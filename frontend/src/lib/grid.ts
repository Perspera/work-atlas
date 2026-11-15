/**
 * 看板网格几何：编辑器（react-grid-layout）与只读渲染共用的唯一事实源。
 *
 * 两边数值必须完全一致，否则会出现「编辑器里排好的位置/尺寸，打开页面又变了」。
 * react-grid-layout 1.5 的取整公式（node_modules/react-grid-layout/build/calculateUtils.js）：
 *   colWidth = (W - gap*(cols-1) - 2*gap) / cols
 *   left     = round((colWidth + gap) * x + gap)
 *   width    = round(colWidth * w + gap * (w - 1))
 *   top      = round((rowHeight + gap) * y + gap)
 *   height   = round(rowHeight * h + gap * (h - 1))
 *   容器高   = rows * rowHeight + (rows - 1) * gap + 2 * gap
 * 其中 containerPadding 默认等于 margin（都是 GRID_GAP）。
 */
import type { CSSProperties } from "react";

export const GRID_COLS = 12;
export const GRID_ROW_HEIGHT = 64;
export const GRID_GAP = 12;
export const GRID_MIN_W = 1;
export const GRID_MIN_H = 2;

export interface GridRect {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** 组件在画布上的像素矩形（只读渲染用 CSS calc，与 RGL 同源）。 */
export function gridItemStyle(
  rect: GridRect,
  rowHeight: number = GRID_ROW_HEIGHT,
  gap: number = GRID_GAP,
): CSSProperties {
  const span = (n: number) => (n / GRID_COLS).toFixed(6);
  const gutter = gap * (GRID_COLS + 1);
  return {
    position: "absolute",
    left: `calc((100% - ${gutter}px) * ${span(rect.x)} + ${gap + rect.x * gap}px)`,
    top: gap + rect.y * (rowHeight + gap),
    width: `calc((100% - ${gutter}px) * ${span(rect.w)} + ${(rect.w - 1) * gap}px)`,
    height: gridRowPx(rect.h, rowHeight, gap),
  };
}

/** 只读画布容器高度（与 RGL 的 autoSize 一致）。 */
export function gridCanvasHeight(
  rows: number,
  rowHeight: number = GRID_ROW_HEIGHT,
  gap: number = GRID_GAP,
): number {
  return rows * (rowHeight + gap) + gap;
}

/** 一个组件占 h 行时的实际像素高度。 */
export function gridRowPx(h: number, rowHeight: number = GRID_ROW_HEIGHT, gap: number = GRID_GAP): number {
  return h * rowHeight + (h - 1) * gap;
}
