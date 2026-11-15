import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { useBizDate } from "../lib/hooks";
import { hasPerm, useApp } from "../lib/store";
import { Empty, Loading, Modal, PageHead, Panel, Seg } from "../components/ui";
import { WidgetGrid, usePageLayout } from "../features/dashboard";
import { LaborGroupsDialog } from "../features/labor-groups";
import { LaborSummaryPanel } from "../features/labor-summary";

interface LaborRow {
  person: string;
  group: "pick" | "check" | null;
  pick_rows: number;
  pick_hours: number;
  pick_rate: number | null;
  pick_adjusted: number | null;
  check_rows: number;
  check_hours: number;
  check_rate: number | null;
  check_adjusted: number | null;
  rows: number;
}

interface LaborData {
  date: string;
  rows: LaborRow[];
  totals: {
    people: number;
    rows: number;
    pick_rows: number;
    check_rows: number;
    pick_hours: number;
    check_hours: number;
    pick_rate: number | null;
    check_rate: number | null;
  };
  roster: { configured: boolean; pick: number; check: number; size: number };
  ungrouped: {
    people: number;
    pick: { people: number; rows: number; amount?: number };
    check: { people: number; rows: number; amount?: number };
  };
  adjustments: Record<string, { hours: number | null }>;
  archived: boolean;
  archived_at: string | null;
  archived_rows: number;
  can_adjust: boolean;
  can_archive: boolean;
  can_settings: boolean;
  can_groups: boolean;
  gap_minutes: number;
  break_count: number;
}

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

function groupBadge(group: "pick" | "check" | null) {
  if (group === "pick") return <span className="badge pick">拣货组</span>;
  if (group === "check") return <span className="badge check">复核组</span>;
  return <span className="badge">未分组</span>;
}

function SettingsDialog({
  onClose,
  onSaved,
  date,
  archived,
  canArchive,
}: {
  onClose: () => void;
  onSaved: () => void;
  date: string;
  archived: boolean;
  canArchive: boolean;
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
    <Modal
      title="作业设置 · 工时口径与存档"
      wide
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={busy || !loaded} onClick={save}>保存并生效</button>
        </>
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
        <button className="btn btn-sm" onClick={() => setRows([...rows, { start: "", end: "", enabled: true, note: "" }])}>
          + 添加休息时段
        </button>
      </div>
      <div className="field">
        <label>存档</label>
        {canArchive && (
          <button className="btn btn-sm" disabled={busy} onClick={archive}>
            {archived ? "重新存档本日（覆盖）" : "存档本日"}
          </button>
        )}{" "}
        {canArchive && (
          <button className="btn btn-sm" disabled={busy} onClick={rearchive}>
            按新口径重新存档全部日期
          </button>
        )}
        <div className="small muted" style={{ marginTop: 4 }}>
          自动归档照常运行；已存档日期可在这里手动覆盖。历史查看/导出在「数据源 → 每日归档 → 人效归档」。
        </div>
      </div>
    </Modal>
  );
}

function AdjustCell({ row, date, onSaved }: { row: LaborRow; date: string; onSaved: () => void }) {
  const toast = useApp((state) => state.toast);
  const [pick, setPick] = useState(row.pick_adjusted === null ? "" : String(row.pick_adjusted));
  const [check, setCheck] = useState(row.check_adjusted === null ? "" : String(row.check_adjusted));

  const put = async (role: string, value: string) => {
    await api("/api/labor/adjust", {
      method: "PUT",
      body: { date, person: row.person, role, hours: value.trim() === "" ? null : Number(value) },
    });
  };

  const save = async () => {
    try {
      await Promise.all([put("pick", pick), put("check", check)]);
      toast(`已保存 ${row.person} 的工时`, "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  const clear = async () => {
    try {
      await Promise.all([put("pick", ""), put("check", "")]);
      toast("已恢复自动工时", "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  return (
    <td className="nowrap">
      <input className="input" style={{ width: 64, height: 24 }} value={pick} placeholder={num(row.pick_hours, 2)}
        onChange={(event) => setPick(event.target.value)} />{" "}
      <input className="input" style={{ width: 64, height: 24 }} value={check} placeholder={num(row.check_hours, 2)}
        onChange={(event) => setCheck(event.target.value)} />{" "}
      <button className="btn btn-sm btn-primary" onClick={save}>保存</button>{" "}
      <button className="btn btn-sm btn-ghost" onClick={clear}>恢复自动</button>
    </td>
  );
}

export default function LaborPage() {
  const date = useBizDate();
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const [tab, setTab] = useState<"live" | "summary">("live");
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [groupsOpen, setGroupsOpen] = useState(false);

  const layout = usePageLayout("labor");
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["labor", date],
    queryFn: () => api<LaborData>("/api/labor", { query: { date } }),
    enabled: Boolean(date) && tab === "live",
  });

  const canAdjust = hasPerm(me, "action.labor.adjust") && data?.can_adjust;
  const canSettings = hasPerm(me, "action.labor.settings");

  const roster = data?.roster;
  const configured = roster?.configured === true;

  return (
    <>
      <PageHead
        title="人工作业量"
        sub={
          tab === "live"
            ? `按作业日期统计 ${data?.date || date} · 一人一组、双角色两种作业都计入 · 人效 = 行数 ÷ 有效作业工时`
            : "按作业日期统计 · 仅统计名单内人员 · 周 / 月 / 季度汇总（含金额与上期对比）"
        }
      >
        <Seg
          items={[
            { key: "live", label: "实时" },
            { key: "summary", label: "汇总" },
          ]}
          value={tab}
          onChange={setTab}
        />
        <button className="btn" onClick={() => setGroupsOpen(true)}>人员分组</button>
        {canSettings && <button className="btn" onClick={() => setSettingsOpen(true)}>作业设置</button>}
        <button className="btn" onClick={() => {
          if (tab === "live") {
            void refetch();
            void queryClient.invalidateQueries({ queryKey: ["widget"] });
          } else {
            void queryClient.invalidateQueries({ queryKey: ["labor-summary"] });
            void queryClient.invalidateQueries({ queryKey: ["page", "labor_summary"] });
            void queryClient.invalidateQueries({ queryKey: ["widget"] });
          }
        }}>
          刷新
        </button>
      </PageHead>

      {tab === "live" && data && (
        <div className={`banner${configured ? "" : " warn"}`}>
          {configured ? (
            <>
              仅统计 <b>拣货组 {roster?.pick} 人</b> / <b>复核组 {roster?.check} 人</b>（一人一组，双角色两种作业都计入）
              {(data.ungrouped.people > 0 || data.ungrouped.pick.rows > 0 || data.ungrouped.check.rows > 0) && (
                <> · 已排除 {data.ungrouped.people} 人（拣货 {num(data.ungrouped.pick.rows)} 行 / 复核 {num(data.ungrouped.check.rows)} 行）</>
              )}
            </>
          ) : (
            <>人员名单未配置：暂按全部人员统计。配置后只统计拣货组 / 复核组名单内人员。</>
          )}
          <button className="btn btn-sm" onClick={() => setGroupsOpen(true)}>查看名单</button>
        </div>
      )}

      {tab === "summary" && (
        <LaborSummaryPanel date={date} onOpenGroups={() => setGroupsOpen(true)} />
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

          <Panel
            title="人员明细与工时校正"
            sub="同一人既有拣货又有复核时，两种作业都列出；工时默认自动计算，可手工改成实际工时"
            flush
          >
            {isLoading && <Loading />}
            {error && <Empty text={(error as Error).message} />}
            {data && data.rows.length === 0 && (
              <Empty text="该作业日期没有人员作业数据（人员字段从 2026-11-03 起采集）" />
            )}
            {data && data.rows.length > 0 && (
              <div className="table-wrap" style={{ maxHeight: 520 }}>
                <table className="tbl">
                  <thead>
                    <tr>
                      <th>分组</th>
                      <th>人员</th>
                      <th className="num">拣货行</th>
                      <th className="num">拣货小时</th>
                      <th className="num">拣货人效</th>
                      <th className="num">复核行</th>
                      <th className="num">复核小时</th>
                      <th className="num">复核人效</th>
                      {canAdjust && <th>校正（拣货/复核 小时）</th>}
                    </tr>
                  </thead>
                  <tbody>
                    {data.rows.map((row) => {
                      const adjusted = row.pick_adjusted !== null || row.check_adjusted !== null;
                      return (
                        <tr key={row.person}>
                          <td>{groupBadge(row.group)}</td>
                          <td>
                            {row.person}
                            {adjusted && <> <span className="badge warn">已校正</span></>}
                          </td>
                          <td className="num">{row.pick_rows}</td>
                          <td className="num">{num(row.pick_hours, 2)}</td>
                          <td className="num">{row.pick_rate === null ? "-" : num(row.pick_rate, 1)}</td>
                          <td className="num">{row.check_rows}</td>
                          <td className="num">{num(row.check_hours, 2)}</td>
                          <td className="num">{row.check_rate === null ? "-" : num(row.check_rate, 1)}</td>
                          {canAdjust && <AdjustCell row={row} date={date} onSaved={() => void refetch()} />}
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </Panel>

          {data && configured && (
            <Panel title="被排除人员（不在名单内）" sub="这些人的作业量不计入上方与汇总；若属于拣货组/复核组请加入名单">
              <div className="small" style={{ lineHeight: 1.9 }}>
                共 <b>{data.ungrouped.people}</b> 人：
                拣货 {data.ungrouped.pick.people} 人 / {num(data.ungrouped.pick.rows)} 行；
                复核 {data.ungrouped.check.people} 人 / {num(data.ungrouped.check.rows)} 行。
                <button className="btn btn-sm" style={{ marginLeft: 8 }} onClick={() => setGroupsOpen(true)}>去配置名单</button>
              </div>
            </Panel>
          )}
        </>
      )}

      {settingsOpen && (
        <SettingsDialog
          onClose={() => setSettingsOpen(false)}
          onSaved={() => {
            setSettingsOpen(false);
            void refetch();
          }}
          date={date}
          archived={Boolean(data?.archived)}
          canArchive={Boolean(hasPerm(me, "action.labor.archive"))}
        />
      )}

      {groupsOpen && (
        <LaborGroupsDialog
          onClose={() => {
            setGroupsOpen(false);
            void refetch();
          }}
        />
      )}
    </>
  );
}
