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
  scopes?: Record<string, unknown>;
  is_admin?: boolean;
  unread_alerts?: number;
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
  cutoff: string;
  last_scan: string;
  source_dirs: string[];
  files: number;
  scan_sec: number;
  data_range: { min: string | null; max: string | null; days: number };
  archived_dates: string[];
  permissions: string[];
}

export interface Series {
  name: string;
  values: number[];
}

export interface VolumeBreakdown {
  label: string;
  lines: number;
  groups: number;
  amount: number;
  prev_lines: number;
  prev_amount: number;
  yoy_lines: number;
  yoy_amount: number;
}

export interface VolumePeriodData {
  range: {
    period: string;
    start: string;
    end: string;
    prev_start: string;
    prev_end: string;
    yoy_start: string;
    yoy_end: string;
  };
  totals: { lines: number; groups: number; amount: number | null };
  prev: { lines: number; groups: number; amount: number | null };
  yoy: { lines: number; groups: number; amount: number | null };
  breakdowns: Record<string, VolumeBreakdown[]>;
  detail: {
    group_no: string;
    wave_no: string | null;
    dealer: string | null;
    route: string | null;
    zone: string | null;
    region: string | null;
    doc_type: string | null;
    lines: number;
    amount: number | null;
  }[];
  with_amount: boolean;
}

/* ---------------- 人工作业量：人员分组 / 周月季汇总 ---------------- */
export interface LaborRosterEntry {
  person: string;
  added_at?: string;
}

export interface LaborCandidate {
  person: string;
  pick_rows: number;
  check_rows: number;
  last_work: string;
  wave_person: boolean;
  group: "pick" | "check" | null;
  dual: boolean;
}

export interface LaborGroupsData {
  pick: LaborRosterEntry[];
  check: LaborRosterEntry[];
  candidates: LaborCandidate[];
  configured: boolean;
  can_edit: boolean;
}

export interface LaborSummaryGroup {
  people: number;
  days: number;
  rows: number;
  pick_rows: number;
  check_rows: number;
  hours: number;
  pick_hours: number;
  check_hours: number;
  amount: number | null;
  pick_amount: number | null;
  check_amount: number | null;
  rate: number | null;
  avg_daily: number;
}

export interface LaborSummaryPerson {
  person: string;
  group: "pick" | "check";
  pick_rows: number;
  pick_hours: number;
  pick_rate: number | null;
  pick_amount: number | null;
  check_rows: number;
  check_hours: number;
  check_rate: number | null;
  check_amount: number | null;
  days: number;
  rows: number;
  hours: number;
  rate: number | null;
  amount: number | null;
}

export interface LaborSummaryDayPart {
  rows: number;
  pick_rows: number;
  check_rows: number;
  amount: number | null;
}

export interface LaborSummaryDay {
  date: string;
  pick: LaborSummaryDayPart;
  check: LaborSummaryDayPart;
}

export interface LaborSummaryStrip {
  period: "week" | "month" | "quarter";
  label: string;
  start: string;
  end: string;
  groups: { pick: LaborSummaryGroup; check: LaborSummaryGroup };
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
  groups?: { pick: LaborSummaryGroup; check: LaborSummaryGroup };
  prev?: { groups: { pick: LaborSummaryGroup; check: LaborSummaryGroup } };
  totals?: {
    people: number;
    rows: number;
    pick_rows: number;
    check_rows: number;
    hours: number;
    amount: number | null;
    rate: number | null;
  };
  people?: LaborSummaryPerson[];
  daily?: LaborSummaryDay[];
  strip?: LaborSummaryStrip[];
  roster?: { configured: boolean; pick: number; check: number; size: number };
  ungrouped?: { people: number; pick_rows: number; check_rows: number; amount: number | null };
  coverage?: { days: number; first: string | null; last: string | null };
}

