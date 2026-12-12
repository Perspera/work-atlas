import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api, download } from "../lib/api";
import { num } from "../lib/format";
import { useApp } from "../lib/store";
import { Empty, Loading, Seg } from "../components/ui";

export interface UnmappedDealer {
  full_name: string;
  lines: number;
  amount: number | null;
}

interface DealerRow {
  full_name: string;
  short_name: string | null;
  region: string | null;
  route: string | null;
  updated_at: string | null;
}

interface DealersPage {
  total: number;
  page: number;
  size: number;
  rows: DealerRow[];
}

interface Draft {
  short_name: string;
  region: string;
  route: string;
}

interface Props {
  /** 不传时组件自己拉取未映射列表（订单组登记页使用）。 */
  unmapped?: UnmappedDealer[];
  unmappedCount?: number;
  canManage: boolean;
  onChanged?: () => void;
}

type Tab = "unmapped" | "all";

const EMPTY_DRAFT: Draft = { short_name: "", region: "", route: "" };

function draftOf(row: DealerRow): Draft {
  return {
    short_name: row.short_name || "",
    region: row.region || "",
    route: row.route || "",
  };
}

function sameDraft(a: Draft, b: Draft) {
  return a.short_name === b.short_name && a.region === b.region && a.route === b.route;
}

/** 经销商映射：未映射可直接补全，已有映射可搜索/分页逐行修改，也可新增。 */
export default function DealerMapPanel({ unmapped, unmappedCount, canManage, onChanged }: Props) {
  const toast = useApp((state) => state.toast);
  const [tab, setTab] = useState<Tab>("unmapped");
  const [search, setSearch] = useState("");
  const [applied, setApplied] = useState("");
  const [page, setPage] = useState(1);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [saving, setSaving] = useState<Record<string, boolean>>({});
  const [newRow, setNewRow] = useState<Draft & { full_name: string }>({
    full_name: "",
    ...EMPTY_DRAFT,
  });
  const [creating, setCreating] = useState(false);
  const [importing, setImporting] = useState(false);
  const [routeFrom, setRouteFrom] = useState("");
  const [routeTo, setRouteTo] = useState("");
  const [replacing, setReplacing] = useState(false);

  const unmappedQuery = useQuery({
    queryKey: ["dealers-unmapped"],
    queryFn: () => api<{ count: number; rows: UnmappedDealer[] }>("/api/dealers/unmapped"),
    enabled: unmapped === undefined,
  });
  const unmappedRows = unmapped ?? unmappedQuery.data?.rows ?? [];
  const unmappedTotal = unmappedCount ?? unmappedQuery.data?.count ?? 0;

  const all = useQuery({
    queryKey: ["dealers", applied, page],
    queryFn: () => api<DealersPage>("/api/dealers", { query: { q: applied, page, size: 50 } }),
    enabled: canManage && tab === "all",
  });

  const refreshAll = () => {
    if (canManage && tab === "all") void all.refetch();
  };

  const draftFor = (full: string, base: Draft) => drafts[full] ?? base;

  const setDraft = (full: string, base: Draft, patch: Partial<Draft>) =>
    setDrafts((prev) => ({ ...prev, [full]: { ...(prev[full] ?? base), ...patch } }));

  const clearDraft = (full: string) =>
    setDrafts((prev) => {
      const next = { ...prev };
      delete next[full];
      return next;
    });

  const saveRow = async (full: string, draft: Draft) => {
    if (!full || saving[full]) return;
    setSaving((prev) => ({ ...prev, [full]: true }));
    try {
      await api("/api/dealers", {
        method: "PUT",
        body: {
          full_name: full,
          short_name: draft.short_name.trim(),
          region: draft.region.trim(),
          route: draft.route.trim(),
        },
      });
      toast("经销商映射已保存", "ok");
      clearDraft(full);
      onChanged?.();
    if (unmapped === undefined) void unmappedQuery.refetch();
      refreshAll();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setSaving((prev) => ({ ...prev, [full]: false }));
    }
  };

  const createRow = async () => {
    const full = newRow.full_name.trim();
    if (!full || creating) return;
    setCreating(true);
    try {
      await api("/api/dealers", {
        method: "PUT",
        body: {
          full_name: full,
          short_name: newRow.short_name.trim(),
          region: newRow.region.trim(),
          route: newRow.route.trim(),
        },
      });
      toast(`已保存映射：${full}`, "ok");
      setNewRow({ full_name: "", ...EMPTY_DRAFT });
      setPage(1);
      onChanged?.();
    if (unmapped === undefined) void unmappedQuery.refetch();
      refreshAll();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setCreating(false);
    }
  };

  const replaceRoute = async () => {
    const from = routeFrom.trim();
    const to = routeTo.trim();
    if (!from || !to || from === to || replacing) return;
    if (!window.confirm(`确定把所有线路为「${from}」的经销商改成「${to}」吗？`)) return;
    setReplacing(true);
    try {
      const result = await api<{ updated: number }>("/api/dealers/routes", {
        method: "PUT",
        body: { from, to },
      });
      if (result.updated) {
        toast(`已把 ${result.updated} 家经销商的线路改成「${to}」`, "ok");
        setRouteFrom("");
        setRouteTo("");
        setDrafts({});
        onChanged?.();
    if (unmapped === undefined) void unmappedQuery.refetch();
        void all.refetch();
      } else {
        toast(`没有线路为「${from}」的经销商`, "err");
      }
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setReplacing(false);
    }
  };

  // xlsx 以原始文件体上传，CSV 读成文本上传，后端按文件头自动分流。
  const importDealers = async (file: File) => {
    if (importing) return;
    setImporting(true);
    try {
      const isCsv = /\.csv$/i.test(file.name);
      const result = await api<{ count?: number; created?: number; updated?: number; skipped?: number }>(
        "/api/dealers/import",
        { method: "POST", rawBody: isCsv ? await file.text() : file },
      );
      toast(
        `导入完成：新增 ${result.created ?? result.count ?? 0} / 更新 ${result.updated ?? 0} / 跳过 ${result.skipped ?? 0}`,
        "ok",
      );
      onChanged?.();
    if (unmapped === undefined) void unmappedQuery.refetch();
      refreshAll();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setImporting(false);
    }
  };

  const applySearch = () => {
    setApplied(search.trim());
    setPage(1);
  };

  const renderUnmapped = () => {
    const rows = unmappedRows.slice(0, 200);
    return (
      <>
        <div className="small muted">
          共 {num(unmappedTotal)} 个未映射；补全简称/区域/线路后保存，单量分类立即按新映射生效。
        </div>
        {rows.length === 0 ? (
          <Empty text="所有经销商都已映射" />
        ) : (
          <div className="table-wrap" style={{ maxHeight: "55vh" }}>
            <table className="tbl">
              <thead>
                <tr>
                  <th>经销商全称</th>
                  <th className="num">行数</th>
                  <th className="num">金额(万)</th>
                  <th>简称</th>
                  <th>区域</th>
                  <th>线路</th>
                  {canManage && <th>操作</th>}
                </tr>
              </thead>
              <tbody>
                {rows.map((item) => {
                  const base = EMPTY_DRAFT;
                  const draft = draftFor(item.full_name, base);
                  const dirty = !sameDraft(draft, base);
                  const busy = Boolean(saving[item.full_name]);
                  return (
                    <tr key={item.full_name}>
                      <td>{item.full_name}</td>
                      <td className="num">{num(item.lines)}</td>
                      <td className="num">{item.amount === null ? "-" : num(item.amount, 2)}</td>
                      <td>
                        <input
                          className="input"
                          style={{ height: 28, width: 120 }}
                          placeholder="默认用全称"
                          value={draft.short_name}
                          disabled={!canManage || busy}
                          onChange={(event) =>
                            setDraft(item.full_name, base, { short_name: event.target.value })
                          }
                        />
                      </td>
                      <td>
                        <input
                          className="input"
                          style={{ height: 28, width: 90 }}
                          value={draft.region}
                          disabled={!canManage || busy}
                          onChange={(event) =>
                            setDraft(item.full_name, base, { region: event.target.value })
                          }
                        />
                      </td>
                      <td>
                        <input
                          className="input"
                          style={{ height: 28, width: 110 }}
                          value={draft.route}
                          disabled={!canManage || busy}
                          onChange={(event) =>
                            setDraft(item.full_name, base, { route: event.target.value })
                          }
                        />
                      </td>
                      {canManage && (
                        <td>
                          <button
                            className="btn btn-sm"
                            disabled={!dirty || busy}
                            onClick={() => void saveRow(item.full_name, draft)}
                          >
                            {busy ? "保存中…" : "保存"}
                          </button>
                        </td>
                      )}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {rows.length > 0 && (
          <div className="small muted">最多显示 200 条；补全后可继续在「全部映射」里核对。</div>
        )}
      </>
    );
  };

  const renderAll = () => {
    const data = all.data;
    const total = data?.total ?? 0;
    const size = data?.size || 50;
    const pages = Math.max(1, Math.ceil(total / size));
    return (
      <>
        <div className="toolbar" style={{ gap: 8 }}>
          <input
            className="input"
            style={{ height: 30, width: 260 }}
            placeholder="搜索全称 / 简称 / 区域 / 线路"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") applySearch();
            }}
          />
          <button className="btn btn-sm" onClick={applySearch}>
            搜索
          </button>
          {applied && (
            <button
              className="btn btn-sm btn-ghost"
              onClick={() => {
                setSearch("");
                setApplied("");
                setPage(1);
              }}
            >
              清空
            </button>
          )}
        </div>

        <div className="toolbar" style={{ gap: 8 }}>
          <input
            className="input"
            style={{ height: 30, width: 220 }}
            placeholder="新增：经销商全称（必填）"
            value={newRow.full_name}
            onChange={(event) => setNewRow((prev) => ({ ...prev, full_name: event.target.value }))}
          />
          <input
            className="input"
            style={{ height: 30, width: 120 }}
            placeholder="简称"
            value={newRow.short_name}
            onChange={(event) => setNewRow((prev) => ({ ...prev, short_name: event.target.value }))}
          />
          <input
            className="input"
            style={{ height: 30, width: 90 }}
            placeholder="区域"
            value={newRow.region}
            onChange={(event) => setNewRow((prev) => ({ ...prev, region: event.target.value }))}
          />
          <input
            className="input"
            style={{ height: 30, width: 110 }}
            placeholder="线路"
            value={newRow.route}
            onChange={(event) => setNewRow((prev) => ({ ...prev, route: event.target.value }))}
          />
          <button
            className="btn btn-sm btn-primary"
            disabled={!newRow.full_name.trim() || creating}
            onClick={() => void createRow()}
          >
            {creating ? "添加中…" : "添加"}
          </button>
        </div>

        <div className="toolbar" style={{ gap: 8 }}>
          <span className="small muted">批量改线路：</span>
          <input
            className="input"
            style={{ height: 30, width: 170 }}
            placeholder="原线路，如 广州-外库线"
            value={routeFrom}
            onChange={(event) => setRouteFrom(event.target.value)}
          />
          <span className="small muted">→</span>
          <input
            className="input"
            style={{ height: 30, width: 170 }}
            placeholder="新线路，如 广州-拼车线"
            value={routeTo}
            onChange={(event) => setRouteTo(event.target.value)}
          />
          <button
            className="btn btn-sm"
            disabled={
              !routeFrom.trim() ||
              !routeTo.trim() ||
              routeFrom.trim() === routeTo.trim() ||
              replacing
            }
            onClick={() => void replaceRoute()}
          >
            {replacing ? "替换中…" : "全部替换"}
          </button>
        </div>

        {all.isLoading && <Loading />}
        {all.error && <Empty text={(all.error as Error).message} />}
        {data && (
          <>
            {data.rows.length === 0 ? (
              <Empty text={applied ? "没有匹配的经销商" : "还没有经销商映射"} />
            ) : (
              <div className="table-wrap" style={{ maxHeight: "55vh" }}>
                <table className="tbl">
                  <thead>
                    <tr>
                      <th>经销商全称</th>
                      <th>简称</th>
                      <th>区域</th>
                      <th>线路</th>
                      <th>更新时间</th>
                      <th>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.rows.map((row) => {
                      const base = draftOf(row);
                      const draft = draftFor(row.full_name, base);
                      const dirty = !sameDraft(draft, base);
                      const busy = Boolean(saving[row.full_name]);
                      return (
                        <tr key={row.full_name}>
                          <td>{row.full_name}</td>
                          <td>
                            <input
                              className="input"
                              style={{ height: 28, width: 120 }}
                              placeholder="默认用全称"
                              value={draft.short_name}
                              disabled={busy}
                              onChange={(event) =>
                                setDraft(row.full_name, base, { short_name: event.target.value })
                              }
                            />
                          </td>
                          <td>
                            <input
                              className="input"
                              style={{ height: 28, width: 90 }}
                              value={draft.region}
                              disabled={busy}
                              onChange={(event) =>
                                setDraft(row.full_name, base, { region: event.target.value })
                              }
                            />
                          </td>
                          <td>
                            <input
                              className="input"
                              style={{ height: 28, width: 110 }}
                              value={draft.route}
                              disabled={busy}
                              onChange={(event) =>
                                setDraft(row.full_name, base, { route: event.target.value })
                              }
                            />
                          </td>
                          <td className="small muted">{row.updated_at || "-"}</td>
                          <td>
                            <button
                              className="btn btn-sm"
                              disabled={!dirty || busy}
                              onClick={() => void saveRow(row.full_name, draft)}
                            >
                              {busy ? "保存中…" : "保存"}
                            </button>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
            <div className="pager">
              <span>
                共 {num(total)} 家 · 第 {num(page)}/{num(pages)} 页
              </span>
              <button className="btn btn-sm" disabled={page <= 1} onClick={() => setPage(page - 1)}>
                上一页
              </button>
              <button
                className="btn btn-sm"
                disabled={page >= pages}
                onClick={() => setPage(page + 1)}
              >
                下一页
              </button>
            </div>
          </>
        )}
      </>
    );
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
      <div className="toolbar" style={{ gap: 8 }}>
        {canManage ? (
          <Seg
            items={[
              { key: "unmapped", label: `未映射（${num(unmappedTotal)}）` },
              { key: "all", label: "全部映射" },
            ]}
            value={tab}
            onChange={setTab}
          />
        ) : (
          <span className="small muted">需要「维护经销商映射」权限才能查看/修改全部映射</span>
        )}
        {canManage && (
          <div className="toolbar" style={{ gap: 8, marginLeft: "auto" }}>
            <button className="btn btn-sm" onClick={() => download("/api/export/unmapped-dealers")}>
              导出未映射 Excel
            </button>
            <label className="btn btn-sm" style={{ cursor: "pointer" }}>
              {importing ? "导入中…" : "批量导入更新"}
              <input
                type="file"
                accept=".csv,.xlsx,.xls"
                style={{ display: "none" }}
                disabled={importing}
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  event.target.value = "";
                  if (file) void importDealers(file);
                }}
              />
            </label>
          </div>
        )}
      </div>

      {tab === "all" && canManage ? renderAll() : renderUnmapped()}
    </div>
  );
}
