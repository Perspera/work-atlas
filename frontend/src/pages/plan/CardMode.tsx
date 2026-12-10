import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Empty, Loading, Modal, Seg } from "../../components/ui";
import { api } from "../../lib/api";
import { num } from "../../lib/format";
import { errText, shortTime } from "./shared";
import { derive, roundUpToPack, validate } from "./cardDerived";

const SORT_LABEL: Record<string, string> = {
  amount: "金额", qty: "数量", volume: "总体积",
};

/** 保留小数位的字段：金额 / 体积 / 单价 / 单位体积 / 箱数。其余取整，值才够窄。 */
const DECIMALS: Record<string, number> = {
  an_amount: 2, af_volume_total: 2, ak_price: 2, ae_volume: 2, ad_cartons: 1,
};

type Card = Record<string, any>;

export default function CardMode({
  runId,
  editable,
  onClose,
}: {
  runId: number;
  editable: boolean;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const inputRef = useRef<HTMLInputElement>(null);
  const [sort, setSort] = useState<string>("");
  const [index, setIndex] = useState(0);
  const [qty, setQty] = useState("");
  const [reason, setReason] = useState("");
  const [reasonMode, setReasonMode] = useState(false);
  const [configOpen, setConfigOpen] = useState(false);

  const prefs = useQuery({
    queryKey: ["plan", "card-prefs", runId],
    queryFn: () => api<any>("/api/plan/card-prefs", { query: { run_id: runId } }),
  });

  const cards = useQuery({
    queryKey: ["plan", "cards", runId, sort],
    queryFn: () => api<any>(`/api/plan/runs/${runId}/cards`, { query: { sort: sort || undefined } }),
  });

  // 遍历全部行：←→ 可以回到已处理过的行重新修改，Enter/M 之后跳到下一个未看的
  const rows: Card[] = cards.data?.rows ?? [];
  const unseenCount = useMemo(() => rows.filter((r) => !r.seen_at).length, [rows]);
  const current = rows[index] as Card | undefined;
  const decisionFields: string[] = prefs.data?.prefs?.decision_fields || [];
  const defaultReason: string = prefs.data?.default_reason || "常规微调";
  const reasons: string[] = prefs.data?.reasons || [];
  const fields: string[] = prefs.data?.prefs?.fields || [];
  const headers: Record<string, string> = prefs.data?.headers || {};
  const pool: string[] = prefs.data?.pool || [];
  const activeReason = reason || defaultReason;
  // 决策区已单独展示建议与最终，字段区不再重复
  const cardFields = useMemo(
    () => fields.filter((f) => f !== "aa_suggest" && f !== "ab_final"),
    [fields]
  );

  // 换行时清空输入框 —— 不用先删掉上一条的数字
  useEffect(() => {
    if (!current) return;
    setQty("");
    setReasonMode(false);
    inputRef.current?.focus();
  }, [current?.id]);

  const seenMutation = useMutation({
    mutationFn: (lineId: number) =>
      api(`/api/plan/runs/${runId}/seen`, {
        method: "POST",
        body: { line_ids: [lineId], seen: true },
      }),
    onSuccess: () => {
      setIndex(jumpNextUnseen(index));
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => window.alert(errText(error)),
  });

  const saveMutation = useMutation({
    mutationFn: async (payload: { lineId: number; qty: number | null }) => {
      if (payload.qty !== null) {
        await api(`/api/plan/lines/${payload.lineId}`, {
          method: "PUT",
          body: { qty: payload.qty, reason: activeReason },
        });
      }
      // 留空 = 保持原值，同样算已看
      await api(`/api/plan/runs/${runId}/seen`, {
        method: "POST",
        body: { line_ids: [payload.lineId], seen: true },
      });
    },
    onSuccess: () => {
      setIndex(jumpNextUnseen(index));
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => window.alert(errText(error)),
  });

  const prefsMutation = useMutation({
    mutationFn: (body: { fields: string[]; sort: string; decision_fields: string[] }) =>
      api<any>("/api/plan/card-prefs", { method: "PUT", body }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["plan", "card-prefs"] }),
  });

  const busy = saveMutation.isPending || seenMutation.isPending;
  const raw = qty.trim();
  const checks = current ? validate(current, qty) : [];
  const blocking = checks.some((c) => c.level === "error");
  const rounded = current ? roundUpToPack(current, qty) : null;
  const effective = raw === "" ? Number(current?.ab_final ?? 0) : Number(rounded ?? raw);
  const noPrice = current ? Number(current.ak_price || 0) <= 0 : false;
  // 决策区右侧附加字段的预览：改数量后箱数/金额/体积会跟着变
  const extraPreview = useMemo(() => {
    const out: Record<string, number | null> = {};
    if (!current) return out;
    const base = derive(current, Number(current.ab_final || 0));
    const next = Number.isFinite(effective) ? derive(current, effective) : null;
    const map: Record<string, [number, number | null]> = {
      ad_cartons: [base.cartons, next ? next.cartons : null],
      an_amount: [base.amount, next ? next.amount : null],
      af_volume_total: [base.volume, next ? next.volume : null],
    };
    for (const [k, v] of Object.entries(map)) out[k] = v[1];
    return out;
  }, [current, effective]);

  const go = (delta: number) =>
    setIndex((i) => Math.max(0, Math.min(rows.length - 1, i + delta)));

  // 保存/标记后跳到「当前位置之后第一个未看」，找不到再从头找；全看过就停在原地
  const jumpNextUnseen = (from: number) => {
    for (let i = from + 1; i < rows.length; i++) if (!rows[i].seen_at) return i;
    for (let i = 0; i < rows.length; i++) if (!rows[i].seen_at) return i;
    return from;
  };

  const commit = () => {
    if (!current || !editable || busy || blocking) return;
    saveMutation.mutate({ lineId: current.id, qty: raw === "" ? null : effective });
  };

  const onKeyDown = (event: React.KeyboardEvent) => {
    if (configOpen) return;
    const key = event.key;

    if (reasonMode) {
      if (/^[1-9]$/.test(key)) {
        const picked = reasons[Number(key) - 1];
        if (picked) setReason(picked);
        setReasonMode(false);
        event.preventDefault();
        return;
      }
      if (key === "0") { setReason(""); setReasonMode(false); event.preventDefault(); return; }
      if (key === "Escape" || key === "r" || key === "R" || key === "Enter") {
        setReasonMode(false);
        event.preventDefault();
        return;
      }
    }

    if (key === "Enter") { event.preventDefault(); commit(); return; }
    if (key === "ArrowRight") { event.preventDefault(); go(1); return; }
    if (key === "ArrowLeft") { event.preventDefault(); go(-1); return; }
    if (key === "r" || key === "R") { event.preventDefault(); setReasonMode(true); return; }
    if (key === "m" || key === "M") {
      event.preventDefault();
      if (!current || busy) return;
      seenMutation.mutate(current.id);
      return;
    }
    if (key === "Escape") { event.preventDefault(); onClose(); }
  };

  if (cards.isLoading || prefs.isLoading) return <Loading text="正在加载改量卡片" />;
  if (cards.error) return <Empty title="卡片加载失败" hint={errText(cards.error)} />;

  const seen = cards.data?.seen ?? 0;
  const total = cards.data?.total ?? 0;
  const batch = cards.data?.batch || {};

  return (
    <Modal xl title="卡片改量" onClose={onClose}>
      <div onKeyDown={onKeyDown}>
        <div className="plan-card-bar">
          <div className="plan-card-sum">
            <span className="item">
              <span className="k">本批合计</span>
              <span className="v">{num(batch.amount_wan, 2)}</span><span className="u">万元</span>
            </span>
            <span className="item">
              <span className="k">数量</span>
              <span className="v">{num(batch.final_qty)}</span><span className="u">件</span>
            </span>
            <span className="item">
              <span className="k">总体积</span>
              <span className="v">{num(batch.volume, 2)}</span><span className="u">m³</span>
            </span>
          </div>
          <span className="sp" />
          <span className="muted">
            未看 <strong>{num(unseenCount)}</strong> / 已看 {num(seen)}
          </span>
          <Seg<string>
            items={Object.entries(SORT_LABEL).map(([key, label]) => ({ key, label }))}
            value={sort || (cards.data?.sort ?? "amount")}
            onChange={(v) => { setSort(v); setIndex(0); }}
          />
          <span className="plan-card-nav">
            <button className="btn btn-sm" disabled={index <= 0} onClick={() => go(-1)} aria-label="上一条">←</button>
            <span className="idx">{index + 1} / {rows.length}</span>
            <button className="btn btn-sm" disabled={index >= rows.length - 1} onClick={() => go(1)} aria-label="下一条">→</button>
          </span>
          <button className="btn btn-sm" onClick={() => setConfigOpen(true)}>配置字段</button>
        </div>

        {!current ? (
          <Empty
            title="没有待处理的卡片"
            hint={total ? "有建议的行都已看过。可到明细表里调整筛选后再进卡片。" : "该批次没有有建议的行。"}
          />
        ) : (
          <>
            <div className="plan-card-head">
              <span className="code">{current.part_code}</span>
              <span className="name">{current.part_name || "—"}</span>
              <span className="wh">{current.warehouse || "—"}</span>
              {current.seen_at ? <span className="done">已处理</span> : null}
              {current.override_qty != null ? <span className="adjusted">已改量</span> : null}
            </div>

            <div className="plan-card-grid">
              {cardFields.map((f) => (
                <div className="f" key={f}>
                  <div className="l">{headers[f] || f}</div>
                  <div className="v">
                    {f === "override_at"
                      ? shortTime(current[f])
                      : num(current[f], DECIMALS[f] ?? 0)}
                  </div>
                </div>
              ))}
            </div>

            {rounded !== null ? (
              <div className="plan-warn" style={{ margin: "0 0 8px" }}>
                非整箱（每箱 {num(current.ac_pack)}）：将按 <strong>{num(rounded)}</strong> 件保存
              </div>
            ) : null}
            {noPrice ? (
              <div className="plan-warn" style={{ margin: "0 0 8px" }}>
                该编码缺批售价，金额按 0 计，金额影响不可比
              </div>
            ) : null}
            {checks.length ? (
              <ul className="plan-checks" style={{ margin: "0 0 8px" }}>
                {checks.map((c, i) => (
                  <li key={i} className={c.level === "error" ? "warn" : "ok"}>
                    <span className="plan-check-mark">{c.level === "error" ? "!" : "·"}</span>
                    <span>{c.text}</span>
                  </li>
                ))}
              </ul>
            ) : null}

            <div className="plan-card-decide">
              <div className="col">
                <div className="lblrow"><span className="lbl">{headers.aa_suggest || "建议调拨"}</span></div>
                <div className="valrow"><span className="big">{num(current.aa_suggest)}</span></div>
              </div>
              <span className="arrow">→</span>
              <div className="col">
                <div className="lblrow">
                  <span className="lbl">{headers.ab_final || "最终调拨"}</span>
                  <span className="cur">当前 {num(current.ab_final)}</span>
                </div>
                <div className="valrow">
                  <input
                    ref={inputRef}
                    className="input"
                    value={qty}
                    disabled={!editable}
                    placeholder="留空 = 保持原值"
                    onChange={(e) => setQty(e.target.value)}
                  />
                </div>
              </div>
              <div className="col">
                <div className="lblrow"><span className="lbl">偏离</span></div>
                <div className="valrow">
                  <span className={"pill " + (effective < Number(current.aa_suggest) ? "neg" : "pos")}>
                    {Number(current.aa_suggest) > 0
                      ? `${num(((effective - Number(current.aa_suggest)) / Number(current.aa_suggest)) * 100, 1)}%`
                      : "—"}
                  </span>
                </div>
              </div>
              {decisionFields.map((f) => {
                const cur = Number(current[f] || 0);
                const nxt = extraPreview[f];
                const changed = nxt !== null && Math.abs(nxt - cur) > 1e-9;
                return (
                  <div className="col" key={f}>
                    <div className="lblrow"><span className="lbl">{headers[f] || f}</span></div>
                    <div className="valrow">
                      <span className={"extra" + (changed ? " changed" : "")}>
                        {changed
                          ? `${num(cur, DECIMALS[f] ?? 0)} → ${num(nxt as number, DECIMALS[f] ?? 0)}`
                          : num(cur, DECIMALS[f] ?? 0)}
                      </span>
                    </div>
                  </div>
                );
              })}
              <span className="sp" />
            </div>

            <div className="plan-card-foot">
              <div className="reason">
                <span className="k">原因</span>
                <b>{activeReason}</b>
                {reasonMode ? (
                  <span className="plan-warn">
                    按数字键：{reasons.slice(0, 9).map((r, i) => `${i + 1} ${r}`).join(" · ")}（0 = 默认）
                  </span>
                ) : (
                  <span className="k">按 R 后用数字键切换</span>
                )}
              </div>
              <span className="sp" />
              <span className="keys">
                <kbd>Enter</kbd> 保存并下一条（留空 = 保持原值并标记已看）· <kbd>←</kbd><kbd>→</kbd> 切换 ·{" "}
                <kbd>R</kbd> 选原因 · <kbd>M</kbd> 只标记已看 · <kbd>Esc</kbd> 退出
                {editable ? "" : "　（本批次当前状态不可改量，仅可浏览）"}
              </span>
            </div>
          </>
        )}
      </div>

      {configOpen ? (
        <CardFieldConfig
          pool={pool}
          headers={headers}
          selected={fields}
          decision={decisionFields}
          sort={sort || (cards.data?.sort ?? "amount")}
          onClose={() => setConfigOpen(false)}
          onSave={(nextFields, nextSort, nextDecision) => {
            prefsMutation.mutate({
              fields: nextFields,
              sort: nextSort,
              decision_fields: nextDecision,
            });
            setSort(nextSort);
            setConfigOpen(false);
          }}
        />
      ) : null}
    </Modal>
  );
}

function CardFieldConfig({
  pool,
  headers,
  selected,
  decision,
  sort,
  onClose,
  onSave,
}: {
  pool: string[];
  headers: Record<string, string>;
  selected: string[];
  decision: string[];
  sort: string;
  onClose: () => void;
  onSave: (fields: string[], sort: string, decision: string[]) => void;
}) {
  const [picked, setPicked] = useState<string[]>(selected);
  const [pickedDecision, setPickedDecision] = useState<string[]>(decision);
  const [nextSort, setNextSort] = useState(sort);
  const rest = pool.filter((f) => !picked.includes(f));
  const toggleDecision = (f: string) =>
    setPickedDecision((prev) => (prev.includes(f) ? prev.filter((x) => x !== f) : [...prev, f]));

  const move = (field: string, delta: number) => {
    setPicked((prev) => {
      const i = prev.indexOf(field);
      const j = i + delta;
      if (i < 0 || j < 0 || j >= prev.length) return prev;
      const next = [...prev];
      [next[i], next[j]] = [next[j], next[i]];
      return next;
    });
  };
  const toggle = (field: string) =>
    setPicked((prev) => (prev.includes(field) ? prev.filter((x) => x !== field) : [...prev, field]));

  return (
    <Modal title="配置卡片字段" onClose={onClose}>
      <div className="muted" style={{ fontSize: 12, marginBottom: 8 }}>
        字段名与明细表「全列视图」一致。左边调卡片上的显示顺序，右边增删。
        备件编码 / 名称 / 仓固定在最前。
      </div>
      <div className="plan-card-cfg">
        <div>
          <div className="plan-package-sub">卡片上的显示顺序（{picked.length}）</div>
          <ul className="plan-card-order">
            {picked.map((f, i) => (
              <li key={f}>
                <span className="n">{i + 1}</span>
                <span className="t">{headers[f] || f}</span>
                <button className="up" disabled={i === 0} onClick={() => move(f, -1)}>↑</button>
                <button className="dn" disabled={i === picked.length - 1} onClick={() => move(f, 1)}>↓</button>
                <button className="rm" onClick={() => toggle(f)}>×</button>
              </li>
            ))}
          </ul>
        </div>
        <div>
          <div className="plan-package-sub">可添加（{rest.length}）</div>
          <div className="plan-card-add">
            {rest.map((f) => (
              <button key={f} className="btn btn-sm" onClick={() => toggle(f)}>
                + {headers[f] || f}
              </button>
            ))}
          </div>
        </div>
      </div>
      <div style={{ marginTop: 14 }}>
        <div className="plan-package-sub">
          决策区右侧的附加字段（{pickedDecision.length}）
        </div>
        <div className="muted" style={{ fontSize: 12, marginBottom: 6 }}>
          显示在「偏离」右边，改数量时箱数/金额/体积会跟着预览。可以全不选。
        </div>
        <div className="plan-card-add">
          {pool.map((f) => (
            <button
              key={f}
              className={"btn btn-sm" + (pickedDecision.includes(f) ? " btn-primary" : "")}
              onClick={() => toggleDecision(f)}
            >
              {pickedDecision.includes(f) ? "✓ " : "+ "}{headers[f] || f}
            </button>
          ))}
        </div>
      </div>
      <div style={{ marginTop: 14 }}>
        <span className="muted">默认排序</span>
        <select className="input" value={nextSort} onChange={(e) => setNextSort(e.target.value)}>
          {Object.entries(SORT_LABEL).map(([k, v]) => (
            <option key={k} value={k}>{v}</option>
          ))}
        </select>
      </div>
      <div style={{ display: "flex", gap: 8, justifyContent: "flex-end", marginTop: 12 }}>
        <button className="btn" onClick={onClose}>取消</button>
        <button
          className="btn btn-primary"
          onClick={() => onSave(picked, nextSort, pickedDecision)}
        >
          保存
        </button>
      </div>
    </Modal>
  );
}
