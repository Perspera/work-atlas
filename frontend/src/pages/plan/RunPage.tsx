import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, NavLink, useLocation, useNavigate, useParams } from "react-router-dom";

import { Badge, Empty, Kpi, KpiBand, Loading, Modal, Panel, Seg } from "../../components/ui";
import { api, download } from "../../lib/api";
import { money, num } from "../../lib/format";
import { hasPerm, useApp } from "../../lib/store";
import { errText, statusBadge } from "./shared";

type Section = "lines" | "quality" | "overrides" | "review";

const QUALITY_HINT: Record<string, string> = {
  missing_master: "补“仓储备件主数据”，确认零件编码存在。",
  missing_price: "补“销售价格表”，确认零件有批售价、销售状态不是“是”。",
  negative_stock: "核对“供应链库存”，可用数不能为负。",
  no_transfer: "已在不做调拨清单中，确认是否符合本次计划。",
  current_capped: "当月折算已封顶，核对订单池是否异常放量。",
  old_code_missing: "补“替换件管理”，确认替代前编码存在。",
};

const MODE_LABEL: Record<string, string> = {
  blend_current: "六月加权 + 当月折算（默认）",
  complete_months: "只看完整月份（6-11月）",
  current_scaled: "当月按天数折算为整月",
  current_raw: "当月原始数",
};

export default function RunPage({ section }: { section: Section }) {
  const { runId } = useParams();
  const id = Number(runId);
  const location = useLocation();
  const navigate = useNavigate();
  const defaulted = useRef(false);
  const base = `${location.pathname.startsWith("/plan/v2") ? "/plan/v2" : "/plan"}/runs/${id}`;
  const me = useApp((state) => state.me);
  const toast = useApp((state) => state.toast);
  const queryClient = useQueryClient();

  const run = useQuery({
    queryKey: ["plan", "run", id],
    queryFn: () => api<any>(`/api/plan/runs/${id}`),
    enabled: Number.isFinite(id) && id > 0,
    refetchInterval: (query) => (query.state.data?.status === "computing" ? 2000 : false),
  });

  // 审核角色从批次列表进入待审批次时，默认落到“审核记录”。
  useEffect(() => {
    if (defaulted.current || !run.data) return;
    if (section !== "lines" || run.data.status !== "reviewing") return;
    if (!hasPerm(me, "action.plan.review")) return;
    defaulted.current = true;
    navigate(`${base}/review`, { replace: true });
  }, [base, me, navigate, run.data, section]);

  const action = useMutation({    mutationFn: (input: { path: string; body?: any; message?: string }) =>
      api<any>(input.path, { method: "POST", body: input.body }),
    onSuccess: (_data, input) => {
      toast(input.message || "操作完成");
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });

  if (!Number.isFinite(id) || id <= 0) return <Empty title="计划不存在" />;
  if (run.isLoading) return <Loading text="正在加载计划详情" />;
  if (run.error) return <Empty title="计划详情加载失败" hint={errText(run.error)} />;
  if (!run.data) return <Empty title="计划不存在" hint="可能已被删除或归档。" />;

  const data = run.data;
  const summary = data.summary || {};
  const counts = data.counts || {};
  const quality = data.quality || [];
  const status = String(data.status || "");
  const busy = action.isPending;
  const canEdit = hasPerm(me, "action.plan.override") && status === "ready";
  const canSubmit = hasPerm(me, "action.plan.review") && status === "ready";
  const canRun = hasPerm(me, "action.plan.run");
  const canReview = hasPerm(me, "action.plan.review");
  const canPublish = hasPerm(me, "action.plan.publish");
  const weight = Number(summary.current_weight ?? 0);
  const observed = summary.observed_days ?? 0;
  const days = summary.days_in_month ?? 0;

  const doAction = (path: string, message: string, body?: any) =>
    action.mutate({ path, body, message });

  const compute = () => {
    if (status !== "draft" && !window.confirm("重新计算会覆盖当前建议量（人工调整会保留），确定继续？")) {
      return;
    }
    doAction(`/api/plan/runs/${id}/compute`, "已开始计算，请稍候");
  };
  const submit = () => doAction(`/api/plan/runs/${id}/submit-review`, "已提交审核");
  const approve = () => doAction(`/api/plan/runs/${id}/approve`, "审核已通过");
  const reject = () => {
    const reason = window.prompt("请输入驳回原因");
    if (!reason || !reason.trim()) return;
    doAction(`/api/plan/runs/${id}/reject`, "已驳回", { reason: reason.trim() });
  };
  const publish = () => {
    if (!window.confirm("发布后计划将锁定，确定发布？")) return;
    doAction(`/api/plan/runs/${id}/publish`, "计划已发布");
  };
  const archive = () => {
    if (!window.confirm("确定归档该计划？")) return;
    doAction(`/api/plan/runs/${id}/archive`, "计划已归档");
  };

  return (
    <>
      <div className="plan-crumb">
        <Link to={data.plan_version === "v2.0" ? "/plan/v2/runs" : "/plan"}>
          计划批次
        </Link>
        <span>/</span>
        <strong>
          {data.period} {data.warehouse}
        </strong>
        {statusBadge(status)}
        <Badge kind={data.plan_version === "v2.0" ? "warn" : data.plan_version === "v1.5" ? "ok" : ""}>
          {data.plan_version || "v1.0"}
        </Badge>
      </div>

      <div className="plan-run-head">
        <div>
          <h2 className="plan-run-title">
            {data.period} {data.warehouse}
          </h2>
          <div className="muted">
            版本 {data.plan_version || "v1.0"} · 公式 {summary.formula_version || data.formula_version || "—"} · 源文件{" "}
            {(data.sources || []).length} 个
          </div>
        </div>
        <div className="plan-actions">
          {canRun && status !== "computing" && ["draft", "ready", "failed"].includes(status) && (
            <button className="btn btn-primary" disabled={busy} onClick={compute}>
              {status === "draft" ? "开始计算" : "重新计算"}
            </button>
          )}
          {canSubmit && (
            <button className="btn" disabled={busy} onClick={submit}>
              提交审核
            </button>
          )}
          {canReview && status === "reviewing" && (
            <>
              <button className="btn btn-primary" disabled={busy} onClick={approve}>
                通过
              </button>
              <button className="btn" disabled={busy} onClick={reject}>
                驳回
              </button>
            </>
          )}
          {canPublish && status === "approved" && (
            <button className="btn btn-primary" disabled={busy} onClick={publish}>
              发布
            </button>
          )}
          {canPublish && status === "published" && (
            <button className="btn" disabled={busy} onClick={archive}>
              归档
            </button>
          )}
          {status !== "computing" && (
            <button className="btn" onClick={() => download(`/api/plan/runs/${id}/export`)}>
              导出 xlsx
            </button>
          )}
        </div>
      </div>

      <KpiBand cols={5}>
        <Kpi label="建议零件" value={num(counts.suggest_parts)} unit="个" />
        <Kpi label="建议数量" value={num(counts.suggest_qty)} unit="件" />
        <Kpi label="总体积" value={num(counts.suggest_volume, 2)} unit="m³" />
        <Kpi label="金额" value={money(counts.amount_wan)} />
        <Kpi label="人工调整" value={num(counts.overrides)} unit="行" />
      </KpiBand>

      {status === "computing" && (
        <div className="plan-progress">
          <div className="plan-progress-bar" style={{ width: `${Number(data.progress || 0)}%` }} />
          <span>{data.progress_message || "正在计算…"}</span>
        </div>
      )}
      {status === "failed" && (
        <div className="plan-error">计算失败：{data.error || data.progress_message || "请查看服务日志后重试"}</div>
      )}
      {status === "ready" && data.reject_reason && (
        <div className="plan-warn">
          <strong>上次驳回：</strong>
          {data.reject_reason}
          {data.reject_code ? `（${data.reject_code}）` : ""}
          {data.reviewed_by_name ? ` · ${data.reviewed_by_name}` : ""}
          {data.reviewed_at ? ` · ${data.reviewed_at}` : ""}
          。修改后重新提交审核。
        </div>
      )}
      {summary.demand_mode && (
        <div className="plan-note">
          月均口径：{MODE_LABEL[String(summary.demand_mode)] || summary.demand_mode}
          {summary.demand_mode === "blend_current" ? `（当月权重 ${Math.round(weight * 100)}%）` : ""}
          {days ? `；当月覆盖 ${observed}/${days} 天` : ""}
          {summary.current_cap_ratio ? `；折算上限 ${summary.current_cap_ratio}×` : ""}
          。建议量按“标准库存 − 可用库存 − 在途”计算，不直接等于月均销量。
        </div>
      )}
      {quality.length > 0 && (
        <div className="plan-warn">
          有 {quality.length} 条数据质量提醒，详见
          <Link to={`${base}/quality`}> 数据质量</Link>。
        </div>
      )}

      <Panel flush>
        <nav className="run-tabs">
          <NavLink to={base} end>
            建议明细
          </NavLink>
          <NavLink to={`${base}/quality`}>数据质量</NavLink>
          <NavLink to={`${base}/overrides`}>调整记录</NavLink>
          <NavLink to={`${base}/review`}>审核记录</NavLink>
        </nav>
        {section === "lines" && <LinesSection run={data} canEdit={canEdit} />}
        {section === "quality" && <QualitySection rows={quality} />}
        {section === "overrides" && <OverridesSection runId={id} />}
        {section === "review" && <ReviewSection run={data} />}
      </Panel>
    </>
  );
}

function ReviewSection({ run }: { run: any }) {
  const counts = run.counts || {};
  return (
    <div className="plan-review">
      <div className="plan-note">
        提交：{run.submitted_at || "—"}；审核：{run.reviewed_at || "—"}
        {run.reviewed_by_name ? `（${run.reviewed_by_name}）` : ""}；发布：
        {run.published_at || "—"}
        {run.published_by_name ? `（${run.published_by_name}）` : ""}。
      </div>
      {run.reject_reason ? (
        <div className="plan-warn">
          <strong>驳回原因：</strong>
          {run.reject_reason}
          {run.reject_code ? `（${run.reject_code}）` : ""}
        </div>
      ) : (
        <div className="muted">当前没有驳回记录。</div>
      )}
      <table className="tbl" style={{ marginTop: 12 }}>
        <tbody>
          <tr><th>人工调整</th><td>{num(counts.overrides)} 行</td></tr>
          <tr><th>建议零件</th><td>{num(counts.suggest_parts)} 个</td></tr>
          <tr><th>创建备注</th><td>{run.note || "—"}</td></tr>
          <tr><th>计算错误</th><td>{run.error || "—"}</td></tr>
        </tbody>
      </table>
    </div>
  );
}

const DC_COLUMNS = [
  { field: "r_ec", label: "生态总仓" },
  { field: "s_ec_shop", label: "电商总仓" },
  { field: "t_air", label: "生态空港" },
];

function cellText(line: any, field: string) {
  const value = line[field];
  if (value == null || value === "") return "—";
  if (["an_amount", "af_volume_total", "ak_price", "ae_volume"].includes(field)) {
    return num(Number(value), 2);
  }
  if (typeof value === "number" && !Number.isInteger(value)) return num(value, 2);
  return String(value);
}

function LinesSection({ run, canEdit }: { run: any; canEdit: boolean }) {
  const [onlySuggest, setOnlySuggest] = useState(true);
  const [fullColumns, setFullColumns] = useState(false);
  const [q, setQ] = useState("");
  const [page, setPage] = useState(1);
  const pageSize = 100;
  const months: string[] = run.summary?.months || [];
  const counts = run.counts || {};

  const columns = useQuery({
    queryKey: ["plan", "columns", run.id],
    queryFn: () => api<any>(`/api/plan/runs/${run.id}/columns`),
    enabled: fullColumns,
  });

  const lines = useQuery({
    queryKey: ["plan", "lines", run.id, onlySuggest, q, page],
    queryFn: () =>
      api<any>(`/api/plan/runs/${run.id}/lines`, {
        query: { only_suggest: onlySuggest ? 1 : 0, q, page, page_size: pageSize },
      }),
  });

  const rows = lines.data?.rows || [];
  const headers: string[] = columns.data?.headers || [];
  const fields: string[] = columns.data?.fields || [];
  const compactColSpan = 2 + months.length + (run.plan_version === "v2.0" ? 1 : 0) + 6 + 4 + 6;

  return (
    <>
      <div className="plan-linebar">
        <div className="plan-view-tabs">
          <button className={onlySuggest ? "on" : ""} onClick={() => { setOnlySuggest(true); setPage(1); }}>
            建议明细 <span>{num(counts.suggest_parts)}</span>
          </button>
          <button className={!onlySuggest ? "on" : ""} onClick={() => { setOnlySuggest(false); setPage(1); }}>
            全部明细 <span>{num(counts.all_parts ?? counts.lines)}</span>
          </button>
        </div>
        <Seg
          items={[
            { key: "compact", label: "精简列" },
            { key: "full", label: "全列视图" },
          ]}
          value={fullColumns ? "full" : "compact"}
          onChange={(key) => setFullColumns(key === "full")}
        />
        <input
          className="input"
          placeholder="搜索零件号 / 名称"
          value={q}
          onChange={(event) => {
            setQ(event.target.value);
            setPage(1);
          }}
        />
        <span className="muted">
          {lines.isLoading ? "加载中…" : `共 ${num(lines.data?.total)} 行`}
        </span>
      </div>

      {lines.isLoading ? (
        <Loading text="明细加载中" />
      ) : lines.error ? (
        <Empty title="明细加载失败" hint={errText(lines.error)} />
      ) : fullColumns && columns.error ? (
        <Empty title="导出列加载失败" hint={errText(columns.error)} />
      ) : (
        <div className="tbl-wrap plan-table-wrap">
          <table className={`tbl plan-table${fullColumns ? " plan-table-full" : ""}`}>
            <thead>
              <tr>
                {fullColumns ? (
                  headers.map((header) => <th key={header}>{header}</th>)
                ) : (
                  <>
                    <th>零件号</th>
                    <th>零件名称</th>
                    {run.plan_version === "v2.0" && <th>分仓</th>}
                    {months.map((month) => (
                      <th key={month} className="num">
                        {month.slice(5)}月
                      </th>
                    ))}
                    <th className="num">订单池</th>
                    <th className="num">六月加权</th>
                    <th className="num">当月折算</th>
                    <th className="num">月均</th>
                    <th className="num">在途</th>
                    <th className="num">本仓库存</th>
                    {DC_COLUMNS.map((column) => (
                      <th key={column.field} className="num">{column.label}</th>
                    ))}
                    <th className="num">总仓合计</th>
                    <th className="num">{run.plan_version === "v1.0" ? "标准库存" : "目标库存"}</th>
                    <th className="num">建议</th>
                    <th className="num">最终</th>
                    <th className="num">包装</th>
                    <th className="num">金额(万)</th>
                    <th className="num">体积(m³)</th>
                  </>
                )}
              </tr>
            </thead>
            <tbody>
              {rows.map((line: any) => (
                <tr key={line.id}>
                  {fullColumns ? (
                    fields.map((field) =>
                      field === "ab_final" ? (
                        <td key={field} className="num">
                          <FinalQtyCell line={line} editable={canEdit} />
                        </td>
                      ) : (
                        <td key={field} className={field === "part_code" ? "mono" : ""}>
                          {cellText(line, field)}
                        </td>
                      ),
                    )
                  ) : (
                    <>
                      <td className="mono">{line.part_code}</td>
                      <td>
                        {line.part_name || "—"}
                        {line.ag_no_transfer ? (
                          <>
                            {" "}
                            <Badge kind="muted">不调拨</Badge>
                          </>
                        ) : null}
                      </td>
                      {run.plan_version === "v2.0" && <td>{line.warehouse || "—"}</td>}
                      {months.map((_month, index) => (
                        <td key={`${line.id}-m${index}`} className="num muted">
                          {num(line[`m${index + 1}`])}
                        </td>
                      ))}
                      <td className="num">{num(line.i_order)}</td>
                      <td className="num">{num(line.j6_avg, 2)}</td>
                      <td className="num">{num(line.current_est, 2)}</td>
                      <td className="num">{num(line.j_avg, 2)}</td>
                      <td className="num">{num(line.u_intransit)}</td>
                      <td className="num">{num(line.q_hn)}</td>
                      {DC_COLUMNS.map((column) => (
                        <td key={column.field} className="num">{num(line[column.field])}</td>
                      ))}
                      <td className="num">
                        {num(DC_COLUMNS.reduce((sum, column) => sum + Number(line[column.field] || 0), 0))}
                      </td>
                      <td className="num">{num(line.y_std)}</td>
                      <td className="num">{num(line.aa_suggest)}</td>
                      <td className="num">
                        <FinalQtyCell line={line} editable={canEdit} />
                      </td>
                      <td className="num">{num(line.ac_pack)}</td>
                      <td className="num">{num(line.an_amount, 2)}</td>
                      <td className="num">{num(line.af_volume_total, 2)}</td>
                    </>
                  )}
                </tr>
              ))}
              {rows.length === 0 && (
                <tr>
                  <td colSpan={fullColumns ? Math.max(fields.length, 1) : compactColSpan}>
                    <Empty title="没有符合条件的明细" hint={onlySuggest ? "可切换到“全部明细”查看。" : "调整搜索条件。"} />
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}

      <Pager
        page={page}
        pageSize={pageSize}
        total={Number(lines.data?.total || 0)}
        onPage={setPage}
      />
    </>
  );
}

function FinalQtyCell({ line, editable }: { line: any; editable: boolean }) {
  const toast = useApp((state) => state.toast);
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(String(line.ab_final ?? 0));
  const [saving, setSaving] = useState(false);
  const savingRef = useRef(false);
  const committedRef = useRef(false);
  const initial = Number(line.ab_final ?? 0);

  useEffect(() => {
    if (!editing) setValue(String(initial));
  }, [initial, editing]);

  const commit = async () => {
    if (!editing || savingRef.current || committedRef.current) return;
    if (value.trim() === "") {
      toast("最终量不能为空", "err");
      setValue(String(initial));
      setEditing(false);
      return;
    }
    const qty = Number(value);
    if (!Number.isFinite(qty) || qty < 0 || !Number.isInteger(qty)) {
      toast("最终量必须是大于等于 0 的整数", "err");
      setValue(String(initial));
      setEditing(false);
      return;
    }
    if (qty === initial) {
      setEditing(false);
      return;
    }
    const reason = window.prompt("请输入本次调整原因（会写入调整记录）", "页面内直接调整");
    if (reason === null) {
      setValue(String(initial));
      setEditing(false);
      return;
    }
    savingRef.current = true;
    committedRef.current = true;
    setSaving(true);
    try {
      await api(`/api/plan/lines/${line.id}`, {
        method: "PUT",
        body: { qty, reason: reason.trim() || "页面内直接调整" },
      });
      toast("最终量已更新");
      setEditing(false);
      await queryClient.invalidateQueries({ queryKey: ["plan"] });
    } catch (error) {
      toast(errText(error), "err");
      setValue(String(initial));
      setEditing(false);
    } finally {
      savingRef.current = false;
      setSaving(false);
      committedRef.current = false;
    }
  };

  if (editing) {
    return (
      <input
        className="input qty-input"
        type="number"
        min={0}
        step={1}
        autoFocus
        value={value}
        disabled={saving}
        onChange={(event) => setValue(event.target.value)}
        onBlur={() => void commit()}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            void commit();
          } else if (event.key === "Escape") {
            committedRef.current = true;
            setValue(String(initial));
            setEditing(false);
          }
        }}
      />
    );
  }

  return (
    <button
      type="button"
      className={`qty-cell${editable ? " editable" : ""}`}
      disabled={!editable}
      title={editable ? "点击直接修改最终量" : "仅计算完成/审核中的计划可改量"}
      onClick={() => {
        committedRef.current = false;
        setEditing(true);
      }}
    >
      {num(initial)}
      {line.override_qty != null ? <span className="qty-dot" title="已人工调整" /> : null}
    </button>
  );
}

function QualitySection({ rows }: { rows: any[] }) {
  const toast = useApp((state) => state.toast);
  const [view, setView] = useState<any>(null);
  const [q, setQ] = useState("");
  if (!rows.length) return <Empty title="没有数据质量提醒" hint="主数据、价格、不做调拨清单均已匹配。" />;
  const codes: string[] = view?.codes || [];
  const shown = codes.filter((code) => !q.trim() || code.toLowerCase().includes(q.trim().toLowerCase()));

  const copyAll = async () => {
    const text = codes.join("\n");
    try {
      if (!navigator.clipboard?.writeText) throw new Error("clipboard unavailable");
      await navigator.clipboard.writeText(text);
    } catch {
      const area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      document.body.removeChild(area);
    }
    toast("编码已复制");
  };
  return (
    <>
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th>类型</th>
              <th>查看</th>
              <th>说明</th>
              <th>处理建议</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.id}>
                <td>
                  <Badge kind={row.level === "error" ? "danger" : "warn"}>{row.title || row.code}</Badge>
                </td>
                <td>
                  <button className="btn small" onClick={() => { setQ(""); setView(row); }}>
                    查看编码（{num(row.codes_total || 0)}）
                  </button>
                </td>
                <td>{row.message || row.detail || "—"}</td>
                <td>
                  <div>{QUALITY_HINT[row.code] || "核对对应数据源。"}</div>
                  <Link to="/plan/sources" className="plan-hint">去数据源处理 →</Link>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {view && (
        <Modal
          title={`${view.title || view.code} · ${num(view.codes_total || 0)} 个异常编码`}
          onClose={() => setView(null)}
          wide
          footer={
            <>
              <button
                className="btn"
                onClick={() => void copyAll()}
              >
                复制全部
              </button>
              <button className="btn btn-primary" onClick={() => setView(null)}>关闭</button>
            </>
          }
        >
          <input
            className="input"
            placeholder="搜索编码"
            value={q}
            onChange={(event) => setQ(event.target.value)}
          />
          {view.codes_truncated ? (
            <p className="muted" style={{ fontSize: 12 }}>
              仅展示已保存的前 {num(codes.length)} 个编码，完整编码请从源文件复核。
            </p>
          ) : null}
          <div className="plan-code-list">
            {shown.map((code: string) => (
              <div key={code} className="mono">{code}</div>
            ))}
            {shown.length === 0 && <Empty title="没有匹配的编码" />}
          </div>
        </Modal>
      )}
    </>
  );
}

function OverridesSection({ runId }: { runId: number }) {
  const overrides = useQuery({
    queryKey: ["plan", "overrides", runId],
    queryFn: () => api<any>("/api/plan/overrides", { query: { run_id: runId } }),
  });
  if (overrides.isLoading) return <Loading text="正在加载调整记录" />;
  if (overrides.error) return <Empty title="调整记录加载失败" hint={errText(overrides.error)} />;
  const rows = overrides.data?.rows || [];
  if (!rows.length) return <Empty title="还没有人工调整" hint="在“建议明细”的最终量上点击即可修改。" />;
  return (
    <div className="tbl-wrap">
      <table className="tbl">
        <thead>
          <tr>
            <th>时间</th>
            <th>零件号</th>
            <th className="num">原值</th>
            <th className="num">新值</th>
            <th>原因</th>
            <th>操作人</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row: any) => (
            <tr key={row.id}>
              <td className="muted">{row.created_at || "—"}</td>
              <td className="mono">{row.part_code}</td>
              <td className="num">{num(row.old_qty)}</td>
              <td className="num">{num(row.new_qty)}</td>
              <td>{row.reason || "—"}</td>
              <td>{row.username || "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Pager({
  page,
  pageSize,
  total,
  onPage,
}: {
  page: number;
  pageSize: number;
  total: number;
  onPage: (page: number) => void;
}) {
  const pages = Math.max(1, Math.ceil(total / pageSize));
  return (
    <div className="plan-pager">
      <span className="muted">
        第 {num(page)} / {num(pages)} 页，共 {num(total)} 行
      </span>
      <button className="btn" disabled={page <= 1} onClick={() => onPage(page - 1)}>
        上一页
      </button>
      <button className="btn" disabled={page >= pages} onClick={() => onPage(page + 1)}>
        下一页
      </button>
    </div>
  );
}
