import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { hasPerm, useApp } from "../lib/store";
import { Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel } from "../components/ui";
import WmsPanel from "../features/wms-download";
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
  const [partsBusy, setPartsBusy] = useState(false);
  const canPartsImport = hasPerm(me, "action.parts.import");

  const { data, isLoading, error } = useQuery({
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
      {error && <Empty text={(error as Error).message} />}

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

          <Panel
            title="备件主数据（调拨价）"
            actions={
              canPartsImport ? (
                <label className="btn btn-sm" style={{ cursor: "pointer" }}
                  title="上传备件主数据 xlsx（调拨价）；收货/上架金额 = 报表数量 × 主数据调拨价">
                  {partsBusy ? "提交中…" : partsImport?.state === "running" ? "导入中…" : "上传文件"}
                  <input
                    type="file"
                    accept=".xlsx,.xlsm"
                    style={{ display: "none" }}
                    onChange={(event) => {
                      const file = event.target.files?.[0];
                      event.target.value = "";
                      if (file) void importParts(file);
                    }}
                  />
                </label>
              ) : (
                <span className="small muted">需要「导入备件主数据」权限</span>
              )
            }
          >
            {parts.isLoading && <Loading />}
            {parts.error && <Empty text={(parts.error as Error).message} />}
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
                    value={partsData.updated_at ? partsData.updated_at.slice(5, 16) : "-"}
                    sub={partsImport?.state === "done" ? "最近一次导入成功" : "还没有导入过主数据"}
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
              onClose={() => setZoneOpen(false)}
              footer={<button className="btn" onClick={() => setZoneOpen(false)}>关闭</button>}
            >
              <ZoneNamesPanel bare />
            </Modal>
          )}

        </>
      )}
    </>
  );
}
