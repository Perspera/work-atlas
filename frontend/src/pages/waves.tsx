import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";

import { api, ApiError } from "../lib/api";
import { num, pct } from "../lib/format";
import { useBizDate } from "../lib/hooks";
import { hasPerm, useApp } from "../lib/store";
import { useVirtualRows } from "../lib/virtual";
import { Badge, Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel } from "../components/ui";

interface WaveRow {
  id: number;
  wave_no: string;
  note: string | null;
  carrier_override: string | null;
  updated_at: string;
  groups: number;
  lines: number;
  amount: number | null;
  rate: number;
  done: boolean;
  pending: boolean;
  excluded_all: boolean;
}

interface CandidateRow {
  wave_no: string;
  groups: number;
  lines: number;
  amount: number | null;
  order_date: string;
  wave_time: string;
  note: string;
}

function Progress({ rate }: { rate: number }) {
  const color = rate >= 0.999 ? "#0b8a63" : rate >= 0.6 ? "#1d5fbf" : "#b45309";
  return (
    <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
      <div style={{ flex: 1, minWidth: 60, height: 6, background: "#eef1f6", borderRadius: 4 }}>
        <div style={{ width: `${Math.min(100, rate * 100)}%`, height: "100%", borderRadius: 4, background: color }} />
      </div>
      <span className="small muted">{pct(rate)}</span>
    </div>
  );
}

export default function WavesPage() {
  const date = useBizDate();
  const me = useApp((state) => state.me);
  const toast = useApp((state) => state.toast);
  const navigate = useNavigate();
  const canCreate = hasPerm(me, "action.waves.create");
  const canUpdate = hasPerm(me, "action.waves.update");
  const canDelete = hasPerm(me, "action.waves.delete");

  const [addOpen, setAddOpen] = useState(false);
  const [text, setText] = useState("");
  const [editing, setEditing] = useState<WaveRow | null>(null);
  const [conflict, setConflict] = useState<string | null>(null);
  const [editNote, setEditNote] = useState("");
  const [editCarrier, setEditCarrier] = useState("");
  const [showCandidates, setShowCandidates] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [candidateNotes, setCandidateNotes] = useState<Record<string, string>>({});

  const waves = useQuery({
    queryKey: ["waves", date],
    queryFn: () => api<{ rows: WaveRow[] }>("/api/waves", { query: { date } }),
    enabled: Boolean(date),
  });

  const candidates = useQuery({
    queryKey: ["wave-candidates", date],
    queryFn: () => api<{ rows: CandidateRow[] }>("/api/waves/candidates", { query: { date } }),
    enabled: Boolean(date) && showCandidates,
  });
  const virtual = useVirtualRows(waves.data?.rows.length ?? 0);

  const register = async (payload: string | string[], notes?: Record<string, string>) => {
    try {
      const body: { date: string; waves: string | string[]; notes?: Record<string, string> } = {
        date,
        waves: payload,
      };
      if (notes && Object.keys(notes).length) body.notes = notes;
      const result = await api<{ added: string[]; skipped: { wave_no: string; reason: string }[]; pending: string[] }>(
        "/api/waves",
        { method: "POST", body },
      );
      let message = `已登记 ${result.added.length} 个波次`;
      if (result.pending.length) message += `（其中 ${result.pending.length} 个待数据）`;
      if (result.skipped.length) message += `，跳过 ${result.skipped.length} 个`;
      toast(message, "ok");
      setAddOpen(false);
      setText("");
      setSelected([]);
      if (result.added.length) {
        setCandidateNotes((prev) => {
          const next = { ...prev };
          result.added.forEach((wave) => delete next[wave]);
          return next;
        });
      }
      void waves.refetch();
      void candidates.refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  const saveCandidateNote = async (waveNo: string, value: string) => {
    try {
      await api(`/api/waves/candidates/${encodeURIComponent(waveNo)}`, {
        method: "PUT",
        body: { note: value.trim() || null },
      });
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  const remove = async (row: WaveRow) => {
    if (!window.confirm("删除后该波次不再计入当天单量与进度（可在审计里追溯）。确定删除？")) return;
    try {
      await api(`/api/waves/${row.id}`, { method: "DELETE" });
      toast("已删除", "ok");
      void waves.refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  const saveEdit = async () => {
    if (!editing) return;
    try {
      await api(`/api/waves/${editing.id}`, {
        method: "PUT",
        body: {
          note: editNote.trim() || null,
          // 留空必须发 null：后端存空串会顶掉经销商线路映射，导致订单组承运商显示「未映射」
          carrier_override: editCarrier.trim() || null,
          expected_updated_at: editing.updated_at,
        },
      });
      toast("已保存", "ok");
      setConflict(null);
      setEditing(null);
      void waves.refetch();
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        // 乐观锁冲突：后端提示「该波次刚被别人修改，请刷新后再试」。
        // 保留编辑内容不关闭 Modal，刷新列表拿到最新 updated_at，提示用户确认后重试。
        setConflict(error.message);
        void waves.refetch();
        toast("该波次刚被别人修改，列表已刷新；请确认内容后重新保存", "warn");
      } else {
        toast((error as Error).message, "err");
      }
    }
  };

  const retryEdit = async () => {
    if (!editing) return;
    const latest = waves.data?.rows.find((row) => row.id === editing.id);
    if (latest) {
      setEditing({ ...editing, updated_at: latest.updated_at });
      setConflict(null);
      toast("已取到最新数据，请重新保存", "ok");
    } else {
      toast("列表刷新中，请稍后再试", "warn");
    }
  };

  const waveLines = waves.data ? waves.data.rows.reduce((sum, row) => sum + row.lines, 0) : 0;
  const waveAmount = waves.data
    ? waves.data.rows.reduce((sum, row) => sum + (row.amount || 0), 0)
    : 0;
  const pendingCount = waves.data ? waves.data.rows.filter((row) => row.pending).length : 0;
  const candidateCount = candidates.data
    ? candidates.data.rows.filter((row) => row.order_date === date).length
    : null;

  return (
    <>
      <PageHead
        title="波次登记"
        sub={`业务日期 ${date}`}
      >
        {canCreate && <button className="btn btn-primary" onClick={() => setAddOpen(true)}>新增波次</button>}
        <button className="btn" onClick={() => void waves.refetch()}>刷新</button>
      </PageHead>

      {waves.data && (
        <KpiBand cols={4}>
          <Kpi label="已登记波次" value={num(waves.data.rows.length)} unit="个"
            sub={`业务日 ${date}`} />
          <Kpi label="合计行数" value={num(waveLines)} unit="行"
            sub={`待数据 ${num(pendingCount)} 个波次`} />
          <Kpi label="合计金额" value={num(waveAmount, 2)} unit="万元" sub="含税" />
          <Kpi label="待组波" value={candidateCount === null ? "—" : num(candidateCount)} unit={candidateCount === null ? undefined : "个"}
            sub={
              candidateCount === null
                ? "点「显示候选波次」加载"
                : candidateCount > 0
                  ? "点「显示候选波次」登记"
                  : "当天全部已组波"
            } />
        </KpiBand>
      )}

      {canCreate && (
        <div className="panel" style={{ marginBottom: 14 }}>
          <div className="panel-head">
            <button className="btn btn-sm" onClick={() => setShowCandidates((open) => !open)}>
              {showCandidates ? "收起候选波次" : "显示候选波次"}
            </button>
            <div className="panel-sub">
              {showCandidates && candidates.data ? `候选 ${candidates.data.rows.length} 个` : ""}
            </div>
          </div>
          {showCandidates && (
            <div className="panel-body flush">
              {candidates.isLoading && <Loading text="加载候选波次" />}
              {candidates.data && candidates.data.rows.length === 0 && <Empty text="没有未登记的波次" />}
              {candidates.data && candidates.data.rows.length > 0 && (
                <>
                  <div className="table-wrap" style={{ maxHeight: 320 }}>
                    <table className="tbl">
                      <thead>
                        <tr>
                          <th style={{ width: 40 }} />
                          <th>波次号</th>
                          <th className="num">订单组</th>
                          <th className="num">行数</th>
                          <th className="num">金额(万)</th>
                          <th>订单日期</th>
                          <th>波次时间</th>
                          <th style={{ width: 180 }}>备注</th>
                        </tr>
                      </thead>
                      <tbody>
                        {candidates.data.rows.map((row) => (
                          <tr key={row.wave_no}>
                            <td>
                              <input
                                type="checkbox"
                                checked={selected.includes(row.wave_no)}
                                onChange={(event) =>
                                  setSelected(
                                    event.target.checked
                                      ? [...selected, row.wave_no]
                                      : selected.filter((item) => item !== row.wave_no),
                                  )
                                }
                              />
                            </td>
                            <td>{row.wave_no}</td>
                            <td className="num">{row.groups}</td>
                            <td className="num">{row.lines}</td>
                            <td className="num">{row.amount === null ? "-" : num(row.amount, 2)}</td>
                            <td>{row.order_date || ""}</td>
                            <td>{row.wave_time || ""}</td>
                            <td>
                              <input
                                className="input"
                                style={{ height: 28, minWidth: 140 }}
                                placeholder="备注"
                                value={candidateNotes[row.wave_no] ?? row.note ?? ""}
                                onChange={(event) =>
                                  setCandidateNotes((prev) => ({ ...prev, [row.wave_no]: event.target.value }))
                                }
                                onBlur={(event) => void saveCandidateNote(row.wave_no, event.target.value)}
                              />
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  <div className="pager">
                    <button
                      className="btn btn-sm"
                      disabled={selected.length === 0}
                      onClick={() => {
                        const notes: Record<string, string> = {};
                        selected.forEach((wave) => {
                          const value = (candidateNotes[wave] ?? "").trim();
                          if (value) notes[wave] = value;
                        });
                        void register(selected, notes);
                      }}
                    >
                      登记所选（{selected.length}）
                    </button>
                  </div>
                </>
              )}
            </div>
          )}
        </div>
      )}



      <Panel
        title="已登记波次"
        sub={
          waves.data
            ? `共 ${waves.data.rows.length} 个波次（待数据 ${waves.data.rows.filter((row) => row.pending).length} 个）· ${num(
                waves.data.rows.reduce((sum, row) => sum + row.lines, 0),
              )} 行`
            : undefined
        }
        flush
      >
        {waves.isLoading && <Loading />}
        {waves.error && <Empty text={(waves.error as Error).message} />}
        {waves.data && (
          <div className="table-wrap" ref={virtual.ref}>
            <table className="tbl">
              <thead>
                <tr>
                  <th>波次号</th>
                  <th className="num">订单组</th>
                  <th className="num">行数</th>
                  <th className="num">金额(万)</th>
                  <th>出库进度</th>
                  <th>备注</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {waves.data.rows.length === 0 && (
                  <tr>
                    <td colSpan={7} className="empty-cell"><Empty text="当天还没有登记波次" /></td>
                  </tr>
                )}
                {virtual.topPad > 0 && (
                  <tr aria-hidden="true">
                    <td colSpan={7} style={{ height: virtual.topPad, padding: 0, border: 0 }} />
                  </tr>
                )}
                {waves.data.rows.slice(virtual.start, virtual.end).map((row) => (
                  <tr key={row.id}>
                    <td>
                      {row.wave_no}
                      {row.pending && <> <Badge kind="warn">待数据</Badge></>}
                      {row.excluded_all && <> <Badge>已全部移出</Badge></>}
                    </td>
                    <td className="num">{row.groups}</td>
                    <td className="num">{row.lines}</td>
                    <td className="num">{row.amount === null ? "-" : num(row.amount, 2)}</td>
                    <td><Progress rate={row.rate} /></td>
                    <td className="note-strong">{row.note || ""}</td>
                    <td className="nowrap">
                      <button className="btn btn-sm btn-ghost" onClick={() => navigate(`/orders?wave=${encodeURIComponent(row.wave_no)}`)}>
                        订单组
                      </button>
                      {canUpdate && (
                        <button
                          className="btn btn-sm btn-ghost"
                          onClick={() => {
                            setConflict(null);
                            setEditing(row);
                            setEditNote(row.note || "");
                            setEditCarrier(row.carrier_override || "");
                          }}
                        >
                          编辑
                        </button>
                      )}
                      {canDelete && (
                        <button className="btn btn-sm btn-danger" onClick={() => void remove(row)}>删除</button>
                      )}
                    </td>
                  </tr>
                ))}
                {virtual.bottomPad > 0 && (
                  <tr aria-hidden="true">
                    <td colSpan={7} style={{ height: virtual.bottomPad, padding: 0, border: 0 }} />
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {addOpen && (
        <Modal
          title={`新增波次登记 · ${date}`}
          onClose={() => setAddOpen(false)}
          footer={
            <>
              <button className="btn" onClick={() => setAddOpen(false)}>取消</button>
              <button className="btn btn-primary" disabled={!text.trim()} onClick={() => void register(text)}>
                登记
              </button>
            </>
          }
        >
          <div className="field">
            <label>波次号（可多条：换行、逗号或空格分隔）</label>
            <textarea className="input" rows={5} placeholder={"WAVE1090522088\nWAVE1090522090"}
              value={text} onChange={(event) => setText(event.target.value)} />
          </div>
          <div className="small muted">将登记到业务日 {date}。也可以先「显示候选波次」勾选后一键登记。</div>
        </Modal>
      )}

      {editing && (
        <Modal
          title={`编辑波次 ${editing.wave_no}`}
          onClose={() => { setConflict(null); setEditing(null); }}
          footer={
            <>
              <button className="btn" onClick={() => { setConflict(null); setEditing(null); }}>取消</button>
              {conflict && <button className="btn" onClick={() => void retryEdit()}>刷新重试</button>}
              <button className="btn btn-primary" onClick={saveEdit}>保存</button>
            </>
          }
        >
          <div className="field">
            <label>备注</label>
            <input className="input" value={editNote} onChange={(event) => setEditNote(event.target.value)} />
          </div>
          <div className="field">
            <label>指派承运商（覆盖线路映射，留空则按经销商映射）</label>
            <input className="input" placeholder="如：民生物流 / 顺丰速运" value={editCarrier}
              onChange={(event) => setEditCarrier(event.target.value)} />
          </div>
          {conflict && (
            <div className="small" style={{ color: "#c92a2a", marginTop: 4 }}>
              冲突：{conflict}。编辑内容已保留，请点击「刷新重试」取回最新数据后再保存。
            </div>
          )}
        </Modal>
      )}
    </>
  );
}
