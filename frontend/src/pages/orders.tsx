import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";

import { api, download } from "../lib/api";
import { num } from "../lib/format";
import { useBizDate, useMeta } from "../lib/hooks";
import { hasPerm, useApp } from "../lib/store";
import { Badge, Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel, Seg } from "../components/ui";
import DealerMapPanel from "../features/dealer-map";

interface OrderGroupRow {
  seq: number;
  group_no: string;
  group_no_label?: string;
  dealer: string;
  lines: number;
  amount: number | null;
  zone: string | null;
  doc_type: string | null;
  freight_free: string | null;
  region: string | null;
  route: string | null;
  wave_no: string;
  tms_status: string | null;
  assignee: string | null;
  note: string | null;
  included: number;
  dealer_override?: string | null;
  lines_override?: number | null;
  amount_override?: number | null;
}

interface OrderGroupsData {
  mode: string;
  total: number;
  page: number;
  size: number;
  summary: { groups: number; lines: number; amount: number | null };
  rows: OrderGroupRow[];
  archived_at: string | null;
  archive_rows: number | null;
}

interface WaveRow {
  wave_no: string;
  pending?: boolean;
}

interface Filters {
  mode: "live" | "archive";
  wave: string[];
  route: string[];
  region: string[];
  q: string;
  included: string;
  sort: string;
  page: number;
  size: number;
}

function EditDialog({
  row,
  date,
  canAmount,
  onClose,
  onSaved,
}: {
  row: OrderGroupRow;
  date: string;
  canAmount: boolean;
  onClose: () => void;
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const [route, setRoute] = useState(row.route || "");
  const [region, setRegion] = useState(row.region || "");
  const [assignee, setAssignee] = useState(row.assignee || "");
  const [dealer, setDealer] = useState(row.dealer_override || "");
  const [lines, setLines] = useState(
    row.lines_override === null || row.lines_override === undefined ? "" : String(row.lines_override),
  );
  const [amount, setAmount] = useState(
    row.amount_override === null || row.amount_override === undefined ? "" : String(row.amount_override),
  );
  const [note, setNote] = useState(row.note || "");
  const [include, setInclude] = useState(Boolean(row.included));
  const [busy, setBusy] = useState(false);
  const path = `/api/order-groups/${encodeURIComponent(row.group_no)}`;

  const save = async () => {
    if (lines.trim() !== "" && (!Number.isInteger(Number(lines)) || Number(lines) < 0)) {
      toast("行数必须是非负整数", "err");
      return;
    }
    if (canAmount && amount.trim() !== "" && !Number.isFinite(Number(amount))) {
      toast("金额必须是数字", "err");
      return;
    }
    const body: Record<string, unknown> = {
      route_override: route.trim(),
      region_override: region.trim(),
      assign_override: assignee.trim(),
      dealer_override: dealer.trim(),
      lines_override: lines.trim() === "" ? "" : Number(lines),
      note: note.trim(),
      include: include ? 1 : 0,
    };
    if (canAmount) {
      body.amount_override = amount.trim() === "" ? "" : Number(amount);
    }
    setBusy(true);
    try {
      await api(path, { method: "PUT", query: { date }, body });
      toast("已保存", "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
      setBusy(false);
    }
  };

  const reset = async () => {
    setBusy(true);
    try {
      await api(path, { method: "DELETE", query: { date } });
      toast("已恢复默认", "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
      setBusy(false);
    }
  };

  return (
    <Modal
      title={`编辑订单组 ${row.group_no_label || row.group_no}`}
      wide
      onClose={onClose}
      footer={
        <>
          <button className="btn btn-danger" disabled={busy} onClick={reset}>恢复默认</button>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={busy} onClick={save}>保存</button>
        </>
      }
    >
      <div className="small muted" style={{ marginBottom: 10 }}>
        留空表示按默认口径（经销商映射 / 调拨规则 / 运输单 / 发运表汇总）。经销商名称、行数、金额填了就以填的为准；波次号不可修改。
      </div>
      <div className="grid cols-2">
        <div className="field">
          <label>承运商 / 线路</label>
          <input className="input" value={route} placeholder={`默认：${row.route || "未映射"}`}
            onChange={(event) => setRoute(event.target.value)} />
        </div>
        <div className="field">
          <label>区域</label>
          <input className="input" value={region} placeholder={`默认：${row.region || "未映射"}`}
            onChange={(event) => setRegion(event.target.value)} />
        </div>
        <div className="field">
          <label>指派（实际承运商）</label>
          <input className="input" value={assignee} onChange={(event) => setAssignee(event.target.value)} />
        </div>
        <div className="field">
          <label>经销商名称</label>
          <input className="input" value={dealer} placeholder={`当前：${row.dealer || "未映射"}`}
            maxLength={120} onChange={(event) => setDealer(event.target.value)} />
        </div>
        <div className="field">
          <label>行数</label>
          <input className="input" type="number" min={0} step={1} value={lines}
            placeholder={`当前：${num(row.lines)}`}
            onChange={(event) => setLines(event.target.value)} />
        </div>
        {canAmount && (
          <div className="field">
            <label>金额（元）</label>
            <input className="input" type="number" step="0.01" value={amount}
              placeholder={`当前：${row.amount === null ? "-" : num(row.amount, 2)}`}
              onChange={(event) => setAmount(event.target.value)} />
          </div>
        )}
        <div className="field">
          <label>备注</label>
          <input className="input" value={note} onChange={(event) => setNote(event.target.value)} />
        </div>
      </div>
      <label className="check">
        <input type="checkbox" checked={include} onChange={(event) => setInclude(event.target.checked)} />
        计入本波次（取消勾选=移出）
      </label>
    </Modal>
  );
}

type MultiOption = { value: string; label: string; hint?: string };

function MultiSelect({
  placeholder,
  options,
  value,
  onChange,
  width = 170,
}: {
  placeholder: string;
  options: MultiOption[];
  value: string[];
  onChange: (next: string[]) => void;
  width?: number;
}) {
  const [open, setOpen] = useState(false);
  const boxRef = useRef<HTMLDivElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const btnRef = useRef<HTMLButtonElement>(null);
  const [anchor, setAnchor] = useState<{ left: number; top: number } | null>(null);

  useEffect(() => {
    if (!open) return;
    const onDocClick = (event: MouseEvent) => {
      if (boxRef.current && !boxRef.current.contains(event.target as Node)) setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    const onScroll = (event: Event) => {
      const target = event.target;
      if (panelRef.current && target instanceof Node && panelRef.current.contains(target)) return;
      setOpen(false);
    };
    document.addEventListener("mousedown", onDocClick);
    document.addEventListener("keydown", onKeyDown);
    window.addEventListener("scroll", onScroll, true);
    window.addEventListener("resize", onScroll);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      document.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("resize", onScroll);
    };
  }, [open]);

  const label =
    value.length === 0 ? placeholder : value.length === 1 ? value[0] : `已选 ${value.length} 项`;

  return (
    <div ref={boxRef} style={{ position: "relative" }}>
      <button
        ref={btnRef}
        type="button"
        className="btn"
        style={{ height: 30, width, justifyContent: "space-between", display: "inline-flex", gap: 8 }}
        onClick={() => {
          if (!open && btnRef.current) {
            const rect = btnRef.current.getBoundingClientRect();
            setAnchor({ left: rect.left, top: rect.bottom + 4 });
          }
          setOpen((prev) => !prev);
        }}
      >
        <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{label}</span>
        <span className="small muted">▼</span>
      </button>
      {open && anchor && (
        <div
          ref={panelRef}
          style={{
            position: "fixed",
            zIndex: 1000,
            top: anchor.top,
            left: anchor.left,
            width: Math.max(240, width),
            background: "#fff",
            border: "1px solid #dfe4ea",
            borderRadius: 8,
            boxShadow: "0 10px 24px rgba(0,0,0,.12)",
            padding: 8,
          }}
        >
          <div style={{ display: "flex", gap: 6, marginBottom: 6 }}>
            <button type="button" className="btn btn-sm" onClick={() => onChange(options.map((item) => item.value))}>
              全选
            </button>
            <button type="button" className="btn btn-sm" onClick={() => onChange([])}>
              清空
            </button>
            <span className="small muted" style={{ marginLeft: "auto", alignSelf: "center" }}>
              {value.length}/{options.length}
            </span>
          </div>
          <div style={{ maxHeight: 260, overflow: "auto" }}>
            {options.length === 0 && (
              <div className="small muted" style={{ padding: 6 }}>
                暂无可选项
              </div>
            )}
            {options.map((item) => (
              <label
                key={item.value}
                className="check"
                style={{ display: "flex", gap: 6, padding: "4px 2px", alignItems: "center" }}
              >
                <input
                  type="checkbox"
                  checked={value.includes(item.value)}
                  onChange={(event) => {
                    const next = event.target.checked
                      ? [...value, item.value]
                      : value.filter((current) => current !== item.value);
                    onChange(next);
                  }}
                />
                <span style={{ minWidth: 0, overflow: "hidden", textOverflow: "ellipsis" }}>{item.label}</span>
                {item.hint && (
                  <span className="small muted" style={{ marginLeft: "auto", whiteSpace: "nowrap" }}>
                    {item.hint}
                  </span>
                )}
              </label>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

export default function OrdersPage() {
  const date = useBizDate();
  const meta = useMeta();
  const me = useApp((state) => state.me);
  const toast = useApp((state) => state.toast);
  const [searchParams] = useSearchParams();
  const initialWave = (searchParams.get("wave") || "")
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
  const [filters, setFilters] = useState<Filters>({
    mode: "live",
    wave: initialWave,
    route: [],
    region: [],
    q: "",
    included: "all",
    sort: "reg",
    page: 1,
    size: 100,
  });
  const [draft, setDraft] = useState<{
    wave: string[];
    route: string[];
    region: string[];
    q: string;
    included: string;
    sort: string;
  }>({
    wave: initialWave,
    route: [],
    region: [],
    q: "",
    included: "all",
    sort: "reg",
  });
  const [editing, setEditing] = useState<OrderGroupRow | null>(null);
  const canEdit = hasPerm(me, "action.orders.override");
  const canArchive = hasPerm(me, "action.orders.archive");
  const canAmount = hasPerm(me, "field.amount");
  const canDealerMap = hasPerm(me, "action.dealers.manage") || hasPerm(me, "page.sources");
  const [dealerMapOpen, setDealerMapOpen] = useState(false);

  const waves = useQuery({
    queryKey: ["waves", date, "options"],
    queryFn: () => api<{ rows: WaveRow[] }>("/api/waves", { query: { date } }),
    enabled: Boolean(date),
  });

  const filterOptions = useQuery({
    queryKey: ["order-filters", date, filters.mode],
    queryFn: () =>
      api<{ regions: { value: string; count: number }[]; routes: { value: string; count: number }[] }>(
        "/api/order-groups/filters",
        { query: { date, mode: filters.mode } },
      ),
    enabled: Boolean(date),
  });

  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["order-groups", date, filters],
    queryFn: () =>
      api<OrderGroupsData>("/api/order-groups", {
        query: {
          date,
          mode: filters.mode,
          page: filters.page,
          size: filters.size,
          wave: filters.wave.join(","),
          route: filters.route.join(","),
          region: filters.region.join(","),
          q: filters.q,
          included: filters.included,
          sort: filters.sort,
        },
      }),
    enabled: Boolean(date),
  });

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.size)) : 1;

  const applySearch = () => {
    setFilters((prev) => ({ ...prev, ...draft, page: 1 }));
  };

  const saveOverride = async (row: OrderGroupRow, include: number, okText: string) => {
    try {
      await api(`/api/order-groups/${encodeURIComponent(row.group_no)}`, {
        method: "PUT",
        query: { date },
        body: { include },
      });
      toast(okText, "ok");
      refetch();
    } catch (err) {
      toast((err as Error).message, "err");
    }
  };

  const archive = async () => {
    const force = Boolean(data?.archived_at);
    if (!window.confirm(force ? "会用当前数据覆盖该日期的存档快照（留审计）。确定？" : `把当前订单组台账按 ${date} 存档。确定？`)) {
      return;
    }
    try {
      const result = await api<{ count: number }>("/api/archive", {
        method: "POST",
        body: { date, force },
      });
      toast(`已存档 ${result.count} 行`, "ok");
      refetch();
    } catch (err) {
      toast((err as Error).message, "err");
    }
  };

  return (
    <>
      <PageHead
        title="订单组登记"
        sub={`业务日期 ${date}`}
      >
        {canDealerMap && (
          <button className="btn" onClick={() => setDealerMapOpen(true)}>
            经销商映射
          </button>
        )}
        <button className="btn" disabled={!canArchive || filters.mode !== "live"} onClick={archive}>
          {data?.archived_at ? "重新存档" : date === meta.data?.today ? "存档今日" : "存档当日"}
        </button>
        <button
          className="btn"
          onClick={() => download("/api/export/order-groups", {
            date, mode: filters.mode, wave: filters.wave.join(","), route: filters.route.join(","),
            region: filters.region.join(","), q: filters.q, included: filters.included, sort: filters.sort,
          })}
        >
          导出 Excel
        </button>
      </PageHead>

      {dealerMapOpen && (
        <Modal
          title="经销商映射"
          wide
          onClose={() => setDealerMapOpen(false)}
          footer={<button className="btn" onClick={() => setDealerMapOpen(false)}>关闭</button>}
        >
          <DealerMapPanel canManage={hasPerm(me, "action.dealers.manage")} />
        </Modal>
      )}

      {data && (
        <KpiBand cols={3}>
          <Kpi label="订单组" value={num(data.summary.groups)} unit="组"
            sub={filters.mode === "archive" ? "存档快照" : `业务日 ${date}`} />
          <Kpi label="行数" value={num(data.summary.lines)} unit="行" sub="已登记口径" />
          <Kpi label="金额" value={data.summary.amount === null ? "—" : num(data.summary.amount / 10000, 2)} unit="万元"
            sub="含税" />
        </KpiBand>
      )}

      <div className="panel" style={{ marginBottom: 12 }}>
        <div className="panel-body" style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center" }}>
          <Seg
            items={[
              { key: "live", label: "实时登记" },
              { key: "archive", label: "存档快照" },
            ]}
            value={filters.mode}
            onChange={(mode) => setFilters((prev) => ({ ...prev, mode, page: 1 }))}
          />
          <MultiSelect
            placeholder="全部波次"
            options={(waves.data?.rows || []).map((row) => ({
              value: row.wave_no,
              label: row.wave_no,
              hint: row.pending ? "待数据" : undefined,
            }))}
            value={draft.wave}
            onChange={(next) => setDraft((prev) => ({ ...prev, wave: next }))}
          />
          <MultiSelect
            placeholder="全部承运商/线路"
            options={(filterOptions.data?.routes || []).map((row) => ({
              value: row.value,
              label: row.value,
              hint: `${row.count} 组`,
            }))}
            value={draft.route}
            onChange={(next) => setDraft((prev) => ({ ...prev, route: next }))}
          />
          <MultiSelect
            placeholder="全部区域"
            options={(filterOptions.data?.regions || []).map((row) => ({
              value: row.value,
              label: row.value,
              hint: `${row.count} 组`,
            }))}
            value={draft.region}
            onChange={(next) => setDraft((prev) => ({ ...prev, region: next }))}
            width={140}
          />
          <input className="input" style={{ height: 30, width: 200 }} placeholder="订单组号/经销商/波次"
            value={draft.q} onChange={(event) => setDraft((prev) => ({ ...prev, q: event.target.value }))}
            onKeyDown={(event) => event.key === "Enter" && applySearch()} />
          <select className="select" style={{ height: 30 }} value={draft.included}
            onChange={(event) => setDraft((prev) => ({ ...prev, included: event.target.value }))}>
            <option value="all">全部</option>
            <option value="1">仅计入</option>
            <option value="0">已移出</option>
          </select>
          <select className="select" style={{ height: 30 }} value={draft.sort}
            onChange={(event) => setDraft((prev) => ({ ...prev, sort: event.target.value }))}>
            <option value="reg">按登记顺序</option>
            <option value="wave">按波次号</option>
          </select>
          <button className="btn btn-sm" onClick={applySearch}>查询</button>
          <span className="small muted">
            {filters.mode === "archive"
              ? `存档时间：${data?.archived_at || "-"}（只读）`
              : data?.archived_at
                ? `该日已存档：${data.archived_at}（${data.archive_rows} 行）`
                : "尚未存档"}
          </span>
        </div>
      </div>

      <Panel
        title={`${filters.mode === "archive" ? "订单组（存档快照）" : "订单组"} · ${date}`}
        sub={data ? `共 ${num(data.summary.groups)} 组 / ${num(data.summary.lines)} 行${data.summary.amount === null ? "" : ` / 金额 ${num(data.summary.amount)} 元`}` : undefined}
        flush
      >
        {isLoading && <Loading />}
        {error && <Empty text={(error as Error).message} />}
        {data && (
          <>
            <div className="table-wrap">
              <table className="tbl" style={{ minWidth: 1080 }}>
                <thead>
                  <tr>
                    <th className="num">序号</th>
                    <th>订单组号</th>
                    <th>经销商</th>
                    <th className="num">行数</th>
                    <th className="num">金额(元)</th>
                    <th>库区</th>
                    <th>单据类型</th>
                    <th>是否免运费（预留）</th>
                    <th>区域</th>
                    <th>承运商</th>
                    <th>波次号</th>
                    <th>备注</th>
                    {canEdit && filters.mode === "live" && <th>操作</th>}
                  </tr>
                </thead>
                <tbody>
                  {data.rows.length === 0 && (
                    <tr>
                      <td colSpan={13} className="empty-cell">
                        <Empty
                          text={
                            filters.mode === "archive"
                              ? "该日期还没有存档（切到「实时登记」后点「存档今日」）"
                              : filters.wave.length > 0
                                ? "所选波次还没有订单组"
                                : "当天还没有订单组（先登记波次）"
                          }
                        />
                      </td>
                    </tr>
                  )}
                  {data.rows.map((row) => {
                    const moved = !row.included;
                    return (
                      <tr key={row.group_no} className={moved ? "moved" : ""}>
                        <td className="num">{row.seq}</td>
                        <td>
                          <span style={moved ? { textDecoration: "line-through", color: "#98a2b3" } : undefined}>
                            {row.group_no_label || row.group_no}
                          </span>
                          {moved && <> <Badge kind="danger">已移出</Badge></>}
                        </td>
                        <td>{row.dealer}</td>
                        <td className="num">{num(row.lines)}</td>
                        <td className="num">{row.amount === null ? "-" : num(row.amount)}</td>
                        <td>{row.zone || "-"}</td>
                        <td>{row.doc_type || "-"}</td>
                        <td>{row.freight_free || "-"}</td>
                        <td>{row.region || "未映射"}</td>
                        <td className="nowrap">{row.route || "未映射"}</td>
                        <td>{row.wave_no}</td>
                        <td className="small muted">{row.note || ""}</td>
                        {canEdit && filters.mode === "live" && (
                          <td className="nowrap">
                            <button className="btn btn-sm btn-ghost" onClick={() => setEditing(row)}>编辑</button>
                            {moved ? (
                              <button className="btn btn-sm btn-ghost" onClick={() => void saveOverride(row, 1, "已恢复")}>
                                恢复
                              </button>
                            ) : (
                              <button
                                className="btn btn-sm btn-danger"
                                onClick={() => {
                                  if (window.confirm("移出后该订单组不再计入当天单量与进度，可在「已移出」里恢复。确定移出？")) {
                                    void saveOverride(row, 0, "已移出");
                                  }
                                }}
                              >
                                移出
                              </button>
                            )}
                          </td>
                        )}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            <div className="pager">
              <span>第 {data.page} / {totalPages} 页</span>
              <button className="btn btn-sm" disabled={data.page <= 1}
                onClick={() => setFilters((prev) => ({ ...prev, page: prev.page - 1 }))}>上一页</button>
              <button className="btn btn-sm" disabled={data.page >= totalPages}
                onClick={() => setFilters((prev) => ({ ...prev, page: prev.page + 1 }))}>下一页</button>
            </div>
          </>
        )}
      </Panel>

      {editing && (
        <EditDialog
          row={editing}
          date={date}
          canAmount={canAmount}
          onClose={() => setEditing(null)}
          onSaved={() => {
            setEditing(null);
            refetch();
          }}
        />
      )}
    </>
  );
}
