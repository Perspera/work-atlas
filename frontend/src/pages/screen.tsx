import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";

import { api } from "../lib/api";
import { clock } from "../lib/format";
import { useBizDate } from "../lib/hooks";
import { playAlert } from "../lib/screen-audio";
import type { ScreenAudioConfig, ScreenAudioTrigger } from "../lib/types";
import { Empty, Loading } from "../components/ui";
import { WidgetGrid, type LayoutWidget } from "../features/dashboard";

interface ScreenItem {
  id: string;
  title: string;
  dwell: number | null;
  hidden: string[];
  /** 该页统计周期：只对人工作业量汇总页生效。 */
  period: "week" | "month" | "quarter" | null;
  offset: number;
  layout: { widgets: LayoutWidget[] };
}

interface OverdueItem {
  route: string;
  remaining: number;
  deadline: string;
  remaining_minutes?: number;
}

interface ScreenData {
  items: ScreenItem[];
  interval: number;
  refresh_seconds: number;
  show_title: boolean;
  show_clock: boolean;
  show_banner: boolean;
  audio: ScreenAudioConfig;
  date: string;
  state: { overdue: OverdueItem[]; due_soon: OverdueItem[] };
  unread: number;
}

interface Slide {
  key: string;
  title: string;
  widgets: LayoutWidget[];
  dwell: number | null;
  period: "week" | "month" | "quarter" | null;
  offset: number;
}

const SCREEN_ROW = 84;
const SCREEN_GAP = 12;
/** 大屏行高上限：只兜底极端分辨率，正常按可视区铺满，避免下半屏留白。 */
const SCREEN_ROW_MAX = 420;

/** 按行分页：整块组件不切半，所有组件至少出现一次。 */
function paginate(widgets: LayoutWidget[], maxRows: number): LayoutWidget[][] {
  const sorted = [...widgets].sort((a, b) => a.y - b.y || a.x - b.x);
  const pages: LayoutWidget[][] = [];
  let current: LayoutWidget[] = [];
  let start = 0;
  let bottom = 0;

  const flush = () => {
    if (!current.length) return;
    pages.push(current);
    current = [];
  };

  sorted.forEach((widget) => {
    const y = Math.max(0, widget.y || 0);
    const h = Math.max(1, widget.h || 1);
    if (!current.length) {
      start = y;
      bottom = y + h;
    } else if (Math.max(bottom, y + h) - start > maxRows) {
      flush();
      start = y;
      bottom = y + h;
    } else {
      bottom = Math.max(bottom, y + h);
    }
    current.push({ ...widget, y: y - start });
    bottom = Math.max(bottom, y + h);
  });
  flush();
  return pages;
}

function clampDwell(value: number | null | undefined, fallback: number): number {
  const base = Math.max(5, Math.min(600, Number(value) || fallback));
  return base;
}

export default function ScreenPage() {
  const navigate = useNavigate();
  const date = useBizDate();
  const [index, setIndex] = useState(0);
  const [paused, setPaused] = useState(false);
  const [runToken, setRunToken] = useState(0);
  const [soundOn, setSoundOn] = useState(false);
  const [now, setNow] = useState(clock());
  const [maxRows, setMaxRows] = useState(5);
  const [bodyHeight, setBodyHeight] = useState(0);
  const [idle, setIdle] = useState(false);
  const seen = useRef<{ overdue: Set<string>; dueSoon: Set<string>; unread: number }>({
    overdue: new Set(),
    dueSoon: new Set(),
    unread: 0,
  });
  const lastAlertAt = useRef(0);

  const { data, isLoading, error, dataUpdatedAt } = useQuery({
    queryKey: ["screen-data", date],
    queryFn: () => api<ScreenData>("/api/screen/data", { query: { date } }),
    refetchInterval: (query) => Math.max(30, query.state.data?.refresh_seconds || 60) * 1000,
    enabled: Boolean(date),
  });

  useEffect(() => {
    document.body.classList.add("screen-mode");
    return () => document.body.classList.remove("screen-mode");
  }, []);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(clock()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    const compute = () => {
      const body = document.getElementById("sc-body");
      const height = body ? body.clientHeight : window.innerHeight - 56;
      setBodyHeight(height);
      setMaxRows(Math.max(3, Math.floor((height - 24) / (SCREEN_ROW + SCREEN_GAP))));
    };
    compute();
    window.addEventListener("resize", compute);
    return () => window.removeEventListener("resize", compute);
  }, [data]);

  // 大屏无人操作时淡出顶部控制按钮，鼠标/键盘再次活动时恢复。
  useEffect(() => {
    let timer = window.setTimeout(() => setIdle(true), 3000);
    const wake = () => {
      setIdle(false);
      window.clearTimeout(timer);
      timer = window.setTimeout(() => setIdle(true), 3000);
    };
    window.addEventListener("mousemove", wake);
    window.addEventListener("keydown", wake);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("mousemove", wake);
      window.removeEventListener("keydown", wake);
    };
  }, []);

  const slides = useMemo<Slide[]>(() => {
    if (!data) return [];
    return data.items.flatMap((item) =>
      paginate(item.layout.widgets || [], maxRows).map((widgets, pageIndex) => ({
        key: `${item.id}-${pageIndex}`,
        title: item.title,
        widgets,
        dwell: item.dwell,
        period: item.period,
        offset: item.offset,
      })),
    );
  }, [data, maxRows]);

  const current = slides[index];

  // 当前页停留秒数：页面自带 dwell 优先，否则用全局 interval。
  const currentDwell = useMemo(() => {
    if (!data) return 15;
    return clampDwell(current?.dwell, Math.max(5, data.interval || 15));
  }, [current, data]);

  // 按当前页实际行数把行高撑满可视区（上限 420px），分页与组件数量都不变。
  // 网格画布高度 = rows*(rowHeight+gap)+gap（见 lib/grid.ts），据此反推行高，
  // 让内容正好铺满 body 可视区（减去 body 上下内边距 40px），底部不再留白。
  const rowHeight = useMemo(() => {
    if (!current || !bodyHeight) return SCREEN_ROW;
    const used = Math.max(...current.widgets.map((item) => item.y + item.h), 1);
    const fit = Math.floor((bodyHeight - 40 - SCREEN_GAP) / used) - SCREEN_GAP;
    return Math.min(SCREEN_ROW_MAX, Math.max(SCREEN_ROW, fit));
  }, [current, bodyHeight]);

  // 大屏上字号跟着行高放大，避免 4K/缩放屏上图表文字糊成一团
  const chartFontSize = rowHeight >= 140 ? 16 : rowHeight >= 104 ? 14 : 13;

  useEffect(() => {
    setIndex(0);
  }, [slides.length]);

  // 每页独立停留时间：用 setTimeout 而不是固定 setInterval。
  useEffect(() => {
    if (!data || paused || slides.length <= 1) return;
    const timer = window.setTimeout(
      () => setIndex((prev) => (prev + 1) % slides.length),
      currentDwell * 1000,
    );
    return () => window.clearTimeout(timer);
  }, [data, paused, slides.length, index, currentDwell]);

  // 预警声音/语音：按配置的触发条件、最短间隔与持续提醒节奏播报。
  useEffect(() => {
    if (!soundOn || !data) return;
    const audio = data.audio;
    if (!audio || audio.mode === "off") return;
    const overdueIds = new Set(data.state.overdue.map((item) => `${item.route}|${item.deadline}`));
    const dueSoonIds = new Set(data.state.due_soon.map((item) => `${item.route}|${item.deadline}`));
    const freshOverdue = [...overdueIds].some((id) => !seen.current.overdue.has(id));
    const freshDueSoon = [...dueSoonIds].some((id) => !seen.current.dueSoon.has(id));
    const freshUnread = data.unread > seen.current.unread;
    const triggers = new Set<ScreenAudioTrigger>(audio.triggers || []);
    const nowMs = Date.now();
    const sinceLast = (nowMs - lastAlertAt.current) / 1000;
    const dueForRepeat =
      triggers.has("overdue_repeat") &&
      overdueIds.size > 0 &&
      audio.repeat_seconds > 0 &&
      sinceLast >= audio.repeat_seconds;

    const wanted =
      (freshOverdue && triggers.has("overdue_new")) ||
      (freshDueSoon && triggers.has("due_soon_new")) ||
      (freshUnread && triggers.has("unread_new")) ||
      dueForRepeat;

    seen.current = { overdue: overdueIds, dueSoon: dueSoonIds, unread: data.unread };
    if (!wanted) return;
    if (sinceLast < Math.max(0, audio.min_gap_seconds || 0)) return;
    lastAlertAt.current = nowMs;
    playAlert(audio, data.state);
  }, [data, soundOn]);

  // 暂停/继续时重置进度条与停留计时，让两者始终同步。
  const togglePause = () => {
    setPaused((prev) => !prev);
    setRunToken((prev) => prev + 1);
  };

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "ArrowRight") setIndex((prev) => (slides.length ? (prev + 1) % slides.length : 0));
      else if (event.key === "ArrowLeft") setIndex((prev) => (slides.length ? (prev - 1 + slides.length) % slides.length : 0));
      else if (event.key === " ") togglePause();
      else if (event.key === "Escape") {
        if (document.fullscreenElement) void document.exitFullscreen();
        else navigate("/overview");
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [slides.length, navigate]);

  if (isLoading) return <Loading />;
  if (error && !data) return <Empty text={(error as Error).message} />;
  if (!data) return <Empty text="大屏暂无数据" />;

  const overdue = data.state.overdue;
  const banner = overdue.length
    ? `超时未复核：${overdue.map((item) => `${item.route}（剩余 ${item.remaining} 行，截止 ${item.deadline}）`).join("　")}`
    : data.state.due_soon.length
      ? `临近截止：${data.state.due_soon.map((item) => `${item.route}（截止 ${item.deadline}）`).join("　")}`
      : "当前无超时预警";
  const updatedLabel = dataUpdatedAt
    ? new Date(dataUpdatedAt).toLocaleTimeString("zh-CN", { hour12: false })
    : "";
  const soundLabel = data.audio?.mode === "speak" || data.audio?.mode === "both" ? "声音与播报" : "声音";
  const toggleFullscreen = () => {
    if (document.fullscreenElement) void document.exitFullscreen();
    else void document.documentElement.requestFullscreen?.();
  };

  return (
    <>
      <div className={`screen-head${idle ? " idle" : ""}`}>
        {data.show_title && (
          <>
            <div className="screen-title">单量与作业进度看板</div>
            {current && (
              <div className="screen-slide">
                {current.title} · {index + 1}/{slides.length}
              </div>
            )}
          </>
        )}
        {data.show_banner && (
          <div className={`screen-banner${overdue.length ? " danger" : data.state.due_soon.length ? " warn" : ""}`}>
            <div className="marquee">
              <span>{banner}</span>
            </div>
          </div>
        )}
        <div className="screen-right">
          <span className="screen-meta">{data.date}</span>
          {data.show_clock && <span className="screen-meta">{now}</span>}
          {data.show_clock && updatedLabel && <span className="screen-meta">更新于 {updatedLabel}</span>}
          {error && <span className="screen-alert">刷新失败</span>}
          <button className="btn btn-sm" onClick={() => setSoundOn((prev) => !prev)}>
            {soundOn ? `关闭${soundLabel}` : `启用${soundLabel}`}
          </button>
          <button className="btn btn-sm" onClick={togglePause}>
            {paused ? "继续" : "暂停"}
          </button>
          <button className="btn btn-sm" onClick={toggleFullscreen}>全屏</button>
          <button className="btn btn-sm" onClick={() => navigate("/overview")}>退出</button>
        </div>
      </div>

      <div className="screen-body" id="sc-body">
        {slides.length === 0 && <Empty text="大屏还没有配置看板（在「看板总台 → 大屏设置」里加入）" />}
        {current && (
          <div className="screen-page-host">
            <WidgetGrid
              layout={{ widgets: current.widgets }}
              date={data.date}
              rowHeight={rowHeight}
              fontSize={chartFontSize}
              context={
                current.period
                  ? { period: current.period, offset: current.offset || 0 }
                  : undefined
              }
            />
          </div>
        )}
      </div>

      {slides.length > 1 && (
        <div className="screen-progress">
          <span
            key={`${index}-${runToken}`}
            className="screen-progress-bar"
            style={{
              animationDuration: `${currentDwell}s`,
              animationPlayState: paused ? "paused" : "running",
            }}
          />
        </div>
      )}

      <div className="screen-dots">
        {slides.map((slide, slideIndex) => (
          <span
            key={slide.key}
            className={`sc-dot${slideIndex === index ? " active" : ""}`}
            onClick={() => setIndex(slideIndex)}
            title={slide.title}
          />
        ))}
      </div>
    </>
  );
}
