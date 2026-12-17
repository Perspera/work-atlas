import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { Empty, Loading, Modal } from "../components/ui";

interface PendingRow {
  order_date?: string | null;
  wms_no?: string | null;
  line_count?: number | null;
  dealer_short?: string | null;
  route?: string | null;
  zone?: string | null;
  doc_type?: string | null;
  qty?: number | null;
  amount?: number | null;
  status?: string | null;
  line_ref?: string | null;
}

interface PendingDetailData {
  date: string;
  lines: number;
  wms_groups: number;
  groups: number;
  amount: number | null;
  page: number;
  page_size: number;
  pages: number;
  rows: PendingRow[];
}

const PAGE_SIZE = 50;

/**
 * 待组波明细弹窗：对应 GET /api/coverage/pending-detail。
 * 旧版 web/app.js:2984 openPendingDetail 的 React 重写，口径与总览「待组波行数/金额」KPI 一致。
 */
export function PendingDetailModal({ date, onClose }: { date: string; onClose: () => void }) {
  const [page, setPage] = useState(1);
  const { data, isLoading, error } = useQuery({
    queryKey: ["pending-detail", date, page],
    queryFn: () =>
      api<PendingDetailData>("/api/coverage/pending-detail", {
        query: { date, page, page_size: PAGE_SIZE },
      }),
    staleTime: 0,
  });

  const summary = data
    ? `共 ${num(data.lines)} 行` +
      (data.amount === null || data.amount === undefined
        ? ""
        : ` · 金额 ${num(data.amount, 2)} 元`) +
      ` · ${num(data.wms_groups)} 个 WMS 单`
    : "";

  const footer = data ? (
    <div style={{ display: "flex", justifyContent: "flex-end", alignItems: "center", gap: 8 }}>
      <span className="small muted">
        第 {data.page}/{data.pages} 页
      </span>
      <button
        className="btn btn-sm"
        disabled={data.page <= 1}
        onClick={() => setPage((current) => Math.max(1, current - 1))}
      >
        上一页
      </button>
      <button
        className="btn btn-sm"
        disabled={data.page >= data.pages}
        onClick={() => setPage((current) => Math.min(data.pages, current + 1))}
      >
        下一页
      </button>
    </div>
  ) : undefined;

  return (
    <Modal
      title={`待组波明细 · ${data?.date || date}`}
      xl
      onClose={onClose}
      footer={footer}
      bodyClassName="pending-detail-modal"
    >
      {isLoading && <Loading text="加载待组波明细" />}
      {error && <div className="widget-error">{(error as Error).message}</div>}
      {data && (
        <div className="pending-detail-body">
          <div className="small muted pending-detail-summary">{summary}</div>
          {data.rows.length === 0 ? (
            <Empty text="这一天没有波次号为空的明细" />
          ) : (
            <div className="pending-detail-scroll">
              <table className="tbl">
                <thead>
                  <tr>
                    <th>订单日期</th>
                    <th>WMS单号</th>
                    <th>经销商</th>
                    <th>单据类型</th>
                    <th>线路</th>
                    <th className="num">行数</th>
                    <th className="num">数量</th>
                    <th className="num">金额(元)</th>
                  </tr>
                </thead>
                <tbody>
                  {data.rows.map((row, index) => (
                    <tr key={row.line_ref || `${row.wms_no || ""}-${index}`}>
                      <td>{row.order_date || "-"}</td>
                      <td>{row.wms_no || "-"}</td>
                      <td>{row.dealer_short || "-"}</td>
                      <td>{row.doc_type || "-"}</td>
                      <td>{row.route || "-"}</td>
                      <td className="num">{num(row.line_count, 0)}</td>
                      <td className="num">{num(row.qty, 0)}</td>
                      <td className="num">
                        {row.amount === null || row.amount === undefined ? "-" : num(row.amount, 2)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </Modal>
  );
}
