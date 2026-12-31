import { useCallback, useEffect, useRef, useState } from "react";

/**
 * 轻量表格行虚拟滚动：只渲染滚动容器视口内的行，用上下占位行撑起总高度。
 * 依赖 `.tbl td` 的固定行高（--row-h 40px），适合长列表表格（经销商映射、波次等）。
 */
export function useVirtualRows(count: number, rowHeight = 40, overscan = 8) {
  const ref = useRef<HTMLDivElement | null>(null);
  const [range, setRange] = useState({ start: 0, end: Math.min(count, 40) });

  const update = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    const viewport = el.clientHeight || 600;
    const start = Math.max(0, Math.floor(el.scrollTop / rowHeight) - overscan);
    const visible = Math.ceil(viewport / rowHeight) + overscan * 2;
    const end = Math.min(count, start + visible);
    setRange((prev) => (prev.start === start && prev.end === end ? prev : { start, end }));
  }, [count, rowHeight, overscan]);

  useEffect(() => {
    update();
    const el = ref.current;
    if (!el) return;
    el.addEventListener("scroll", update, { passive: true });
    window.addEventListener("resize", update);
    return () => {
      el.removeEventListener("scroll", update);
      window.removeEventListener("resize", update);
    };
  }, [update]);

  // 数据量变化（如筛选）后把滚动位置拉回顶部，避免停留在空白区域
  useEffect(() => {
    const el = ref.current;
    if (el && el.scrollTop > count * rowHeight) el.scrollTop = 0;
    update();
  }, [count, rowHeight, update]);

  const start = Math.min(range.start, Math.max(0, count));
  const end = Math.min(range.end, count);
  return {
    ref,
    start,
    end,
    topPad: start * rowHeight,
    bottomPad: Math.max(0, (count - end) * rowHeight),
    rowHeight,
  };
}
