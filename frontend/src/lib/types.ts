/** 接口返回结构：与后端 api/core_mixin.py 的字段保持一致。 */

export interface Me {
  setup: boolean;
  authenticated: boolean;
  site_title?: string;
  user?: {
    id: number;
    username: string;
    display_name: string;
    must_change_pwd: boolean;
  };
  permissions?: string[];
  is_admin?: boolean;
  unread_alerts?: number;
  warehouse_scope?: {
    is_hq?: boolean;
    branch_id?: number | null;
    warehouse_codes?: string[];
  };
}

export interface BizDate {
  biz_date: string;
  is_today?: boolean;
  waves?: number;
  archived?: boolean;
  data_lines?: number;
}

export interface Meta {
  site_title: string;
  version: number;
  biz_dates: BizDate[];
  default_biz_date: string;
  today: string;
  /** 最近一次出库流程节点(配送中心)文件归档时间，侧栏展示；无归档时为空串 */
  outbound_updated_at: string;
  cutoff: string;
  last_scan: string;
  source_dirs: string[];
  files: number;
  scan_sec: number;
  data_range: { min: string | null; max: string | null; days: number };
  archived_dates: string[];
  permissions: string[];
  /** 按仓库切换：当前账号可见的仓库（总部=全部启用仓，普通账号=所属分公司启用仓）。 */
  warehouses?: { code: string; name: string; enabled: boolean }[];
  /** 各仓数据版本（用于缓存键/SSE 校验）；键为仓编码或 "global"。 */
  versions?: Record<string, number>;
}

export interface Series {
  name: string;
  /** 缺月用 null 占位（预测线前半段不画点）。 */
  values: (number | null)[];
  color?: string;
  dashed?: boolean;
  /** false 时不显示数值标签（默认显示）。 */
  labels?: boolean;
}

/* ---------------- 大屏播放配置（backend/domain/screen_config.py） ---------------- */
export type ScreenAudioMode = "off" | "beep" | "speak" | "both";
export type ScreenAudioTrigger = "overdue_new" | "due_soon_new" | "overdue_repeat" | "unread_new";

export interface ScreenBeepConfig {
  tone: number;
  times: number;
  volume: number;
  duration_ms: number;
  gap_ms: number;
}

export interface ScreenSpeakConfig {
  rate: number;
  volume: number;
  routes: boolean;
  max_chars: number;
}

export interface ScreenAudioConfig {
  mode: ScreenAudioMode;
  triggers: ScreenAudioTrigger[];
  beep: ScreenBeepConfig;
  speak: ScreenSpeakConfig;
  min_gap_seconds: number;
  repeat_seconds: number;
}

export interface ScreenItemConfig {
  id: string;
  /** null 表示跟随全局 interval。 */
  dwell: number | null;
  hidden: string[];
  /** 该页统计周期：只对人工作业量汇总页生效；null 跟随看板默认（本周）。 */
  period: "week" | "month" | "quarter" | null;
  /** 0=本期，-1=上一期，以此类推。 */
  offset: number;
}

export interface ScreenConfig {
  version: number;
  items: ScreenItemConfig[];
  interval: number;
  refresh_seconds: number;
  show_title: boolean;
  show_clock: boolean;
  show_banner: boolean;
  audio: ScreenAudioConfig;
}

export interface ScreenCatalogWidget {
  id: string;
  title: string;
  type: string;
}

export interface ScreenCatalogEntry {
  id: string;
  title: string;
  kind: "page" | "dashboard";
  widgets: ScreenCatalogWidget[];
}

/* ---------------- 人工作业量：人员分组 / 明细 / 周月季汇总 ---------------- */
export type LaborGroup = "pick" | "check" | "receive" | "flexible";
export type LaborWorkKind = "pick" | "check" | "receive" | "putaway";

export interface LaborRosterEntry {
  person: string;
  added_at?: string;
}

export interface LaborCandidate {
  person: string;
  pick_rows: number;
  check_rows: number;
  receive_rows: number;
  putaway_rows: number;
  last_work: string;
  wave_person: boolean;
  group: LaborGroup | null;
  dual: boolean;
}

export interface LaborGroupsData {
  pick: LaborRosterEntry[];
  check: LaborRosterEntry[];
  receive: LaborRosterEntry[];
  flexible: LaborRosterEntry[];
  candidates: LaborCandidate[];
  configured: boolean;
  can_edit: boolean;
}

/** 单人当天的四类作业数据（rows/hours 带自动值与人工校正标记）。 */
export interface LaborRow {
  person: string;
  group: LaborGroup | null;
  pick_rows: number;
  pick_hours: number;
  pick_hours_auto: number;
  pick_rate: number | null;
  pick_adjusted: boolean;
  pick_amount: number | null;
  check_rows: number;
  check_hours: number;
  check_hours_auto: number;
  check_rate: number | null;
  check_adjusted: boolean;
  check_amount: number | null;
  receive_rows: number;
  receive_hours: number;
  receive_hours_auto: number;
  receive_rate: number | null;
  receive_adjusted: boolean;
  receive_amount: number | null;
  putaway_rows: number;
  putaway_hours: number;
  putaway_hours_auto: number;
  putaway_rate: number | null;
  putaway_adjusted: boolean;
  putaway_amount: number | null;
  /** 拣货+复核行数（历史口径，工时/人效不用它）。 */
  rows: number;
  rows_total: number;
  hours_total: number;
  rate_total: number | null;
  /** 四类作业合计金额（万元）。 */
  amount?: number | null;
  pick_check_amount?: number | null;
}

export interface LaborAdjustment {
  hours: number | null;
  note?: string | null;
  updated_at?: string;
}

export interface LaborData {
  date: string;
  mode?: "live" | "archive";
  rows: LaborRow[];
  totals: Record<string, number>;
  roster: { configured: boolean; pick: number; check: number; receive: number; flexible: number; size: number };
  ungrouped: {
    people: number;
    pick: { people: number; rows: number; amount: number | null };
    check: { people: number; rows: number; amount: number | null };
    receive: { people: number; rows: number; amount?: number | null };
    putaway: { people: number; rows: number; amount?: number | null };
  };
  adjustments: Record<string, LaborAdjustment>;
  archived?: boolean;
  archived_at?: string | null;
  archived_rows?: number;
  can_adjust?: boolean;
  can_archive?: boolean;
  can_settings?: boolean;
  can_groups?: boolean;
  gap_minutes?: number;
  break_count?: number;
}

export interface LaborDetailData extends LaborData {
  remarks: Record<string, { note: string; updated_at: string }>;
  can_remark: boolean;
  with_amount?: boolean;
}

export interface LaborSummaryGroup {
  people: number;
  days: number;
  rows: number;
  hours: number;
  pick_rows: number;
  pick_hours: number;
  check_rows: number;
  check_hours: number;
  receive_rows: number;
  receive_hours: number;
  putaway_rows: number;
  putaway_hours: number;
  amount: number | null;
  pick_amount: number | null;
  check_amount: number | null;
  receive_amount: number | null;
  putaway_amount: number | null;
  rate: number | null;
  avg_daily: number;
}

export type LaborGroupMap = Record<LaborGroup, LaborSummaryGroup>;

export interface LaborSummaryPerson {
  person: string;
  group: LaborGroup | null;
  days: number;
  rows: number;
  hours: number;
  rate: number | null;
  amount: number | null;
  pick_rows: number;
  pick_hours: number;
  pick_rate: number | null;
  pick_amount: number | null;
  check_rows: number;
  check_hours: number;
  check_rate: number | null;
  check_amount: number | null;
  receive_rows: number;
  receive_hours: number;
  receive_rate: number | null;
  putaway_rows: number;
  putaway_hours: number;
  putaway_rate: number | null;
}

export interface LaborSummaryDayPart {
  rows: number;
  pick_rows: number;
  check_rows: number;
  receive_rows: number;
  putaway_rows: number;
  amount: number | null;
}

export interface LaborSummaryDay {
  date: string;
  pick: LaborSummaryDayPart;
  check: LaborSummaryDayPart;
  receive: LaborSummaryDayPart;
  flexible: LaborSummaryDayPart;
}

export interface LaborSummaryStrip {
  period: "week" | "month" | "quarter";
  label: string;
  start: string;
  end: string;
  groups: LaborGroupMap;
}

export interface LaborSummaryData {
  configured: boolean;
  period: "week" | "month" | "quarter";
  offset: number;
  anchor: string;
  with_amount: boolean;
  range?: {
    start: string;
    end: string;
    clipped_end: string;
    prev_start: string;
    prev_end: string;
    prev_clipped_end: string;
    label: string;
    prev_label: string;
  };
  groups?: LaborGroupMap;
  prev?: { groups: LaborGroupMap };
  totals?: {
    people: number;
    rows: number;
    pick_check_rows: number;
    pick_rows: number;
    check_rows: number;
    receive_rows: number;
    putaway_rows: number;
    hours: number;
    pick_hours: number;
    check_hours: number;
    receive_hours: number;
    putaway_hours: number;
    amount: number | null;
    pick_amount: number | null;
    check_amount: number | null;
    rate: number | null;
  };
  people?: LaborSummaryPerson[];
  daily?: LaborSummaryDay[];
  strip?: LaborSummaryStrip[];
  roster?: { configured: boolean; pick: number; check: number; receive: number; flexible: number; size: number };
  ungrouped?: {
    people: number;
    pick_rows: number;
    check_rows: number;
    receive_rows: number;
    putaway_rows: number;
    amount: number | null;
  };
  coverage?: { days: number; first: string | null; last: string | null };
}
