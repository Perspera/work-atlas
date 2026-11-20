import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { useBizDate } from "../lib/hooks";
import { LABOR_TABS, type LaborTab } from "../lib/labor-tabs";
import { hasPerm, useApp } from "../lib/store";
import type { LaborData, LaborGroup } from "../lib/types";
import { Empty, Loading, PageHead, Panel } from "../components/ui";
import { WidgetGrid, usePageLayout } from "../features/dashboard";
import LaborDetailPanel from "../features/labor-detail";
import { LaborGroupsPanel } from "../features/labor-groups";
import { LaborSummaryPanel } from "../features/labor-summary";

interface BreakRow {
  start: string;
  end: string;
  enabled: boolean;
  note: string;
}

interface SettingsData {
  gap_minutes: number;
  breaks: BreakRow[];
  can_edit: boolean;
}

export const GROUP_LABELS: Record<LaborGroup, string> = {
  pick: "拣货组",
  check: "复核组",
  receive: "收货组",
  flexible: "机动组",
};

export function groupBadge(group: LaborGroup | null) {
  if (group) return <span className={`badge ${group}`}>{GROUP_LABELS[group]}</span>;
  return <span className="badge">未分组</span>;
}

function SettingsPanel({
  date,
  archived,
  canArchive,
  onSaved,
}: {
  date: string;
  archived: boolean;
  canArchive: boolean;
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const [gap, setGap] = useState("");
  const [rows, setRows] = useState<BreakRow[]>([]);
  const [busy, setBusy] = useState(false);
  const [loaded, setLoaded] = useState(false);

  useQuery({
    queryKey: ["labor-settings"],
    queryFn: async () => {
      const data = await api<SettingsData>("/api/labor/settings");
      if (!data.can_edit) throw new Error("没有修改作业设置的权限");
      setGap(String(data.gap_minutes || 30));
      setRows(data.breaks || []);
      setLoaded(true);
      return data;
    },
    retry: false,
  });

  const save = async () => {
    setBusy(true);
    try {
      await api("/api/labor/settings", {
        method: "PUT",
        body: { gap_minutes: Number(gap), breaks: rows },
      });
      toast("作业设置已保存", "ok");
      setBusy(false);
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
      setBusy(false);
    }
  };

  const archive = async () => {
    const force = archived;
    if (!window.confirm(force
      ? `会用当前数据覆盖 ${date} 的人效存档（留审计）。确定？`
      : `把 ${date} 的人工作业量按作业日期存档。确定？`)) {
      return;
    }
    setBusy(true);
    try {
      const result = await api<{ count: number }>("/api/labor/archive", { method: "POST", body: { date, force } });
      toast(`已存档 ${result.count} 条人效记录`, "ok");
      setBusy(false);
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
      setBusy(false);
    }
  };

  const rearchive = async () => {
    if (!window.confirm("按新口径重新存档全部日期？会覆盖历史人效存档（留审计）。")) return;
    setBusy(true);
    try {
      const result = await api<{ dates: string[] }>("/api/labor/rearchive", { method: "POST" });
      toast(`已重算 ${result.dates.length} 个日期`, "ok");
      setBusy(false);
    } catch (error) {
      toast((error as Error).message, "err");
      setBusy(false);
    }
  };

  return (
    <Panel
      title="作业设置 · 工时口径与存档"
      sub="相邻作业间隔、休息时段与人效存档；保存后对新计算生效"
      actions={
        <button className="btn btn-primary" disabled={busy || !loaded} onClick={save}>
          保存并生效
        </button>
      }
    >
      <div className="field">
        <label>相邻作业间隔阈值（分钟）</label>
        <input className="input" type="number" min={1} max={240} value={gap}
          onChange={(event) => setGap(event.target.value)} />
        <div className="small muted">两次作业间隔 ≤ 阈值才计入工时；超过视为休息不计。默认 30 分钟。</div>
      </div>
      <div className="field">
        <label>休息时段（每天适用，可多条）</label>
        {rows.length === 0 && <div className="small muted">还没有休息时段</div>}
        {rows.map((row, index) => (
          <div key={index} style={{ display: "flex", gap: 6, alignItems: "center", marginBottom: 6 }}>
            <input className="input" style={{ width: 80 }} placeholder="12:00" value={row.start}
              onChange={(event) => setRows(rows.map((item, i) => (i === index ? { ...item, start: event.target.value } : item)))} />
            <span>—</span>
            <input className="input" style={{ width: 80 }} placeholder="13:00" value={row.end}
              onChange={(event) => setRows(rows.map((item, i) => (i === index ? { ...item, end: event.target.value } : item)))} />
            <label className="small">
              <input type="checkbox" checked={row.enabled}
                onChange={(event) => setRows(rows.map((item, i) => (i === index ? { ...item, enabled: event.target.checked } : item)))} /> 启用
            </label>
            <input className="input" style={{ flex: 1 }} placeholder="备注（如 午休）" value={row.note}
              onChange={(event) => setRows(rows.map((item, i) => (i === index ? { ...item, note: event.target.value } : item)))} />
            <button className="btn btn-sm btn-danger" onClick={() => setRows(rows.filter((_, i) => i !== index))}>
              删除
            </button>
          </div>
        ))}
        <button className="btn btn-sm" style={{ alignSelf: "flex-start" }} onClick={() => setRows([...rows, { start: "", end: "", enabled: true, note: "" }])}>
          + 添加休息时段
        </button>
      </div>
      <div className="field">
        <label>存档</label>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
          {canArchive && (
            <button className="btn btn-sm" disabled={busy} onClick={archive}>
              {archived ? "重新存档本日（覆盖）" : "存档本日"}
            </button>
          )}
          {canArchive && (
            <button className="btn btn-sm" disabled={busy} onClick={rearchive}>
              按新口径重新存档全部日期
            </button>
          )}
        </div>
        <div className="small muted" style={{ marginTop: 4 }}>
          自动归档照常运行；已存档日期可在这里手动覆盖。历史查看/导出在「数据源 → 每日归档 → 人效归档」。
        </div>
      </div>
    </Panel>
  );
}

const TAB_SUBS: Record<LaborTab, string> = {
  live: "一人一组、拣货/复核/收货/上架四类作业都计入 · 人效 = 行数 ÷ 有效作业工时",
  summary: "仅统计名单内人员 · 周 / 月 / 季度汇总（含金额与上期对比）",
  detail: "名单内全部人员的四类作业行数 / 工时 / 人效 / 金额；工时可直接校正，并填写当天备注",
  groups: "人员按拣货 / 复核 / 收货 / 机动分组；一人只能归一个组，名单外作业不计入",
  settings: "工时口径、休息时段与人效存档",
};

export default function LaborPage() {
  const date = useBizDate();
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();

  const canSettings = hasPerm(me, "action.labor.settings");

  const rawTab = searchParams.get("tab") || "";
  const known = LABOR_TABS.some((item) => item.key === rawTab);
  let tab: LaborTab = known ? (rawTab as LaborTab) : "live";
  if (tab === "settings" && !canSettings) tab = "live";

  const setTab = (next: LaborTab) => {
    const params = new URLSearchParams(searchParams);
    if (next === "live") params.delete("tab");
    else params.set("tab", next);
    setSearchParams(params, { replace: true });
  };

  useEffect(() => {
    if (rawTab === tab) return;
    const params = new URLSearchParams(searchParams);
    if (tab === "live") params.delete("tab");
    else params.set("tab", tab);
    setSearchParams(params, { replace: true });
  }, [rawTab, tab, searchParams, setSearchParams]);

  const layout = usePageLayout("labor");
  const { data, error, refetch } = useQuery({
    queryKey: ["labor", date],
    queryFn: () => api<LaborData>("/api/labor", { query: { date } }),
    enabled: Boolean(date),
  });

  const roster = data?.roster;
  const configured = roster?.configured === true;
  const ungrouped = data?.ungrouped;

  const refresh = () => {
    if (tab === "live") {
      void refetch();
      void queryClient.invalidateQueries({ queryKey: ["widget"] });
    } else if (tab === "detail") {
      void queryClient.invalidateQueries({ queryKey: ["labor-detail"] });
      void queryClient.invalidateQueries({ queryKey: ["labor"] });
      void queryClient.invalidateQueries({ queryKey: ["widget"] });
    } else if (tab === "groups") {
      void queryClient.invalidateQueries({ queryKey: ["labor-groups"] });
      void queryClient.invalidateQueries({ queryKey: ["labor"] });
    } else if (tab === "settings") {
      void queryClient.invalidateQueries({ queryKey: ["labor-settings"] });
      void queryClient.invalidateQueries({ queryKey: ["labor"] });
    } else {
      void queryClient.invalidateQueries({ queryKey: ["labor-summary"] });
      void queryClient.invalidateQueries({ queryKey: ["page", "labor_summary"] });
      void queryClient.invalidateQueries({ queryKey: ["widget"] });
    }
  };

  return (
    <>
      <PageHead
        title="人工作业量"
        sub={tab === "live" ? `按作业日期统计 ${data?.date || date} · ${TAB_SUBS.live}` : TAB_SUBS[tab]}
      >
        <button className="btn" onClick={refresh}>刷新</button>
      </PageHead>

      {tab === "live" && data && (
        <div className={`banner${configured ? "" : " warn"}`}>
          {configured ? (
            <>
              仅统计{" "}
              {(["pick", "check", "receive", "flexible"] as LaborGroup[]).map((group, index) => (
                <span key={group}>
                  {index > 0 && " / "}
                  <b>{GROUP_LABELS[group]} {roster?.[group] ?? 0} 人</b>
                </span>
              ))}{" "}
              （一人一组；四类作业按作业人计入本人所属组）
              {ungrouped && ungrouped.people > 0 && (
                <> · 已排除 {ungrouped.people} 人（拣货 {num(ungrouped.pick.rows)} 行 / 复核 {num(ungrouped.check.rows)} 行 / 收货 {num(ungrouped.receive.rows)} 行 / 上架 {num(ungrouped.putaway.rows)} 行）</>
              )}
            </>
          ) : (
            <>人员名单未配置：暂按全部人员统计。配置后只统计名单内人员。</>
          )}
          <button className="btn btn-sm" onClick={() => setTab("groups")}>查看名单</button>
        </div>
      )}

      {tab === "summary" && (
        <LaborSummaryPanel date={date} onOpenGroups={() => setTab("groups")} />
      )}

      {tab === "detail" && <LaborDetailPanel date={date} />}

      {tab === "groups" && <LaborGroupsPanel onSaved={() => void refetch()} />}

      {tab === "settings" && canSettings && (
        <SettingsPanel
          date={date}
          archived={Boolean(data?.archived)}
          canArchive={Boolean(hasPerm(me, "action.labor.archive"))}
          onSaved={() => void refetch()}
        />
      )}

      {tab === "live" && (
        <>
          {layout.data && layout.data.layout.widgets.length > 0 && (
            <div style={{ marginBottom: 14 }}>
              <WidgetGrid layout={layout.data.layout} date={date} mode="live" />
              <div className="small muted" style={{ marginTop: 6 }}>
                以上组件与「今日总览」一样在看板总台可编辑：数据集 / 维度 / 指标 / 排序 / 条数 / 横竖向 / 数值标签 / 堆叠 / 较上一作业日 / 配色。
              </div>
            </div>
          )}

          {error && <Empty text={(error as Error).message} />}

          {data && configured && ungrouped && (
            <Panel title="被排除人员（不在名单内）" sub="这些人的作业量不计入上方与汇总；若属于某个组请加入名单">
              <div className="small" style={{ lineHeight: 1.9 }}>
                共 <b>{ungrouped.people}</b> 人：
                拣货 {ungrouped.pick.people} 人 / {num(ungrouped.pick.rows)} 行；
                复核 {ungrouped.check.people} 人 / {num(ungrouped.check.rows)} 行；
                收货 {ungrouped.receive.people} 人 / {num(ungrouped.receive.rows)} 行；
                上架 {ungrouped.putaway.people} 人 / {num(ungrouped.putaway.rows)} 行。
                <button className="btn btn-sm" style={{ marginLeft: 8 }} onClick={() => setTab("groups")}>去配置名单</button>
              </div>
            </Panel>
          )}

          {!data && !error && <Loading />}
        </>
      )}
    </>
  );
}
