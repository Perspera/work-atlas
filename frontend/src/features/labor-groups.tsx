import { useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { useApp } from "../lib/store";
import { Loading, Modal } from "../components/ui";
import type { LaborGroupsData } from "../lib/types";

function groupBadge(group: "pick" | "check" | null) {
  if (group === "pick") return <span className="badge pick">拣货组</span>;
  if (group === "check") return <span className="badge check">复核组</span>;
  return <span className="badge">未加入</span>;
}

export function LaborGroupsDialog({ onClose }: { onClose: () => void }) {
  const toast = useApp((state) => state.toast);
  const queryClient = useQueryClient();
  const [pick, setPick] = useState<string[]>([]);
  const [check, setCheck] = useState<string[]>([]);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [pickSearch, setPickSearch] = useState("");
  const [checkSearch, setCheckSearch] = useState("");
  const [candSearch, setCandSearch] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);

  const { data, isLoading, error } = useQuery({
    queryKey: ["labor-groups"],
    queryFn: () => api<LaborGroupsData>("/api/labor/groups"),
  });

  useEffect(() => {
    if (!data) return;
    setPick(data.pick.map((item) => item.person));
    setCheck(data.check.map((item) => item.person));
    setLoaded(true);
  }, [data]);

  const canEdit = data?.can_edit === true;
  const groupOf = (person: string): "pick" | "check" | null =>
    pick.indexOf(person) >= 0 ? "pick" : check.indexOf(person) >= 0 ? "check" : null;

  const candidates = useMemo(() => {
    const keyword = candSearch.trim();
    const rows = data?.candidates || [];
    return rows.filter((item) => !keyword || item.person.indexOf(keyword) >= 0);
  }, [data, candSearch]);

  const moveTo = (person: string, group: "pick" | "check" | null) => {
    if (!canEdit) return;
    setPick((prev) => (group === "pick" ? [...prev.filter((p) => p !== person), person] : prev.filter((p) => p !== person)));
    setCheck((prev) => (group === "check" ? [...prev.filter((p) => p !== person), person] : prev.filter((p) => p !== person)));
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

  const batchAssign = (group: "pick" | "check" | null) => {
    if (!canEdit) return;
    if (!selected.size) {
      toast("请先勾选人员");
      return;
    }
    for (const person of selected) {
      setPick((prev) => (group === "pick" ? [...prev.filter((p) => p !== person), person] : prev.filter((p) => p !== person)));
      setCheck((prev) => (group === "check" ? [...prev.filter((p) => p !== person), person] : prev.filter((p) => p !== person)));
    }
    setSelected(new Set());
  };

  const manualAdd = (group: "pick" | "check", name: string) => {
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
      await api<{ pick: number; check: number }>("/api/labor/groups", {
        method: "PUT",
        body: { pick, check },
      });
      toast("人员名单已保存", "ok");
      queryClient.invalidateQueries();
      onClose();
    } catch (err) {
      toast((err as Error).message, "err");
      setBusy(false);
    }
  };

  const chips = (names: string[], keyword: string) => {
    const filtered = names.filter((person) => !keyword.trim() || person.indexOf(keyword.trim()) >= 0).sort((a, b) => a.localeCompare(b, "zh"));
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
    <Modal
      title="人员分组 · 一人只能归一个组"
      wide
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={!loaded || busy || !canEdit} onClick={save}>
            保存名单
          </button>
        </>
      }
    >
      {isLoading && <Loading text="加载人员名单" />}
      {error && <div className="widget-error">{(error as Error).message}</div>}
      {data && (
        <>
          <div className="small muted" style={{ marginBottom: 12, lineHeight: 1.8 }}>
            姓名按 WMS 的「拣货人 / 复核人」去空格后精确匹配；分组完全按这份名单，不按作业记录推断。
            同一人既有拣货又有复核时，两种作业都会计入其所属组；名单外的作业不计入人工作业量。
            {!canEdit && <><br /><b>没有「人效分组名单」权限，只能查看。</b></>}
          </div>
          <div className="group-cols">
            <div className="group-box">
              <div className="group-box-head">
                <div><b>拣货组</b> <span className="badge pick">{pick.length} 人</span></div>
              </div>
              <input className="input" placeholder="搜索已加入的姓名" value={pickSearch}
                onChange={(event) => setPickSearch(event.target.value)} />
              <div className="member-list">{chips(pick, pickSearch)}</div>
              <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
                <input className="input" id="pick-manual" placeholder="手动添加姓名（如新人）" style={{ flex: 1 }}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      manualAdd("pick", (event.target as HTMLInputElement).value);
                      (event.target as HTMLInputElement).value = "";
                    }
                  }} />
                <button className="btn btn-sm" disabled={!canEdit}
                  onClick={() => {
                    const input = document.getElementById("pick-manual") as HTMLInputElement | null;
                    if (!input) return;
                    manualAdd("pick", input.value);
                    input.value = "";
                  }}>加入</button>
              </div>
            </div>
            <div className="group-box">
              <div className="group-box-head">
                <div><b>复核组</b> <span className="badge check">{check.length} 人</span></div>
              </div>
              <input className="input" placeholder="搜索已加入的姓名" value={checkSearch}
                onChange={(event) => setCheckSearch(event.target.value)} />
              <div className="member-list">{chips(check, checkSearch)}</div>
              <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
                <input className="input" id="check-manual" placeholder="手动添加姓名（如新人）" style={{ flex: 1 }}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      manualAdd("check", (event.target as HTMLInputElement).value);
                      (event.target as HTMLInputElement).value = "";
                    }
                  }} />
                <button className="btn btn-sm" disabled={!canEdit}
                  onClick={() => {
                    const input = document.getElementById("check-manual") as HTMLInputElement | null;
                    if (!input) return;
                    manualAdd("check", input.value);
                    input.value = "";
                  }}>加入</button>
              </div>
            </div>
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
                <button className="btn btn-sm" disabled={!canEdit} onClick={() => batchAssign("pick")}>加入拣货组</button>
                <button className="btn btn-sm" disabled={!canEdit} onClick={() => batchAssign("check")}>加入复核组</button>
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
                      <th>最近作业</th>
                      <th>当前分组</th>
                      <th>切换分组</th>
                    </tr>
                  </thead>
                  <tbody>
                    {candidates.length === 0 && (
                      <tr><td colSpan={7} className="empty-cell">没有匹配的人员</td></tr>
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
                          <td className="small muted">{item.last_work || "—"}</td>
                          <td>{groupBadge(group)}</td>
                          <td className="nowrap">
                            <button className={`btn btn-sm${group === "pick" ? " btn-primary" : ""}`}
                              disabled={!canEdit} onClick={() => moveTo(item.person, "pick")}>拣货组</button>{" "}
                            <button className={`btn btn-sm${group === "check" ? " btn-primary" : ""}`}
                              disabled={!canEdit} onClick={() => moveTo(item.person, "check")}>复核组</button>{" "}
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
    </Modal>
  );
}
