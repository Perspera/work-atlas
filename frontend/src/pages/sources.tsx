import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { hasPerm, useApp } from "../lib/store";
import { ConfirmDialog, Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel } from "../components/ui";
import WmsPanel from "../features/wms-download";
import { DmExecutorCard } from "../features/dm-executor-card";
import { ZoneNamesPanel } from "../features/zone-names";

interface SourceDir {
  path: string;
  ok: boolean;
}

interface SourcesData {
  dirs: SourceDir[];
  data_range: { min: string | null; max: string | null; days: number };
}

interface PartsImportState {
  state: "idle" | "running" | "done" | "error";
  imported: number;
  skipped: number;
  total_skus: number;
  error: string | null;
  source: string | null;
  started_at: string | null;
  finished_at: string | null;
}

interface PartsData {
  total_skus: number;
  priced_skus: number;
  zero_price_skus: number;
  updated_at: string | null;
  report_parts: number;
  matched_parts: number;
  unmatched_parts: number;
  unmatched_rows: { sku: string; lines: number }[];
  import: PartsImportState;
}

export default function SourcesPage() {
  const me = useApp((state) => state.me);
  const toast = useApp((state) => state.toast);
  const [zoneOpen, setZoneOpen] = useState(false);
  const [zoneDirty, setZoneDirty] = useState(false);
  const [partsBusy, setPartsBusy] = useState(false);
  const [pendingPartsFile, setPendingPartsFile] = useState<File | null>(null);
  const canPartsImport = hasPerm(me, "action.parts.import");
  const canManageExecutor = hasPerm(me, "action.users.manage");

  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["sources"],
    queryFn: () => api<SourcesData>("/api/sources"),
  });

  const parts = useQuery({
    queryKey: ["parts"],
    queryFn: () => api<PartsData>("/api/parts"),
    refetchInterval: (query) =>
      query.state.data?.import.state === "running" ? 2000 : false,
  });

  const importParts = async (file: File) => {
    setPartsBusy(true);
    try {
      const result = await api<{ started: boolean }>("/api/parts/import", { method: "POST", rawBody: file });
      toast(result?.started ? "已开始导入备件主数据，稍后自动刷新" : "导入已提交", "ok");
      void parts.refetch();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setPartsBusy(false);
    }
  };

  const partsData = parts.data;
  const partsImport = partsData?.import;
  const range = data?.data_range;

  return (
    <>
      <PageHead title="数据源" />

      {isLoading && <Loading />}
      {error && (
        <Empty
          text={(error as Error).message}
          action={<button className="btn btn-sm" onClick={() => void refetch()}>重试</button>}
        />
      )}

      {data && (
        <>
          <Panel
            title="数据覆盖范围"
            sub="发运/收货数据由 DM 同步接管；经销商、电池等本地文件已停止扫描，文件台账已下线。"
            actions={
              <button className="btn btn-sm" onClick={() => setZoneOpen(true)}>库区名称</button>
            }
          >
            <div className="small">
              发运数据覆盖：<b>{range?.min || "-"} ~ {range?.max || "-"}</b>（{range?.days || 0} 天）
            </div>
            {data.dirs.some((dir) => !dir.ok) && (
              <div className="small muted" style={{ marginTop: 6 }}>
                数据源目录当前不可达：
                {data.dirs.filter((dir) => !dir.ok).map((dir) => dir.path).join("、")}
              </div>
            )}
          </Panel>

          <div style={{ height: 14 }} />

          {canManageExecutor && (
            <>
              <DmExecutorCard />
              <div style={{ height: 14 }} />
            </>
          )}

          <Panel
            title="备件主数据（调拨价）"
            actions={
              <>
                {partsData && partsData.unmatched_rows.length > 0 && (
                  <button
                    className="btn btn-sm btn-ghost"
                    title="复制当前缺价 SKU 清单（编码、涉及行数）"
                    onClick={() => {
                      const text = ["备件编码,涉及行数", ...partsData.unmatched_rows.map((row) => `${row.sku},${row.lines}`)].join("\n");
                      void navigator.clipboard.writeText(text)
                        .then(() => toast("缺价 SKU 已复制", "ok"))
                        .catch(() => toast("复制失败，请手动选择复制", "err"));
                    }}
                  >
                    复制缺价 SKU
                  </button>
                )}
                {canPartsImport ? (
                  (partsBusy || partsImport?.state === "running") ? (
                    <span className="btn btn-sm" style={{ pointerEvents: "none", opacity: 0.6 }}>
                      {partsImport?.state === "running" ? "导入中…" : "提交中…"}
                    </span>
                  ) : (
                    <label className="btn btn-sm" style={{ cursor: "pointer" }}
                      title="上传备件主数据 xlsx（调拨价）；收货/上架金额 = 报表数量 × 主数据调拨价">
                      上传文件
                      <input
                        type="file"
                        accept=".xlsx,.xlsm"
                        style={{ display: "none" }}
                        onChange={(event) => {
                          const file = event.target.files?.[0];
                          event.target.value = "";
                          if (file) setPendingPartsFile(file);
                        }}
                      />
                    </label>
                  )
                ) : (
                  <span className="small muted">需要「导入备件主数据」权限</span>
                )}
              </>
            }
          >
            {parts.isLoading && <Loading />}
            {parts.error && (
              <Empty
                text={(parts.error as Error).message}
                action={<button className="btn btn-sm" onClick={() => void parts.refetch()}>重试</button>}
              />
            )}
            {partsData && (
              <>
                <KpiBand cols={4}>
                  <Kpi label="SKU 总数" value={num(partsData.total_skus)} sub={`零价 ${num(partsData.zero_price_skus)} 个`} />
                  <Kpi label="有单价" value={num(partsData.priced_skus)} />
                  <Kpi
                    label="单据缺价 SKU"
                    value={num(partsData.unmatched_parts)}
                    sub={`报表 ${num(partsData.report_parts)} 个 SKU，已匹配 ${num(partsData.matched_parts)}`}
                  />
                  <Kpi
                    label="最近导入"
                    value={partsData.updated_at ? partsData.updated_at.slice(0, 16) : "-"}
                    sub={
                      partsData.updated_at
                        ? partsImport?.state === "error"
                          ? "最近一次导入失败，当前为上次成功数据"
                          : partsImport?.state === "running"
                            ? "正在导入新主数据"
                            : "最近一次导入成功"
                        : partsImport?.state === "error"
                          ? "导入失败，还没有成功导入过主数据"
                          : partsImport?.state === "running"
                            ? "首次导入进行中"
                            : "还没有导入过主数据"
                    }
                  />
                </KpiBand>

                {partsImport?.state === "running" && (
                  <div className="small" style={{ marginTop: 10 }}>
                    正在导入：已写入 <b>{num(partsImport.imported)}</b> 行
                    {partsImport.source ? `（${partsImport.source}）` : ""}，完成后自动刷新。
                  </div>
                )}
                {partsImport?.state === "error" && (
                  <div className="small" style={{ marginTop: 10, color: "#c92a2a" }}>
                    导入失败：{partsImport.error || "未知错误"}
                  </div>
                )}
                {partsImport?.state === "done" && partsImport.finished_at && (
                  <div className="small muted" style={{ marginTop: 10 }}>
                    上次导入：{partsImport.finished_at} · 写入 {num(partsImport.imported)} 行
                    · 跳过 {num(partsImport.skipped)} 行
                  </div>
                )}

                {partsData.unmatched_rows.length > 0 && (
                  <div style={{ marginTop: 12 }}>
                    <div className="small muted" style={{ marginBottom: 6 }}>
                      缺价 SKU（按涉及行数倒序，最多列 20 个）：需要补进主数据后金额才会完整
                    </div>
                    <div className="table-wrap" style={{ maxHeight: 180 }}>
                      <table className="tbl">
                        <thead>
                          <tr>
                            <th>备件编码</th>
                            <th className="num">涉及行数</th>
                          </tr>
                        </thead>
                        <tbody>
                          {partsData.unmatched_rows.map((row) => (
                            <tr key={row.sku}>
                              <td className="mono">{row.sku}</td>
                              <td className="num">{num(row.lines)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}
              </>
            )}
          </Panel>

          <div style={{ height: 14 }} />

          <WmsPanel />

          {zoneOpen && (
            <Modal
              title="库区名称"
              wide
              dirty={zoneDirty}
              onClose={() => { setZoneOpen(false); setZoneDirty(false); }}
              footer={<button className="btn" onClick={() => { setZoneOpen(false); setZoneDirty(false); }}>关闭</button>}
            >
              <ZoneNamesPanel bare onDirtyChange={setZoneDirty} />
            </Modal>
          )}

          {pendingPartsFile && (
            <ConfirmDialog
              title="上传并覆盖备件主数据？"
              impact={`将上传「${pendingPartsFile.name}」并按备件编码覆盖现有主数据（${num(partsData?.total_skus || 0)} 个 SKU）。解析约需 2–3 分钟，导入期间不要重复提交。`}
              confirmLabel="开始导入"
              onCancel={() => setPendingPartsFile(null)}
              onConfirm={() => {
                const file = pendingPartsFile;
                setPendingPartsFile(null);
                void importParts(file);
              }}
            />
          )}

        </>
      )}
    </>
  );
}
