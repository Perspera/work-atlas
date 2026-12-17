import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num, pct } from "../lib/format";
import { Kpi, KpiBand, Loading, PageHead, Panel, Seg } from "../components/ui";
import { WidgetGrid, usePageLayout } from "../features/dashboard";

/* ------------------------------------------------------------------ 类型 */

interface EscapeMode {
  mode: string | null;
  rows: number;
  share: number | null;
  amount: number;
  amount_share: number | null;
  local: boolean;
  rate: number | null;
  miss_rows: number;
  miss_share: number | null;
}

interface EscapeBucket {
  label: string;
  skus: number;
  rows: number;
}

interface EscapeTop {
  code: string;
  name: string;
  rows: number;
}

interface EscapeData {
  ready: boolean;
  date: string;
  start: string;
  end: string;
  target_regular: number;
  target_new: number;
  kpi: {
    base: number;
    hit: number;
    rate: number;
    escape: number;
    sku: number;
    dealers: number;
    orders: number;
    top10_share: number;
  };
  modes: EscapeMode[];
  escape_modes: { mode: string; rows: number }[];
  buckets: EscapeBucket[];
  top: EscapeTop[];
}

interface LineRow {
  order_no: string;
  dealer_code: string;
  dealer_name: string;
  region_group: string;
  part_code: string;
  part_name: string;
  brand_group: string;
  owner_name: string | null;
  submit_date: string;
  satisfy_mode: string | null;
  qty: number;
  amount: number;
  days_to_sale: number | null;
}

interface LinePage {
  rows: LineRow[];
  total: number;
  page: number;
  pages: number;
  size: number;
}

interface DealerRow {
  dealer_code: string;
  dealer_name: string;
  region_group: string;
  rows: number;
  parts: number;
  orders: number;
  amount: number;
  avg_days: number | null;
  top_mode: string | null;
}

interface PartRow {
  part_code: string;
  part_name: string;
  rows: number;
  dealers: number;
  orders: number;
  amount: number;
  avg_days: number | null;
  top_mode: string | null;
}

interface ModeRow {
  mode: string;
  rows: number;
  sku: number;
  dealers: number;
  amount: number;
  share: number | null;
}

interface AggPage<T> {
  dim: string;
  total: number;
  page: number;
  pages: number;
  size: number;
  rows: T[];
}

interface AmountData {
  buckets: { bucket: string; rows: number; sku: number; dealers: number; amount: number }[];
  dealer_top: { dealer_code: string; dealer_name: string; rows: number; amount: number }[];
  part_top: { part_code: string; part_name: string; rows: number; amount: number }[];
}

type Dim = "detail" | "dealer" | "part" | "mode" | "amount";

const PAGE_SIZE = 20;

function modeName(mode: string | null) {
  return mode && mode.trim() ? mode : "（空）";
}

function Pager({
  page,
  pages,
  onPage,
}: {
  page: number;
  pages: number;
  onPage: (page: number) => void;
}) {
  return (
    <div className="pager">
      <button className="btn btn-sm" disabled={page <= 1} onClick={() => onPage(page - 1)}>
        上一页
      </button>
      <span className="muted small">
        第 {page} / {pages} 页 · 每页 {PAGE_SIZE} 行
      </span>
      <button className="btn btn-sm" disabled={page >= pages} onClick={() => onPage(page + 1)}>
        下一页
      </button>
    </div>
  );
}

export default function MetricsEscapePage() {
  const escape = useQuery({
    queryKey: ["metrics-escape"],
    queryFn: () => api<EscapeData>("/api/metrics/escape"),
  });
  const data = escape.data;
  const board = usePageLayout("metrics_escape");

  const [dim, setDim] = useState<Dim>("detail");
  const [owner, setOwner] = useState("");
  const [brand, setBrand] = useState("");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);

  const filters = (search: URLSearchParams) => {
    if (owner.trim()) search.set("owner", owner.trim());
    if (brand.trim()) search.set("brand", brand.trim());
    if (query.trim()) search.set("q", query.trim());
  };

  const lines = useQuery({
    queryKey: ["metrics-escape-lines", owner, brand, page, query],
    queryFn: () => {
      const search = new URLSearchParams({ miss: "1", page: String(page), size: String(PAGE_SIZE) });
      filters(search);
      return api<LinePage>(`/api/metrics/lines?${search.toString()}`);
    },
    enabled: dim === "detail",
  });

  const groups = useQuery({
    queryKey: ["metrics-escape-agg", dim, owner, brand, page, query],
    queryFn: () => {
      const search = new URLSearchParams({ dim, page: String(page), size: String(PAGE_SIZE) });
      filters(search);
      return api<AggPage<DealerRow & PartRow & ModeRow>>(`/api/metrics/escape/agg?${search.toString()}`);
    },
    enabled: dim === "dealer" || dim === "part" || dim === "mode",
  });

  const amount = useQuery({
    queryKey: ["metrics-escape-amount", owner, brand, query],
    queryFn: () => {
      const search = new URLSearchParams({ dim: "amount" });
      filters(search);
      return api<AmountData>(`/api/metrics/escape/agg?${search.toString()}`);
    },
    enabled: dim === "amount",
  });

  if (escape.isLoading) {
    return (
      <div className="page">
        <PageHead title="本地拦截分析" />
        <Loading text="正在读取拦截结果" />
      </div>
    );
  }
  if (escape.error) {
    return (
      <div className="page">
        <PageHead title="本地拦截分析" />
        <div className="empty">加载失败：{(escape.error as Error).message}</div>
      </div>
    );
  }
  if (!data || !data.kpi.base) {
    return (
      <div className="page">
        <PageHead title="本地拦截分析" sub="按业务口径统计，本期暂无数据" />
        <div className="empty">本期还没有可分析的明细。</div>
      </div>
    );
  }

  const kpi = data.kpi;

  const resetPage = () => setPage(1);

  const filterBar = (
    <div className="toolbar" style={{ marginBottom: 8 }}>
      <input
        className="input"
        style={{ width: 150 }}
        placeholder="负责人"
        value={owner}
        onChange={(event) => {
          setOwner(event.target.value);
          resetPage();
        }}
      />
      <input
        className="input"
        style={{ width: 130 }}
        placeholder="品牌"
        value={brand}
        onChange={(event) => {
          setBrand(event.target.value);
          resetPage();
        }}
      />
      <input
        className="input"
        style={{ width: 230 }}
        placeholder="订单号 / 经销商 / 零件编码或名称"
        value={query}
        onChange={(event) => {
          setQuery(event.target.value);
          resetPage();
        }}
      />
    </div>
  );

  const detail = (
    <div>
      {filterBar}
      <div className="table-wrap" style={{ maxHeight: 460 }}>
        <table className="tbl metric-detail" style={{ minWidth: 980 }}>
          <colgroup>
            <col style={{ width: 80 }} />
            <col style={{ width: 94 }} />
            <col />
            <col style={{ width: 160 }} />
            <col />
            <col style={{ width: 72 }} />
            <col style={{ width: 46 }} />
            <col style={{ width: 146 }} />
            <col style={{ width: 32 }} />
            <col style={{ width: 72 }} />
            <col style={{ width: 72 }} />
          </colgroup>
          <thead>
            <tr>
              <th>提交日期</th>
              <th>订单号</th>
              <th>经销商</th>
              <th>零件编码</th>
              <th>零件名称</th>
              <th>品牌</th>
              <th>负责人</th>
              <th>满足方式</th>
              <th className="num">行数</th>
              <th className="num">金额（元）</th>
              <th className="num">距销售天数</th>
            </tr>
          </thead>
          <tbody>
            {(lines.data?.rows || []).length === 0 && (
              <tr>
                <td colSpan={11}>
                  <div className="empty">{lines.isLoading ? "加载中…" : "没有符合条件的数据"}</div>
                </td>
              </tr>
            )}
            {(lines.data?.rows || []).map((row, index) => (
              <tr key={`${row.order_no}-${row.part_code}-${index}`}>
                <td>{row.submit_date}</td>
                <td className="mono" title={row.order_no}>{row.order_no}</td>
                <td title={`${row.dealer_name} · ${row.region_group}`}>{row.dealer_name}</td>
                <td className="mono" title={row.part_code}>{row.part_code}</td>
                <td title={row.part_name}>{row.part_name}</td>
                <td>{row.brand_group}</td>
                <td>{row.owner_name || "-"}</td>
                <td title={modeName(row.satisfy_mode)}>{modeName(row.satisfy_mode)}</td>
                <td className="num">{num(row.qty)}</td>
                <td className="num">{num(row.amount)}</td>
                <td className="num">{row.days_to_sale === null ? "-" : num(row.days_to_sale)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <Pager page={page} pages={lines.data?.pages || 1} onPage={setPage} />
    </div>
  );

  const aggRows = (groups.data?.rows || []) as (DealerRow & PartRow & ModeRow)[];
  const aggPager = <Pager page={page} pages={groups.data?.pages || 1} onPage={setPage} />;

  const dealerTable = (
    <div>
      {filterBar}
      <div className="table-wrap" style={{ maxHeight: 460 }}>
        <table className="tbl metric-detail">
          <colgroup>
            <col style={{ width: 100 }} />
            <col />
            <col style={{ width: 112 }} />
            <col style={{ width: 72 }} />
            <col style={{ width: 72 }} />
            <col style={{ width: 64 }} />
            <col style={{ width: 84 }} />
            <col style={{ width: 86 }} />
            <col style={{ width: 140 }} />
          </colgroup>
          <thead>
            <tr>
              <th>经销商编码</th>
              <th>经销商</th>
              <th>区域组</th>
              <th className="num">未拦截行</th>
              <th className="num">涉及 SKU</th>
              <th className="num">订单数</th>
              <th className="num">金额（元）</th>
              <th className="num">平均距销售天</th>
              <th>主要满足方式</th>
            </tr>
          </thead>
          <tbody>
            {aggRows.length === 0 && (
              <tr>
                <td colSpan={9}>
                  <div className="empty">{groups.isLoading ? "加载中…" : "没有符合条件的数据"}</div>
                </td>
              </tr>
            )}
            {aggRows.map((row) => (
              <tr key={row.dealer_code}>
                <td className="mono">{row.dealer_code}</td>
                <td title={row.dealer_name}>{row.dealer_name}</td>
                <td>{row.region_group || "-"}</td>
                <td className="num">{num(row.rows)}</td>
                <td className="num">{num(row.parts)}</td>
                <td className="num">{num(row.orders)}</td>
                <td className="num">{num(row.amount)}</td>
                <td className="num">{row.avg_days === null ? "-" : num(row.avg_days, 1)}</td>
                <td>{modeName(row.top_mode)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {aggPager}
    </div>
  );

  const partTable = (
    <div>
      {filterBar}
      <div className="table-wrap" style={{ maxHeight: 460 }}>
        <table className="tbl metric-detail">
          <colgroup>
            <col style={{ width: "19%" }} />
            <col style={{ width: "22%" }} />
            <col style={{ width: "8%" }} />
            <col style={{ width: "9%" }} />
            <col style={{ width: "7.5%" }} />
            <col style={{ width: "10%" }} />
            <col style={{ width: "9%" }} />
            <col style={{ width: "15.5%" }} />
          </colgroup>
          <thead>
            <tr>
              <th>零件编码</th>
              <th>零件名称</th>
              <th className="num">未拦截行</th>
              <th className="num">涉及经销商</th>
              <th className="num">订单数</th>
              <th className="num">金额（元）</th>
              <th className="num">平均距销售天</th>
              <th>主要满足方式</th>
            </tr>
          </thead>
          <tbody>
            {aggRows.length === 0 && (
              <tr>
                <td colSpan={8}>
                  <div className="empty">{groups.isLoading ? "加载中…" : "没有符合条件的数据"}</div>
                </td>
              </tr>
            )}
            {aggRows.map((row) => (
              <tr key={row.part_code}>
                <td className="mono" title={row.part_code}>{row.part_code}</td>
                <td title={row.part_name}>{row.part_name}</td>
                <td className="num">{num(row.rows)}</td>
                <td className="num">{num(row.dealers)}</td>
                <td className="num">{num(row.orders)}</td>
                <td className="num">{num(row.amount)}</td>
                <td className="num">{row.avg_days === null ? "-" : num(row.avg_days, 1)}</td>
                <td>{modeName(row.top_mode)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {aggPager}
    </div>
  );

  const modeTable = (
    <div>
      {filterBar}
      <div className="table-wrap" style={{ maxHeight: 460 }}>
        <table className="tbl metric-detail">
          <colgroup>
            <col style={{ width: "26%" }} />
            <col style={{ width: "9%" }} />
            <col style={{ width: "26%" }} />
            <col style={{ width: "11%" }} />
            <col style={{ width: "13%" }} />
            <col style={{ width: "15%" }} />
          </colgroup>
          <thead>
            <tr>
              <th>满足方式</th>
              <th className="num">未拦截行</th>
              <th>行占比</th>
              <th className="num">涉及 SKU</th>
              <th className="num">涉及经销商</th>
              <th className="num">金额（元）</th>
            </tr>
          </thead>
          <tbody>
            {aggRows.length === 0 && (
              <tr>
                <td colSpan={6}>
                  <div className="empty">{groups.isLoading ? "加载中…" : "没有符合条件的数据"}</div>
                </td>
              </tr>
            )}
            {aggRows.map((row) => (
              <tr key={row.mode}>
                <td title={modeName(row.mode)}>{modeName(row.mode)}</td>
                <td className="num">{num(row.rows)}</td>
                <td>
                  <span className="share-cell">
                    <span className="share-bar"><i style={{ width: `${Math.min(100, Number(row.share || 0) * 100)}%` }} /></span>
                    <em>{pct(row.share, 1)}</em>
                  </span>
                </td>
                <td className="num">{num(row.sku)}</td>
                <td className="num">{num(row.dealers)}</td>
                <td className="num">{num(row.amount)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {aggPager}
    </div>
  );

  const amountView = (
    <div>
      {filterBar}
      {amount.isLoading && <Loading />}
      {amount.data && (
        <div className="grid cols-2">
          <div>
            <div className="muted small" style={{ marginBottom: 6 }}>按经销商 · 金额 Top10</div>
            <table className="tbl metric-detail">
              <colgroup>
                <col />
                <col style={{ width: 68 }} />
                <col style={{ width: 92 }} />
              </colgroup>
              <thead>
                <tr>
                  <th>经销商</th>
                  <th className="num">未拦截行</th>
                  <th className="num">金额（元）</th>
                </tr>
              </thead>
              <tbody>
                {amount.data.dealer_top.map((row) => (
                  <tr key={row.dealer_code}>
                    <td title={row.dealer_name}>{row.dealer_name}</td>
                    <td className="num">{num(row.rows)}</td>
                    <td className="num">{num(row.amount)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div>
            <div className="muted small" style={{ marginBottom: 6 }}>按零件 · 金额 Top10</div>
            <table className="tbl metric-detail">
              <colgroup>
                <col style={{ width: 168 }} />
                <col />
                <col style={{ width: 68 }} />
                <col style={{ width: 92 }} />
              </colgroup>
              <thead>
                <tr>
                  <th>零件编码</th>
                  <th>零件名称</th>
                  <th className="num">未拦截行</th>
                  <th className="num">金额（元）</th>
                </tr>
              </thead>
              <tbody>
                {amount.data.part_top.map((row) => (
                  <tr key={row.part_code}>
                    <td className="mono" title={row.part_code}>{row.part_code}</td>
                    <td title={row.part_name}>{row.part_name}</td>
                    <td className="num">{num(row.rows)}</td>
                    <td className="num">{num(row.amount)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
  const TAB_VIEWS: Record<Dim, React.ReactNode> = {
    detail,
    dealer: dealerTable,
    part: partTable,
    mode: modeTable,
    amount: amountView,
  };

  return (
    <div className="page">
      <PageHead
        title="本地拦截分析"
        sub={`数据日 ${data.date} · 统计区间 ${data.start} ~ ${data.end}`}
      />

      <KpiBand cols={5}>
        <Kpi
          label="本地拦截率"
          value={pct(kpi.rate, 2)}
          sub={`目标 ${pct(data.target_regular, 1)}`}
          warn={kpi.rate < data.target_regular}
        />
        <Kpi label="未拦截行数" value={num(kpi.escape)} unit="行" warn={kpi.escape > 0} />
        <Kpi label="涉及 SKU" value={num(kpi.sku)} unit="个" />
        <Kpi label="Top10 占比" value={pct(kpi.top10_share, 1)} />
        <Kpi label="涉及经销商" value={num(kpi.dealers)} unit="家" />
      </KpiBand>

      <div className="plan-note">非新品行、本地配送中心无可用库存，记作未拦截；明细为统计区间全部行。</div>

      <Panel title="满足方式分布" flush>
        <div className="table-wrap">
          <table className="tbl metric-detail">
            <colgroup>
              <col style={{ width: "30%" }} />
              <col style={{ width: "10%" }} />
              <col style={{ width: "12%" }} />
              <col style={{ width: "14%" }} />
              <col style={{ width: "12%" }} />
              <col style={{ width: "10%" }} />
              <col style={{ width: "12%" }} />
            </colgroup>
            <thead>
              <tr>
                <th>满足方式</th>
                <th className="num">行数</th>
                <th className="num">行数占比</th>
                <th className="num">金额（元）</th>
                <th className="num">金额占比</th>
                <th className="num">未拦截行</th>
                <th className="num">未拦截占比</th>
              </tr>
            </thead>
            <tbody>
              {data.modes.map((item) => (
                <tr key={item.mode || "(blank)"}>
                  <td title={modeName(item.mode)}>{modeName(item.mode)}</td>
                  <td className="num">{num(item.rows)}</td>
                  <td className="num">{pct(item.share, 1)}</td>
                  <td className="num">{num(item.amount)}</td>
                  <td className="num">{pct(item.amount_share, 1)}</td>
                  <td className="num">{num(item.miss_rows)}</td>
                  <td className="num">{pct(item.miss_share, 1)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Panel>

      <Panel
        title="未拦截明细"
        actions={
          <Seg<Dim>
            items={[
              { key: "part", label: "按备件" },
              { key: "dealer", label: "按经销商" },
              { key: "mode", label: "按满足方式" },
              { key: "amount", label: "按金额" },
              { key: "detail", label: "明细", count: lines.data?.total ?? kpi.escape },
            ]}
            value={dim}
            onChange={(key) => {
              setDim(key);
              setPage(1);
            }}
          />
        }
        flush
      >
        {TAB_VIEWS[dim]}
      </Panel>

      <Panel bare>
        {board.isLoading && <Loading />}
        {board.data && <WidgetGrid layout={board.data.layout} date={data.date} />}
      </Panel>
    </div>
  );
}
