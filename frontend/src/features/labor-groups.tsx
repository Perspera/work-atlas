import { useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { useApp } from "../lib/store";
import { Loading } from "../components/ui";
import type { LaborGroupsData, LaborGroup } from "../lib/types";

const GROUPS: { key: LaborGroup; label: string }[] = [
  { key: "pick", label: "拣货组" },
  { key: "check", label: "复核组" },
  { key: "receive", label: "收货组" },
  { key: "flexible", label: "机动组" },
];

const EMPTY: Record<LaborGroup, string[]> = { pick: [], check: [], receive: [], flexible: [] };

function groupBadge(group: LaborGroup | null) {
  const found = GROUPS.find((item) => item.key === group);
  if (found) return <span className={`badge ${found.key}`}>{found.label}</span>;
  return <span className="badge">未加入</span>;
}

export function LaborGroupsPanel({ onSaved }: { onSaved?: () => void }) {
  const toast = useApp((state) => state.toast);
  const queryClient = useQueryClient();
  const [groups, setGroups] = useState<Record<LaborGroup, string[]>>(EMPTY);
  const [searches, setSearches] = useState<Record<LaborGroup, string>>({
    pick: "",
    check: "",
    receive: "",
    flexible: "",
  });
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [candSearch, setCandSearch] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);

  const { data, isLoading, error } = useQuery({
    queryKey: ["labor-groups"],
    queryFn: () => api<LaborGroupsData>("/api/labor/groups"),
  });

  useEffect(() => {
    if (!data) return;
    setGroups({
      pick: data.pick.map((item) => item.person),
      check: data.check.map((item) => item.person),
      receive: data.receive.map((item) => item.person),
      flexible: data.flexible.map((item) => item.person),
    });
    setLoaded(true);
  }, [data]);

  const canEdit = data?.can_edit === true;
  const groupOf = (person: string): LaborGroup | null =>
    GROUPS.find((item) => groups[item.key].indexOf(person) >= 0)?.key ?? null;

  const candidates = useMemo(() => {
    const keyword = candSearch.trim();
    const rows = data?.candidates || [];
    return rows.filter((item) => !keyword || item.person.indexOf(keyword) >= 0);
  }, [data, candSearch]);

  const moveTo = (person: string, group: LaborGroup | null) => {
    if (!canEdit) return;
    setGroups((prev) => {
      const next: Record<LaborGroup, string[]> = { ...prev };
      for (const item of GROUPS) {
        next[item.key] = prev[item.key].filter((p) => p !== person);
      }
      if (group) next[group] = [...next[group], person];
      return next;
    });
    setSelected((prev) => {
      const next = new Set(prev);
      next.delete(person);
      return next;
    });
  };

  const toggleSelect = (person: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(person)) next.delete(person);
      else next.add(person);
      return next;
    });
  };

  const batchAssign = (group: LaborGroup | null) => {
    if (!canEdit) return;
    if (!selected.size) {
      toast("请先勾选人员");
      return;
    }
    const people = [...selected];
    setGroups((prev) => {
      const next: Record<LaborGroup, string[]> = { ...prev };
      for (const item of GROUPS) {
        next[item.key] = prev[item.key].filter((p) => people.indexOf(p) < 0);
      }
      if (group) next[group] = [...next[group], ...people];
      return next;
    });
    setSelected(new Set());
  };

  const manualAdd = (group: LaborGroup, name: string) => {
    const person = name.trim();
    if (!person) {
      toast("请输入姓名");
      return;
    }
    if (groupOf(person) === group) {
      toast("该姓名已在此组");
      return;
    }
    moveTo(person, group);
  };

  const save = async () => {
    setBusy(true);
    try {
      await api<Record<string, number>>("/api/labor/groups", {
        method: "PUT",
        body: {
          pick: groups.pick,
          check: groups.check,
          receive: groups.receive,
          flexible: groups.flexible,
        },
      });
      toast("人员名单已保存", "ok");
      queryClient.invalidateQueries();
      setBusy(false);
      onSaved?.();
    } catch (err) {
      toast((err as Error).message, "err");
      setBusy(false);
    }
  };

  const reset = () => {
    if (!data) return;
    setGroups({
      pick: data.pick.map((item) => item.person),
      check: data.check.map((item) => item.person),
      receive: data.receive.map((item) => item.person),
      flexible: data.flexible.map((item) => item.person),
    });
    setSearches({ pick: "", check: "", receive: "", flexible: "" });
    setSelected(new Set());
  };

  const chips = (group: LaborGroup) => {
    const names = groups[group];
    const keyword = searches[group].trim();
    const filtered = names
      .filter((person) => !keyword || person.indexOf(keyword) >= 0)
      .sort((a, b) => a.localeCompare(b, "zh"));
    if (!filtered.length) {
      return (
        <div className="small muted" style={{ padding: "8px 0" }}>
          {names.length ? "没有匹配的姓名" : "还没有成员，可从下方候选人员加入，或手动添加"}
        </div>
      );
    }
    return filtered.map((person) => (
      <span className="member-chip" key={person}>
        {person}
        <button type="button" aria-label={`移出 ${person}`} disabled={!canEdit}
          onClick={() => moveTo(person, null)}>
          ×
        </button>
      </span>
    ));
  };

  return (
    <>
      <div className="toolbar" style={{ marginBottom: 10, justifyContent: "space-between" }}>
        <div className="small muted">人员分组 · 一人只能归一个组；改动后点「保存名单」生效</div>
        <div className="toolbar">
          <button className="btn" disabled={!loaded || busy} onClick={reset}>重置</button>
          <button className="btn btn-primary" disabled={!loaded || busy || !canEdit} onClick={save}>
            保存名单
          </button>
        </div>
      </div>
      {isLoading && <Loading text="加载人员名单" />}
      {error && <div className="widget-error">{(error as Error).message}</div>}
      {data && (
        <>
          <div className="small muted" style={{ marginBottom: 12, lineHeight: 1.8 }}>
            姓名按 WMS 的「拣货人 / 复核人 / 收货人 / 上架人」去空格后精确匹配；分组完全按这份名单，不按作业记录推断。
            同一人做了多种作业时，各作业量分别计入其所属组；名单外的作业不计入人工作业量。
            「机动组」用于临时支援或尚未固定分组的人员，其作业量同样计入对应作业列。
            {!canEdit && <><br /><b>没有「人效分组名单」权限，只能查看。</b></>}
          </div>
          <div className="group-cols four">
            {GROUPS.map((item) => (
              <div className="group-box" key={item.key}>
                <div className="group-box-head">
                  <div>
                    <b>{item.label}</b>{" "}
                    <span className={`badge ${item.key}`}>{groups[item.key].length} 人</span>
                  </div>
                </div>
                <input className="input" placeholder="搜索已加入的姓名" value={searches[item.key]}
                  onChange={(event) => setSearches({ ...searches, [item.key]: event.target.value })} />
                <div className="member-list">{chips(item.key)}</div>
                <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
                  <input className="input" id={`${item.key}-manual`} placeholder="手动添加姓名（如新人）" style={{ flex: 1 }}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        manualAdd(item.key, (event.target as HTMLInputElement).value);
                        (event.target as HTMLInputElement).value = "";
                      }
                    }} />
                  <button className="btn btn-sm" disabled={!canEdit}
                    onClick={() => {
                      const input = document.getElementById(`${item.key}-manual`) as HTMLInputElement | null;
                      if (!input) return;
                      manualAdd(item.key, input.value);
                      input.value = "";
                    }}>加入</button>
                </div>
              </div>
            ))}
          </div>

          <div className="panel" style={{ marginTop: 16 }}>
            <div className="panel-head">
              <div>
                <div className="panel-title">数据中出现的人员（含未入组）</div>
                <div className="panel-sub">勾选后可批量加入；一人只能归一个组，切换分组会自动移出原组</div>
              </div>
              <input className="input" style={{ width: 180 }} placeholder="搜索姓名"
                value={candSearch} onChange={(event) => setCandSearch(event.target.value)} />
            </div>
            <div className="panel-body flush">
              <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", padding: "8px 0" }}>
                <span className="small muted">已选 {selected.size} 人</span>
                {GROUPS.map((item) => (
                  <button key={item.key} className="btn btn-sm" disabled={!canEdit}
                    onClick={() => batchAssign(item.key)}>加入{item.label}</button>
                ))}
                <button className="btn btn-sm" disabled={!canEdit} onClick={() => batchAssign(null)}>移出名单</button>
              </div>
              <div className="table-wrap" style={{ maxHeight: 320 }}>
                <table className="tbl">
                  <thead>
                    <tr>
                      <th style={{ width: 30 }}></th>
                      <th>姓名</th>
                      <th className="num">拣货行</th>
                      <th className="num">复核行</th>
                      <th className="num">收货行</th>
                      <th className="num">上架行</th>
                      <th>最近作业</th>
                      <th>当前分组</th>
                      <th>切换分组</th>
                    </tr>
                  </thead>
                  <tbody>
                    {candidates.length === 0 && (
                      <tr><td colSpan={9} className="empty-cell">没有匹配的人员</td></tr>
                    )}
                    {candidates.map((item) => {
                      const group = groupOf(item.person);
                      return (
                        <tr key={item.person}>
                          <td>
                            <input type="checkbox" checked={selected.has(item.person)} disabled={!canEdit}
                              onChange={() => toggleSelect(item.person)} />
                          </td>
                          <td>
                            {item.person}
                            {item.dual && <> <span className="badge warn">拣+复</span></>}
                            {item.wave_person && <> <span className="badge">组波</span></>}
                          </td>
                          <td className="num">{num(item.pick_rows)}</td>
                          <td className="num">{num(item.check_rows)}</td>
                          <td className="num">{num(item.receive_rows)}</td>
                          <td className="num">{num(item.putaway_rows)}</td>
                          <td className="small muted">{item.last_work || "—"}</td>
                          <td>{groupBadge(group)}</td>
                          <td className="nowrap">
                            {GROUPS.map((entry) => (
                              <span key={entry.key}>
                                <button className={`btn btn-sm${group === entry.key ? " btn-primary" : ""}`}
                                  disabled={!canEdit} onClick={() => moveTo(item.person, entry.key)}>
                                  {entry.label}
                                </button>{" "}
                              </span>
                            ))}
                            {group && (
                              <button className="btn btn-sm" disabled={!canEdit}
                                onClick={() => moveTo(item.person, null)}>移出</button>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        </>
      )}
    </>
  );
}
