export interface WmsSchedule {
  mode?: string;
  intervalMinutes?: number;
  startTime?: string;
  endTime?: string;
  times?: string[];
}

export interface WmsPageConfig {
  menuItemText?: string;
  queryUrl?: string;
  query?: Record<string, unknown>;
  validation?: Record<string, unknown>;
  preSteps?: unknown[];
}

export interface WmsTaskConfig {
  id: string;
  name: string;
  enabled: boolean;
  namePrefix?: string;
  page?: WmsPageConfig;
  dateMode: string;
  fixedDate?: string;
  relativeDays?: number;
  /** 区间模式：开始/结束相对今天的天数（-3 / 1）。 */
  rangeStartDays?: number | null;
  rangeEndDays?: number | null;
  schedule: WmsSchedule;
}

export interface WmsTaskState {
  id: string;
  name: string;
  taskName?: string;
  installed?: boolean;
  enabled?: boolean;
  nextRun?: string | null;
  needs_reinstall?: boolean;
  lastRun?: string | null;
  lastResult?: string | number | null;
}

export interface WmsServerSync {
  enabled?: boolean;
  transport?: string;
  url?: string;
  target?: string;
  remoteDir?: string;
  required?: boolean;
}

export interface WmsIngest {
  configured?: boolean;
  created_at?: string;
  last_upload_at?: string;
  last_upload_name?: string;
}

export interface WmsConfig {
  schema?: number;
  url?: string;
  dateMode?: string;
  fixedDate?: string;
  relativeDays?: number;
  rangeStartDays?: number | null;
  rangeEndDays?: number | null;
  deliverDir?: string;
  headless?: boolean;
  loginMode?: string;
  schedule?: WmsSchedule;
  tasks?: WmsTaskConfig[];
  serverSync?: WmsServerSync;
}

export interface WmsTaskStatus {
  installed?: boolean;
  enabled?: boolean;
  nextRun?: string | null;
  needs_reinstall?: boolean;
  lastResult?: string | number | null;
  legacy?: boolean;
  tasks?: WmsTaskState[];
}

export interface WmsLastRun {
  running?: boolean;
  exitCode?: number | null;
  startedAt?: string;
  taskId?: string;
  taskName?: string;
}

export interface WmsState {
  config: WmsConfig;
  task: WmsTaskStatus;
  host?: { windows?: boolean };
  ingest?: WmsIngest;
  lastRun: WmsLastRun;
  lastSummary?: string | null;
  latest?: { file?: { name?: string; rows?: number; imported_at?: string } } | null;
  logs?: { run?: string } | null;
  legacyBlocked?: boolean;
}

export const DATE_MODES: [string, string][] = [
  ["today", "今天"],
  ["yesterday", "昨天"],
  ["fixed", "固定日期"],
  ["relative", "相对今天"],
  ["range", "按区间"],
];

export function toTaskConfig(raw: WmsTaskConfig | undefined, index: number, fallbackMenu: string): WmsTaskConfig {
  const schedule = raw?.schedule || {};
  return {
    id: raw?.id || `task-${index + 1}`,
    name: raw?.name || `任务 ${index + 1}`,
    enabled: raw?.enabled !== false,
    namePrefix: raw?.namePrefix || "",
    page: {
      ...(raw?.page || {}),
      menuItemText: raw?.page?.menuItemText || fallbackMenu || "",
    },
    dateMode: raw?.dateMode || "today",
    fixedDate: raw?.fixedDate || "",
    relativeDays: raw?.relativeDays ?? 0,
    rangeStartDays: raw?.rangeStartDays ?? -3,
    rangeEndDays: raw?.rangeEndDays ?? 1,
    schedule: {
      mode: schedule.mode === "daily" ? "daily" : "interval",
      intervalMinutes: schedule.intervalMinutes ?? 10,
      startTime: schedule.startTime || "08:00",
      endTime: schedule.endTime || "21:00",
      times: schedule.times && schedule.times.length ? schedule.times : ["08:30"],
    },
  };
}
