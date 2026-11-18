import { Fragment, useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { hasPerm, useApp } from "../lib/store";
import type { LaborDetailData, LaborGroup, LaborRow, LaborWorkKind } from "../lib/types";
import { Empty, Kpi, KpiBand, Loading, Panel } from "../components/ui";
import { GROUP_LABELS, groupBadge } from "../pages/labor";

const KINDS: { key: LaborWorkKind; label: string }[] = [
  { key: "pick", label: "拣货" },
  { key: "check", label: "复核" },
  { key: "receive", label: "收货" },
  { key: "putaway", label: "上架" },
];

const GROUPS: LaborGroup[] = ["pick", "check", "receive", "flexible"];
const GROUP_ORDER: (LaborGroup | null)[] = [...GROUPS, null];

function raw(row: LaborRow) {
  return row as unknown as Record<string, unknown>;
}

function kindValues(row: LaborRow, kind: LaborWorkKind) {
  const value = raw(row);
  return {
    rows: Number(value[`${kind}_rows`] || 0),
    hours: Number(value[`${kind}_hours`] || 0),
    auto: Number(value[`${kind}_hours_auto`] || 0),
    rate: (value[`${kind}_rate`] ?? null) as number | null,
    amount: (value[`${kind}_amount`] ?? null) as number | null,
    adjusted: Boolean(value[`${kind}_adjusted`]),
  };
}

function DetailRow({
  row,
  date,
  adjustments,
  remark,
  withAmount,
  canAdjust,
  canRemark,
  onSaved,
}: {
  row: LaborRow;
  date: string;
  adjustments: Record<string, number | null>;
  remark: string;
  withAmount: boolean;
  canAdjust: boolean;
  canRemark: boolean;
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const [hours, setHours] = useState<Record<string, string>>({});
  const [note, setNote] = useState(remark);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const next: Record<string, string> = {};
    for (const kind of KINDS) {
      const value = adjustments[kind.key];
      next[kind.key] = value === null || value === undefined ? "" : String(value);
    }
    setHours(next);
    setNote(remark);
  }, [row.person, date, adjustments, remark]);

  const adjusted = KINDS.some((kind) => kindValues(row, kind.key).adjusted);

  const putAdjust = (kind: LaborWorkKind, value: string) =>
    api("/api/labor/adjust", {
      method: "PUT",
      body: {
        date,
        person: row.person,
        role: kind,
        hours: value.trim() === "" ? null : Number(value),
      },
    });

  const save = async () => {
    setBusy(true);
    try {
      for (const kind of KINDS) {
        await putAdjust(kind.key, hours[kind.key] ?? "");
      }
      if (canRemark) {
        await api("/api/labor/remark", {
          method: "PUT",
          body: { date, person: row.person, note },
        });
      }
      toast(`已保存 ${row.person} 的工时/备注`, "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setBusy(false);
    }
  };

  const restore = async () => {
    setBusy(true);
    try {
      for (const kind of KINDS) {
        await putAdjust(kind.key, "");
      }
      setHours({});
      toast("已恢复自动工时", "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setBusy(false);
    }
  };

  const totalAmount = raw(row).amount as number | null | undefined;

  return (
    <tr>
      <td>{groupBadge(row.group)}</td>
      <td className="nowrap">
        {row.person}
        {adjusted && <> <span className="badge warn">已校正</span></>}
      </td>
      {KINDS.map((kind) => {
        const value = kindValues(row, kind.key);
        return (
          <Fragment key={kind.key}>
            <td className="num">{value.rows}</td>
            <td className="num">
              {value.adjusted ? <b>{num(value.hours, 2)}</b> : num(value.hours, 2)}
            </td>
            <td className="nowrap">
              {canAdjust ? (
                <input
                  className="input"
                  style={{ width: 66, height: 24 }}
                  inputMode="decimal"
                  placeholder={num(value.auto, 2)}
                  value={hours[kind.key] ?? ""}
                  onChange={(event) => setHours({ ...hours, [kind.key]: event.target.value })}
                />
              ) : "-"}
            </td>
            <td className="num">
              {value.rate === null ? "-" : num(value.rate, 1)}
            </td>
            {withAmount && (
              <td className="num">{value.amount === null ? "-" : num(value.amount, 2)}</td>
            )}
          </Fragment>
        );
      })}
      <td className="num"><b>{row.rows_total}</b></td>
      <td className="num"><b>{num(row.hours_total, 2)}</b></td>
      <td className="num">{row.rate_total === null ? "-" : num(row.rate_total, 1)}</td>
      {withAmount && <td className="num"><b>{totalAmount === null || totalAmount === undefined ? "-" : num(totalAmount, 2)}</b></td>}
      <td>
        {canRemark ? (
          <input
            className="input"
            style={{ width: 140, height: 24 }}
            placeholder="备注"
            maxLength={200}
            value={note}
            onChange={(event) => setNote(event.target.value)}
          />
        ) : (remark || "-")}
      </td>
      <td className="nowrap">
        {canAdjust && (
          <>
            <button className="btn btn-sm btn-primary" disabled={busy} onClick={save}>保存</button>{" "}
            <button className="btn btn-sm btn-ghost" disabled={busy} onClick={restore}>恢复自动</button>
          </>
        )}
      </td>
    </tr>
  );
}

export default function LaborDetailPanel({ date }: { date: string }) {
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const [group, setGroup] = useState<"all" | LaborGroup>("all");
  const [search, setSearch] = useState("");
  const [onlyWork, setOnlyWork] = useState(false);
  const [onlyAdjusted, setOnlyAdjusted] = useState(false);

  const { data, isLoading, error } = useQuery({
    queryKey: ["labor-detail", date],
    queryFn: () => api<LaborDetailData>("/api/labor/detail", { query: { date } }),
    enabled: Boolean(date),
  });

  const canAdjust = Boolean(hasPerm(me, "action.labor.adjust") && data?.can_adjust);
  const canRemark = Boolean(hasPerm(me, "action.labor.remark") && data?.can_remark);
  const withAmount = Boolean(hasPerm(me, "field.amount") && data?.with_amount !== false);

  const rows = useMemo(() => {
    if (!data) return [];
    const keyword = search.trim();
    const filtered = data.rows.filter((row) => {
      if (group !== "all" && row.group !== group) return false;
      if (keyword && !row.person.includes(keyword)) return false;
      if (onlyWork && (row.rows_total || 0) <= 0) return false;
      if (onlyAdjusted && !KINDS.some((kind) => kindValues(row, kind.key).adjusted)) return false;
      return true;
    });
    return filtered.sort((a, b) => {
      const ga = GROUP_ORDER.indexOf((a.group as LaborGroup | null) ?? null);
      const gb = GROUP_ORDER.indexOf((b.group as LaborGroup | null) ?? null);
      if (ga !== gb) return ga - gb;
      if (b.rows_total !== a.rows_total) return b.rows_total - a.rows_total;
      return a.person.localeCompare(b.person, "zh-CN");
    });
  }, [data, group, search, onlyWork, onlyAdjusted]);

  const totals = data?.totals;
  const groupCounts = data
    ? GROUPS.map((key) => ({
        key,
        count: data.rows.filter((row) => row.group === key).length,
      }))
    : [];

  const refreshAll = () => {
    void queryClient.invalidateQueries({ queryKey: ["labor-detail"] });
    void queryClient.invalidateQueries({ queryKey: ["labor"] });
    void queryClient.invalidateQueries({ queryKey: ["labor-summary"] });
    void queryClient.invalidateQueries({ queryKey: ["widget"] });
  };

  return (
    <>
      <Panel title="筛选" sub="同一组组员排在一起：按 分组 → 合计行数 → 姓名 排序">
        <div className="toolbar" style={{ flexWrap: "wrap", gap: 10 }}>
          <label className="small">
            分组{" "}
            <select className="input" value={group} onChange={(event) => setGroup(event.target.value as "all" | LaborGroup)}>
              <option value="all">全部（{data?.rows.length ?? 0} 人）</option>
              {GROUPS.map((key) => (
                <option key={key} value={key}>
                  {GROUP_LABELS[key]}（{groupCounts.find((item) => item.key === key)?.count ?? 0} 人）
                </option>
              ))}
            </select>
          </label>
          <label className="small">
            姓名{" "}
            <input className="input" placeholder="输入姓名筛选" value={search}
              onChange={(event) => setSearch(event.target.value)} />
          </label>
          <label className="small">
            <input type="checkbox" checked={onlyWork} onChange={(event) => setOnlyWork(event.target.checked)} /> 只看有作业
          </label>
          <label className="small">
            <input type="checkbox" checked={onlyAdjusted} onChange={(event) => setOnlyAdjusted(event.target.checked)} /> 只看已校正
          </label>
          <span className="small muted">共 {rows.length} 人</span>
        </div>
        <div className="small muted" style={{ marginTop: 6 }}>
          名单：{groupCounts.map((item) => `${GROUP_LABELS[item.key]} ${item.count} 人`).join(" / ")}
          {data && !data.roster.configured && "（未配置名单，暂按全部人员统计）"}
          {withAmount && " · 金额 = 数量 × 备件主数据调拨价，单位万元"}
        </div>
      </Panel>

      {totals && (
        <KpiBand cols={6}>
          <Kpi label="名单人数" value={num(totals.people)} unit="人" />
          <Kpi label="合计作业行" value={num(totals.rows)} sub={`拣 ${num(totals.pick_rows)} / 复 ${num(totals.check_rows)} / 收 ${num(totals.receive_rows)} / 上 ${num(totals.putaway_rows)}`} />
          <Kpi label="合计有效工时" value={num(totals.hours_total, 2)} unit="h" />
          <Kpi label="合计人效" value={num(totals.rate_total, 1)} unit="行/小时" />
          <Kpi label="收货金额" value={withAmount ? num(totals.receive_amount, 2) : "-"} unit="万元" sub={`${num(totals.receive_rows)} 行 / ${num(totals.receive_hours, 2)} h`} />
          <Kpi label="上架金额" value={withAmount ? num(totals.putaway_amount, 2) : "-"} unit="万元" sub={`${num(totals.putaway_rows)} 行 / ${num(totals.putaway_hours, 2)} h`} />
        </KpiBand>
      )}

      <Panel
        title="人员明细"
        sub="每类作业的「校正」输入框留空 = 用自动工时；填入数字 = 按实际工时（0~24）。表头和前两列已冻结"
        flush
      >
        {isLoading && <Loading />}
        {error && <Empty text={(error as Error).message} />}
        {data && data.rows.length === 0 && (
          <Empty text="该作业日期没有人员作业数据（人员字段从 2026-11-03 起采集）" />
        )}
        {data && data.rows.length > 0 && rows.length === 0 && <Empty text="当前筛选条件下没有人员" />}
        {rows.length > 0 && (
          <div className="table-wrap detail-wrap">
            <table className="tbl tbl-sticky freeze-2">
              <thead>
                <tr>
                  <th>分组</th>
                  <th>人员</th>
                  {KINDS.map((kind) => (
                    <Fragment key={kind.key}>
                      <th className="num">{kind.label}行</th>
                      <th className="num">{kind.label}工时</th>
                      <th className="num">{kind.label}校正</th>
                      <th className="num">{kind.label}人效</th>
                      {withAmount && <th className="num">{kind.label}金额</th>}
                    </Fragment>
                  ))}
                  <th className="num">合计行</th>
                  <th className="num">合计工时</th>
                  <th className="num">合计人效</th>
                  {withAmount && <th className="num">合计金额</th>}
                  <th>备注</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => {
                  const adjustments: Record<string, number | null> = {};
                  for (const kind of KINDS) {
                    const found = data?.adjustments[`${row.person}|${kind.key}`];
                    adjustments[kind.key] = found?.hours ?? null;
                  }
                  return (
                    <DetailRow
                      key={`${row.person}|${date}`}
                      row={row}
                      date={date}
                      adjustments={adjustments}
                      remark={data?.remarks[row.person]?.note ?? ""}
                      withAmount={withAmount}
                      canAdjust={canAdjust}
                      canRemark={canRemark}
                      onSaved={refreshAll}
                    />
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
    </>
  );
}
