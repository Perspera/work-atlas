import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num, pct } from "../lib/format";
import { hasPerm, useApp } from "../lib/store";
import { Badge, Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel } from "../components/ui";

/* ------------------------------------------------------------------ 类型 */

interface BrandPack {
  name: string;
  numer: number;
  denom: number;
  rate: number | null;
  gap_pp: number | null;
  diff: number;
  ci_low: number | null;
  ci_high: number | null;
}

interface Pack {
  numer: number;
  denom: number;
  rate: number | null;
  target: number;
  gap_pp: number | null;
  diff: number;
  ci_low: number | null;
  ci_high: number | null;
}

interface DailyRow {
  date: string;
  lines: number;
  hq_denom: number;
  hq_numer: number;
  hq_rate: number | null;
  kc_denom: number;
  kc_numer: number;
  kc_rate: number | null;
  mix_rate: number | null;
  new_denom: number;
  new_numer: number;
  new_rate: number | null;
  bo_denom: number;
  bo_numer: number;
  bo_rate: number | null;
  /** 未成熟日的真实 BO 数：只用于逐日表展示，不进卡片与合计行 */
  bo_denom_all: number;
  bo_numer_all: number;
  mature: boolean;
}

interface OwnerRow {
  owner: string;
  e_denom: number;
  f_hit: number;
  new_denom: number;
  new_hit: number;
  bo_denom: number;
  bo_hit: number;
  lines: number;
}

interface ModeRow {
  mode: string;
  lines: number;
  /** 拦截率分母：仅非新品且通过公共剔除项的行，不能拿 lines 顶替 */
  denom: number;
  hit: number;
  /** 采购金额合计（元） */
  amount: number;
}

interface QualityRow {
  code: string;
  name: string;
  value: number;
  note: string;
  level: string;
}

interface Summary {
  ready: boolean;
  message?: string;
  data_date: string;
  month: string;
  export_date: string | null;
  today?: string;
  is_today?: boolean;
  source_kind?: string;
  source_file: string | null;
  pms_root?: string;
  loaded_at: string | null;
  latest_error: string | null;
  mature_until: string;
  line_count: number;
  window_lines: number;
  weights: { hq: number; kc: number };
  regular: {
    hq: BrandPack;
    kc: BrandPack;
    mix_rate: number | null;
    mix_gap_pp: number | null;
    /** 两个品牌差额直接相加：真正还差多少行 */
    mix_diff: number | null;
    /** 75/25 合成后的加权缺口，量纲不是行数 */
    mix_gap_lines: number | null;
    target: number;
  };
  newpart: Pack & {
    list_month?: string | null;
    list_months?: string[];
    list_count?: number;
    imported_at?: string | null;
    stale?: boolean;
  };
  bo: Pack & { mature_until: string };
  daily: DailyRow[];
  owners: OwnerRow[];
  modes: ModeRow[];
  quality: QualityRow[];
}

interface LineRow {
  submit_date: string;
  order_no: string;
  dealer_name: string;
  owner_name: string;
  part_code: string;
  part_name: string;
  order_type: string;
  satisfy_mode: string;
  satisfy_qty: number | null;
  qty: number | null;
  days_to_sale: number | null;
  brand_group: string;
  is_new: number;
  f_hit: number;
  h_hit: number;
}

interface LinePage {
  total: number;
  page: number;
  pages: number;
  size: number;
  rows: LineRow[];
}

interface DealerRow {
  dealer_code: string;
  dealer_name: string;
  region_group: string | null;
  owner: string | null;
  lines?: number;
}

/* ------------------------------------------------------------------ 小工具 */

/** 差值显示：负=已超额完成，正=还差多少行。 */
function diffText(value: number | null | undefined) {
  if (value === null || value === undefined || Number.isNaN(value)) return "-";
  const v = Math.round(value);
  return v === 0 ? "0" : v > 0 ? `差 ${num(v)}` : `多 ${num(-v)}`;
}

function rateCell(
  rate: number | null,
  denom: number,
  target?: number,
  title?: string,
  dim?: boolean
) {
  if (!denom) return <td className="num muted">-</td>;
  if (rate === null) return <td className="num muted">-</td>;
  const bad = !dim && target !== undefined && rate < target;
  return (
    <td
      className={"num" + (dim ? " muted" : "") + (bad ? " danger-fill" : "")}
      title={bad && target !== undefined ? `低于目标 ${pct(target, 1)}` : title}
    >
      {pct(rate, 2)}
    </td>
  );
}

/* ------------------------------------------------------------------ 页面 */

export default function MetricsPage() {
  const toast = useApp((state) => state.toast);
  const me = useApp((state) => state.me);
  const [scanning, setScanning] = useState(false);
  const pmsRef = useRef<HTMLInputElement>(null);
  const newpartRef = useRef<HTMLInputElement>(null);
  const [uploadingPms, setUploadingPms] = useState(false);
  const [importingNewpart, setImportingNewpart] = useState(false);
  // 上传时用的导出日；补录昨天的表必须能改，否则会被记成今天
  const [exportDate, setExportDate] = useState(() => {
    const now = new Date();
    const pad = (n: number) => String(n).padStart(2, "0");
    return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
  });
  // 支持 /metrics?miss=1 深链直接打开未拦截明细（也方便自动化截图核对）
  const [detail, setDetail] = useState<{ owner?: string; miss: boolean } | null>(() => {
    const search = new URLSearchParams(window.location.search);
    return search.has("miss") ? { miss: true } : null;
  });
  const [mapping, setMapping] = useState(() =>
    new URLSearchParams(window.location.search).has("map")
  );
  // 数据质量门禁与口径说明默认收进弹窗，不在页面上常驻（?qua=1 可直接打开，便于核对）
  const [qualify, setQualify] = useState(() =>
    new URLSearchParams(window.location.search).has("qua")
  );

  const summary = useQuery({
    queryKey: ["metrics", "summary"],
    queryFn: () => api<Summary>("/api/metrics/summary"),
  });

  const data = summary.data;

  const uploadPms = async (file: File) => {
    setUploadingPms(true);
    try {
      const result = await api<{ lines?: number; export_date?: string; message?: string }>(
        "/api/metrics/pms/upload",
        { method: "POST", rawBody: file, query: { export_date: exportDate } }
      );
      toast(
        `已上传并重算：${num(result.lines || 0)} 行（导出日 ${result.export_date || "-"}）`
      );
      await summary.refetch();
    } catch (err) {
      toast((err as Error).message || "上传失败", "err");
    } finally {
      setUploadingPms(false);
      if (pmsRef.current) pmsRef.current.value = "";
    }
  };

  const importNewpart = async (file: File) => {
    setImportingNewpart(true);
    try {
      const result = await api<{ count?: number; list_month?: string }>(
        "/api/metrics/newpart/import",
        { method: "POST", rawBody: file }
      );
      toast(
        `新品清单已更新：${num(result.count || 0)} 条（清单月份 ${result.list_month || "-"}）`
      );
      await summary.refetch();
    } catch (err) {
      toast((err as Error).message || "新品清单导入失败", "err");
    } finally {
      setImportingNewpart(false);
      if (newpartRef.current) newpartRef.current.value = "";
    }
  };

  const rescan = async () => {
    setScanning(true);
    try {
      const report = await api<{
        lines?: number;
        export_date?: string;
        downloaded?: boolean;
        picked?: boolean;
        skipped?: boolean;
        message?: string;
      }>("/api/metrics/download", { method: "POST" });
      if (report.skipped) {
        toast(report.message || "没有发现新的导出文件", "warn");
      } else {
        const prefix = report.picked ? "发现新导出，已入库重算" : "已重算";
        toast(
          `${prefix}：${num(report.lines || 0)} 行（导出日 ${report.export_date || "-"}）${
            report.message ? "　" + report.message : ""
          }`
        );
      }
      await summary.refetch();
    } catch (err) {
      toast((err as Error).message || "重新计算失败", "err");
    } finally {
      setScanning(false);
    }
  };

  const head = (
    <PageHead
      title="指标监控"
      sub={
        data && data.ready
          ? `数据日 ${data.data_date}　导出日 ${data.export_date || "-"}　本月窗口 ${num(
              data.window_lines
            )} 行　明细 ${num(data.line_count)} 行`
          : "非新品拦截率 · 新品拦截率 · BO 订单七天满足率"
      }
    >
      {me && hasPerm(me, "action.metrics.dealer_map") && (
        <button className="btn" onClick={() => setMapping(true)}>
          负责人映射
        </button>
      )}
      {me && hasPerm(me, "action.metrics.newpart_import") && (
        <>
          <input
            ref={newpartRef}
            type="file"
            accept=".xlsx,.xlsm,.csv"
            style={{ display: "none" }}
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) void importNewpart(file);
            }}
          />
          <button
            className="btn"
            onClick={() => newpartRef.current?.click()}
            disabled={importingNewpart}
          >
            {importingNewpart ? "导入中…" : "导入新品清单"}
          </button>
        </>
      )}
      {me && hasPerm(me, "action.metrics.pms_upload") && (
        <>
          <input
            ref={pmsRef}
            type="file"
            accept=".xlsx"
            style={{ display: "none" }}
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) void uploadPms(file);
            }}
          />
          <input
            className="input"
            type="date"
            value={exportDate}
            max={data?.today}
            title="这份导出实际是哪天的数据（默认今天）"
            onChange={(event) => setExportDate(event.target.value)}
            style={{ width: 150 }}
          />
          <button
            className="btn"
            onClick={() => pmsRef.current?.click()}
            disabled={uploadingPms}
          >
            {uploadingPms ? "上传中…" : "上传派单监控表"}
          </button>
        </>
      )}
      <button className="btn" onClick={() => void rescan()} disabled={scanning}>
        {scanning ? "计算中…" : "重新计算"}
      </button>
    </PageHead>
  );

  if (summary.isLoading) {
    return (
      <>
        {head}
        <Panel title="指标监控">
          <Loading text="正在读取 PMS 导出" />
        </Panel>
      </>
    );
  }

  if (summary.isError) {
    return (
      <>
        {head}
        <Panel title="指标监控读取失败">
          <Empty
            title="接口报错，不是 pms_root 配置问题"
            hint={(summary.error as Error)?.message || "请稍后重试或联系管理员。"}
            action={
              <button className="btn" onClick={() => void summary.refetch()}>
                重试
              </button>
            }
          />
        </Panel>
      </>
    );
  }

  if (!data || !data.ready) {
    return (
      <>
        {head}
        <Panel title="还没有数据">
          <Empty text={data?.message || "没能读到 PMS 导出，请检查 config.json 的 pms_root。"} />
        </Panel>
      </>
    );
  }

  const regular = data.regular;
  const bo = data.bo;
  const newpart = data.newpart;
  const monthDir = (() => {
    const m = /^(\d{4})-(\d{2})$/.exec(data.month || "");
    return m ? `${m[1]}年${Number(m[2])}月` : "yyyy年M月";
  })();
  const todayDir = (() => {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(data.today || "");
    return m ? `${Number(m[2])}月${Number(m[3])}日` : "M月D日";
  })();
  // rate 为 null 表示分母为 0（本月无数据），不能当成 0% 判不达标
  const regularOk = regular.mix_rate === null || regular.mix_rate >= regular.target;
  const newOk = newpart.rate === null || newpart.rate >= newpart.target;
  const boOk = bo.rate === null || bo.rate >= bo.target;
  const newPartBad = Boolean(newpart.stale) || !newpart.list_count;

  const totals = data.daily.reduce(
    (acc, row) => {
      acc.hq_denom += row.hq_denom;
      acc.hq_numer += row.hq_numer;
      acc.kc_denom += row.kc_denom;
      acc.kc_numer += row.kc_numer;
      acc.new_denom += row.new_denom;
      acc.new_numer += row.new_numer;
      acc.bo_denom += row.bo_denom;
      acc.bo_numer += row.bo_numer;
      acc.lines += row.lines;
      return acc;
    },
    {
      hq_denom: 0,
      hq_numer: 0,
      kc_denom: 0,
      kc_numer: 0,
      new_denom: 0,
      new_numer: 0,
      bo_denom: 0,
      bo_numer: 0,
      lines: 0,
    }
  );

  const modeTotal = data.modes.reduce(
    (acc, row) => {
      acc.lines += row.lines;
      acc.denom += row.denom;
      acc.hit += row.hit;
      acc.amount += row.amount || 0;
      return acc;
    },
    { lines: 0, denom: 0, hit: 0, amount: 0 }
  );

  return (
    <>
      {head}

      <KpiBand cols={4}>
        <Kpi
          label="非新品拦截率（75/25）"
          value={pct(regular.mix_rate, 2)}
          sub={
            <>
              目标 {pct(regular.target, 1)} · {diffText(regular.mix_diff)} 行　
              <span className="muted">
                （事业部 {pct(regular.hq.rate, 2)}｜凯程 {pct(regular.kc.rate, 2)}）
              </span>
              　<span className="muted" title="75/25 合成后的加权缺口，量纲不是行数">
                加权缺口 {diffText(regular.mix_gap_lines)}
              </span>
            </>
          }
          warn={!regularOk}
        />
        <Kpi
          label="新品拦截率"
          value={
            newPartBad ? (
              <span className="muted">{pct(newpart.rate, 2)}</span>
            ) : (
              pct(newpart.rate, 2)
            )
          }
          sub={
            <>
              目标 {pct(newpart.target, 1)} · {diffText(newpart.diff)} 行　
              <span className="muted">
                （{num(newpart.numer)} / {num(newpart.denom)}）
              </span>
              　<span className="muted">
                清单 {newpart.list_month || "-"}（{num(newpart.list_count || 0)} 种）
              </span>
            </>
          }
          warn={!newPartBad && !newOk}
        />
        <Kpi
          label="BO 订单七天满足率"
          value={pct(bo.rate, 2)}
          sub={
            <>
              目标 {pct(bo.target, 1)} · {diffText(bo.diff)} 行　
              <span className="muted">
                （{num(bo.numer)} / {num(bo.denom)}，成熟至 {data.mature_until}）
              </span>
            </>
          }
          warn={!boOk}
        />
        <Kpi
          label="本期明细行"
          value={num(data.window_lines)}
          sub={
            <>
              全库 {num(data.line_count)} 行　
              <span className="muted">（采集于 {data.loaded_at || "-"}）</span>
            </>
          }
        />
      </KpiBand>

      {!data.is_today && (
        <div className="banner warn">
          <span>
            今天（{data.today || "-"}）的派单监控表还没到，当前显示 {data.export_date || "-"} 的导出数据。
          </span>
          {me && hasPerm(me, "action.metrics.pms_upload") && (
            <button
              className="btn btn-sm"
              onClick={() => pmsRef.current?.click()}
              disabled={uploadingPms}
            >
              {uploadingPms ? "上传中…" : "上传今天的表"}
            </button>
          )}
        </div>
      )}

      {newPartBad && (
        <div className="banner warn">
          <span>
            {newpart.list_count
              ? `新品清单停在 ${
                  newpart.list_month || "-"
                }，与数据月 ${data.month} 不一致，新品相关数据已置灰。`
              : "还没有导入新品清单，新品相关数据已置灰。"}
          </span>
          {me && hasPerm(me, "action.metrics.newpart_import") && (
            <button
              className="btn btn-sm"
              onClick={() => newpartRef.current?.click()}
              disabled={importingNewpart}
            >
              {importingNewpart ? "导入中…" : "导入新品清单"}
            </button>
          )}
        </div>
      )}

      <div
        className="muted"
        style={{ margin: "-4px 2px 12px" }}
        title={`当天取数：把 PMS 导出的《派单监控表.xlsx》放进 Z 盘 ${data.pms_root || "pms_root"}\\${monthDir}\\${todayDir}\\，或点右上「上传派单监控表」（只存服务器本机）后点「重新计算」入库。`}
      >
        当前数据源：<code>{data.source_file || "-"}</code>
        {data.source_kind === "upload" ? "（本机上传）" : data.source_kind === "z" ? "（Z 盘）" : ""}
      </div>

      <Panel
        title="按负责人"
        flush
      >
        <div className="table-wrap">
          <table className="tbl metrics-compact" style={{ minWidth: 900 }}>
            <thead>
              <tr>
                <th>负责人</th>
                <th className="num">非新品·分母</th>
                <th className="num">拦截</th>
                <th className="num" title="分母 < 30 的行照常算拦截率，但置灰且不参与达标判定">拦截率</th>
                <th className="num">新品·分母</th>
                <th className="num">新品·拦截</th>
                <th className="num" title="分母 < 30 的行照常算拦截率，但置灰且不参与达标判定">新品·拦截率</th>
                <th className="num" title={`只统计提交日 ≤ ${data.mature_until} 的成熟订单；分母 < 10 置灰且不参与达标判定`}>BO·分母</th>
                <th className="num">BO·分子</th>
                <th className="num" title={`只统计提交日 ≤ ${data.mature_until} 的成熟订单`}>BO·七天满足率</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {data.owners.map((row) => (
                <tr key={row.owner}>
                  <td>{row.owner}</td>
                  <td className="num">{num(row.e_denom)}</td>
                  <td className="num">{num(row.f_hit)}</td>
                  {rateCell(
                    row.f_hit / row.e_denom,
                    row.e_denom,
                    regular.target,
                    row.e_denom < 30
                      ? `分母 ${num(row.e_denom)} < 30，样本不足，不参与达标判定`
                      : undefined,
                    row.e_denom < 30
                  )}
                  <td className={"num" + (newPartBad ? " muted" : "")}>
                    {num(row.new_denom)}
                  </td>
                  <td className={"num" + (newPartBad ? " muted" : "")}>
                    {num(row.new_hit)}
                  </td>
                  {rateCell(
                    row.new_hit / row.new_denom,
                    row.new_denom,
                    newpart.target,
                    row.new_denom < 30
                      ? `分母 ${num(row.new_denom)} < 30，样本不足，不参与达标判定`
                      : undefined,
                    newPartBad || row.new_denom < 30
                  )}
                  <td className="num">{num(row.bo_denom)}</td>
                  <td className="num">{num(row.bo_hit)}</td>
                  {rateCell(
                    row.bo_hit / row.bo_denom,
                    row.bo_denom,
                    bo.target,
                    row.bo_denom < 10
                      ? `分母 ${num(row.bo_denom)} < 10，样本不足，不参与达标判定`
                      : undefined,
                    row.bo_denom < 10
                  )}
                  <td>
                    <button
                      className="btn btn-sm"
                      onClick={() => setDetail({ owner: row.owner, miss: true })}
                    >
                      明细
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Panel>

      <Panel
        title="每日指标（按提交日期）"
        flush
        actions={
          <>
            <button className="btn" onClick={() => setQualify(true)}>
              质量与口径
            </button>
            <button className="btn" onClick={() => setDetail({ miss: true })}>
              查看未拦截明细
            </button>
          </>
        }
      >
        <div className="table-wrap" style={{ maxHeight: 460 }}>
          <table className="tbl tbl-sticky metrics-compact" style={{ minWidth: 920 }}>
            <thead>
              <tr>
                <th>提交日期</th>
                <th className="num">事业部·分母</th>
                <th className="num">事业部·拦截</th>
                <th className="num">事业部·拦截率</th>
                <th className="num">凯程·分母</th>
                <th className="num">凯程·拦截</th>
                <th className="num">凯程·拦截率</th>
                <th
                  className="num"
                  title={`事业部与凯程按 ${Math.round(data.weights.hq * 100)}/${Math.round(
                    data.weights.kc * 100
                  )} 合成`}
                >
                  汇总拦截率
                </th>
                <th className="num">新品·分母</th>
                <th className="num">新品·拦截</th>
                <th className="num">新品·拦截率</th>
                <th className="num">BO·分母</th>
                <th className="num">BO·满足</th>
                <th className="num">BO·七天满足率</th>
              </tr>
            </thead>
            <tbody>
              {data.daily.map((row) => {
                return (
                  <tr key={row.date}>
                    <td>{row.date}</td>
                    <td className="num">{num(row.hq_denom)}</td>
                    <td className="num">{num(row.hq_numer)}</td>
                    {rateCell(row.hq_rate, row.hq_denom, regular.target)}
                    <td className="num">{num(row.kc_denom)}</td>
                    <td className="num">{num(row.kc_numer)}</td>
                    {rateCell(row.kc_rate, row.kc_denom, regular.target)}
                    {rateCell(row.mix_rate, row.hq_denom + row.kc_denom, regular.target)}
                    <td className={"num" + (newPartBad ? " muted" : "")}>
                      {num(row.new_denom)}
                    </td>
                    <td className={"num" + (newPartBad ? " muted" : "")}>
                      {num(row.new_numer)}
                    </td>
                    {rateCell(row.new_rate, row.new_denom, newpart.target, undefined, newPartBad)}
                    {row.mature ? (
                      <>
                        <td className="num">{num(row.bo_denom)}</td>
                        <td className="num">{num(row.bo_numer)}</td>
                        {rateCell(row.bo_rate, row.bo_denom, bo.target)}
                      </>
                    ) : (
                      <>
                        <td className="num muted">{num(row.bo_denom_all)}</td>
                        <td className="num muted">{num(row.bo_numer_all)}</td>
                        {rateCell(
                          row.bo_denom_all ? row.bo_numer_all / row.bo_denom_all : null,
                          row.bo_denom_all,
                          bo.target,
                          `未成熟（提交日 > ${data.mature_until}），不计入 BO 卡片与合计`,
                          true
                        )}
                      </>
                    )}
                  </tr>
                );
              })}
            </tbody>
            <tfoot>
              <tr>
                <td>合计</td>
                <td className="num">{num(totals.hq_denom)}</td>
                <td className="num">{num(totals.hq_numer)}</td>
                {rateCell(regular.hq.rate, regular.hq.denom, regular.target)}
                <td className="num">{num(totals.kc_denom)}</td>
                <td className="num">{num(totals.kc_numer)}</td>
                {rateCell(regular.kc.rate, regular.kc.denom, regular.target)}
                {rateCell(
                  regular.mix_rate,
                  totals.hq_denom + totals.kc_denom,
                  regular.target
                )}
                <td className={"num" + (newPartBad ? " muted" : "")}>
                  {num(totals.new_denom)}
                </td>
                <td className={"num" + (newPartBad ? " muted" : "")}>
                  {num(totals.new_numer)}
                </td>
                {rateCell(newpart.rate, newpart.denom, newpart.target, undefined, newPartBad)}
                <td className="num">{num(totals.bo_denom)}</td>
                <td className="num">{num(totals.bo_numer)}</td>
                {rateCell(bo.rate, bo.denom, bo.target)}
              </tr>
            </tfoot>
          </table>
        </div>
      </Panel>

      <Panel
        title="满足方式分布"
        flush
      >
        <div className="table-wrap">
          <table className="tbl" style={{ minWidth: 760 }}>
            <thead>
              <tr>
                <th>满足方式</th>
                <th className="num">行数</th>
                <th className="num">行数占比</th>
                <th className="num">金额（万元）</th>
                <th className="num">金额占比</th>
                <th className="num" title="中心库/总部BO 算未拦截，空白不进分母">算作拦截</th>
                <th className="num" title="分母只含非新品且通过公共剔除项的行">
                  分母内拦截率
                </th>
              </tr>
            </thead>
            <tbody>
              {data.modes.map((row) => (
                <tr key={row.mode}>
                  <td>{row.mode}</td>
                  <td className="num">{num(row.lines)}</td>
                  <td className="num muted">
                    {modeTotal.lines ? pct(row.lines / modeTotal.lines, 2) : "-"}
                  </td>
                  <td className="num">{modeTotal.amount ? num(row.amount / 10000, 2) : "-"}</td>
                  <td className="num muted">
                    {modeTotal.amount ? pct(row.amount / modeTotal.amount, 2) : "-"}
                  </td>
                  <td className="num">{num(row.hit)}</td>
                  <td className="num muted">{row.denom ? pct(row.hit / row.denom, 1) : "-"}</td>
                </tr>
              ))}
            </tbody>
            <tfoot>
              <tr>
                <td>合计</td>
                <td className="num">{num(modeTotal.lines)}</td>
                <td className="num">100.00%</td>
                <td className="num">{num(modeTotal.amount / 10000, 2)}</td>
                <td className="num">100.00%</td>
                <td className="num">{num(modeTotal.hit)}</td>
                <td className="num">
                  {modeTotal.denom ? pct(modeTotal.hit / modeTotal.denom, 1) : "-"}
                </td>
              </tr>
            </tfoot>
          </table>
        </div>
      </Panel>

      {qualify && (
        <Modal wide title="数据质量门禁与口径说明" onClose={() => setQualify(false)}>
          <div className="muted" style={{ marginBottom: 8 }}>
            这些是每期都要看的口径体检项，INFO 为政策剔除项，WARN 需要有人处理。
          </div>
          <div className="table-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th>编号</th>
                  <th>检查项</th>
                  <th className="num">本期</th>
                  <th>级别</th>
                  <th>说明</th>
                </tr>
              </thead>
              <tbody>
                {data.quality.map((row) => (
                  <tr key={row.code}>
                    <td>{row.code}</td>
                    <td>{row.name}</td>
                    <td className="num">{num(row.value)}</td>
                    <td>
                      <Badge kind={row.level === "WARN" ? "warn" : undefined}>{row.level}</Badge>
                    </td>
                    <td className="muted">{row.note}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="muted" style={{ margin: "16px 0 6px" }}>
            口径说明 · 与源表公式逐条等价，差异只来自「部分满足拆行」是否保留（保留）
          </div>
          <ul style={{ margin: 0, paddingLeft: 18, lineHeight: 1.85 }}>
            <li>
              <b>非新品拦截率</b>：分母 = 常规订单行剔除 VOR/SR、受控件、经销商关闭、满足方式空白；
              分子 = 分母内且「满足方式属本地配送中心四种之一 + 采购数量 = 满足数量 + 销售时间 −
              提交日期 ≤ 1 天」。事业部与凯程分别计算后按 {Math.round(data.weights.hq * 100)}/
              {Math.round(data.weights.kc * 100)} 合成，目标 {pct(regular.target, 1)}。
            </li>
            <li>
              <b>新品拦截率</b>：同样的分母口径但只取新品明细命中的件号，分子要求「本地配送中心满足 +
              数量一致 + 1 天内」，目标 {pct(newpart.target, 1)}。
            </li>
            <li>
              <b>新品清单维护</b>：每期在新品明细里维护一次（右上「导入新品清单」，CSV/XLSX 均可，整表替换）。
              清单月份与数据月不一致时，新品相关数值整体置灰并提示，避免旧清单被当成当月口径。
            </li>
            <li>
              <b>BO 订单七天满足率</b>：分母 = 跨日订单（销售时间 − 提交日期 &gt; 1 天）且满足方式不是中心库、
              不为空白、未关闭、非受控；分子 = 其中 7 个自然日内满足的。只统计提交日 ≤ {data.mature_until}{" "}
              的成熟订单，目标 {pct(bo.target, 1)}。
            </li>
            <li>
              <b>满足差额</b> = 分母 × 目标 − 分子，负数表示已经超额，正数表示还差多少行。
            </li>
          </ul>
        </Modal>
      )}

      {detail && (
        <LineDetail
          owner={detail.owner}
          onlyMiss={detail.miss}
          onClose={() => setDetail(null)}
        />
      )}
      {mapping && <DealerMapping onClose={() => setMapping(false)} />}
    </>
  );
}

/* ------------------------------------------------------------------ 明细抽屉 */

function LineDetail({
  owner,
  onlyMiss,
  onClose,
}: {
  owner?: string;
  onlyMiss: boolean;
  onClose: () => void;
}) {
  const [page, setPage] = useState(1);
  const [miss, setMiss] = useState(onlyMiss);

  const rows = useQuery({
    queryKey: ["metrics", "lines", owner, miss, page],
    queryFn: () =>
      api<LinePage>("/api/metrics/lines", {
        query: { owner, miss: miss ? 1 : 0, page, size: 50 },
      }),
  });

  const data = rows.data;

  return (
    <Modal
      wide
      title={`订单明细${owner ? ` · ${owner}` : ""}`}
      onClose={onClose}
      footer={
        <>
          <span className="muted">
            共 {num(data?.total || 0)} 行 / 第 {data?.page || 1} / {data?.pages || 1} 页
          </span>
          <button className="btn" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
            上一页
          </button>
          <button
            className="btn"
            disabled={!data || page >= data.pages}
            onClick={() => setPage((p) => p + 1)}
          >
            下一页
          </button>
        </>
      }
    >
      <div style={{ marginBottom: 10 }}>
        <label className="check">
          <input
            type="checkbox"
            checked={miss}
            onChange={(event) => {
              setMiss(event.target.checked);
              setPage(1);
            }}
          />
          只看未拦截
        </label>
      </div>
      {rows.isLoading ? (
        <Loading />
      ) : rows.isError ? (
        <Empty
          title="明细读取失败"
          hint={(rows.error as Error)?.message || "请稍后重试。"}
          action={
            <button className="btn" onClick={() => void rows.refetch()}>
              重试
            </button>
          }
        />
      ) : !data || !data.rows.length ? (
        <Empty text="没有符合条件的明细" />
      ) : (
        <div className="table-wrap" style={{ maxHeight: 420 }}>
          <table className="tbl" style={{ minWidth: 1060 }}>
            <thead>
              <tr>
                <th>提交日</th>
                <th>订单号</th>
                <th>备件编码</th>
                <th>满足方式</th>
                <th className="num">数量</th>
                <th className="num">满足数量</th>
                <th className="num">间隔天</th>
                <th>结果</th>
                <th>负责人</th>
                <th>经销商</th>
                <th>名称</th>
              </tr>
            </thead>
            <tbody>
              {data.rows.map((row, index) => {
                const hit = row.is_new ? row.h_hit : row.f_hit;
                return (
                  <tr key={`${row.order_no}-${row.part_code}-${index}`}>
                    <td>{row.submit_date}</td>
                    <td>{row.order_no}</td>
                    <td>{row.part_code || "-"}</td>
                    <td>{row.satisfy_mode || <span className="muted">空白</span>}</td>
                    <td className="num">{num(row.qty)}</td>
                    <td className="num">{num(row.satisfy_qty)}</td>
                    <td className="num">{row.days_to_sale === null ? "-" : num(row.days_to_sale)}</td>
                    <td>
                      {hit ? <Badge kind="ok">已拦截</Badge> : <Badge kind="warn">未拦截</Badge>}
                    </td>
                    <td>{row.owner_name}</td>
                    <td title={row.dealer_name}>{row.dealer_name || "-"}</td>
                    <td title={row.part_name}>{row.part_name || "-"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </Modal>
  );
}


/* ------------------------------------------------------------------ 负责人映射 */

interface RegionStat {
  region_group: string;
  total: number;
  unmapped: number;
}

function DealerMapping({ onClose }: { onClose: () => void }) {
  const toast = useApp((state) => state.toast);
  const [keyword, setKeyword] = useState("");
  const [debouncedKeyword, setDebouncedKeyword] = useState("");
  const [region, setRegion] = useState("");
  const [onlyUnmapped, setOnlyUnmapped] = useState(false);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [regionDraft, setRegionDraft] = useState<Record<string, string>>({});
  const [picked, setPicked] = useState<Record<string, boolean>>({});
  const [bulkOwner, setBulkOwner] = useState("");

  // 搜索框每敲一个字符都会触发一次全表扫的 CTE 查询，必须防抖
  useEffect(() => {
    const timer = setTimeout(() => setDebouncedKeyword(keyword), 300);
    return () => clearTimeout(timer);
  }, [keyword]);

  // 筛选条件变了就清空勾选：picked 跨条件残留会让批量操作提交到看不见的行
  useEffect(() => {
    setPicked({});
  }, [debouncedKeyword, region, onlyUnmapped]);

  const list = useQuery({
    queryKey: ["metrics", "dealers", debouncedKeyword, region, onlyUnmapped],
    queryFn: () =>
      api<{
        rows: DealerRow[];
        regions: RegionStat[];
        total: number;
        unmapped: number;
        filtered_total: number;
        filtered_unmapped: number;
        truncated: boolean;
      }>("/api/metrics/dealers", {
        query: {
          q: debouncedKeyword,
          region,
          unmapped: onlyUnmapped ? "1" : "0",
        },
      }),
  });

  const rows = list.data?.rows ?? [];
  const regions = list.data?.regions ?? [];
  const pickedCodes = rows.filter((row) => picked[row.dealer_code]).map((row) => row.dealer_code);
  const allPicked = rows.length > 0 && pickedCodes.length === rows.length;

  const rowDirty = (row: DealerRow) => {
    const ownerNow = (draft[row.dealer_code] ?? row.owner ?? "").trim();
    const regionNow = (regionDraft[row.dealer_code] ?? row.region_group ?? "").trim();
    return ownerNow !== (row.owner ?? "").trim() || regionNow !== (row.region_group ?? "").trim();
  };
  const dirtyRows = rows.filter(rowDirty);

  const save = async (row: DealerRow, quiet = false) => {
    const owner = (draft[row.dealer_code] ?? row.owner ?? "").trim();
    const regionGroup = (regionDraft[row.dealer_code] ?? row.region_group ?? "").trim();
    try {
      await api("/api/metrics/dealers", {
        method: "PUT",
        body: {
          dealer_code: row.dealer_code,
          dealer_name: row.dealer_name,
          region_group: regionGroup,
          owner,
        },
      });
      if (!quiet) {
        toast(`已保存 ${row.dealer_name || row.dealer_code} → ${owner || "未分配"}`);
        setDraft((prev) => {
          const next = { ...prev };
          delete next[row.dealer_code];
          return next;
        });
        setRegionDraft((prev) => {
          const next = { ...prev };
          delete next[row.dealer_code];
          return next;
        });
        await list.refetch();
      }
      return true;
    } catch (err) {
      toast((err as Error).message || "保存失败", "err");
      return false;
    }
  };

  // 弹窗里改了多行区域组/负责人时，逐个点行内按钮容易漏改，给一个「保存全部」
  const saveAll = async () => {
    const targets = rows.filter(rowDirty);
    if (!targets.length) {
      toast("没有需要保存的改动");
      return;
    }
    let done = 0;
    for (const row of targets) {
      if (await save(row, true)) done += 1;
    }
    setDraft({});
    setRegionDraft({});
    await list.refetch();
    toast(done ? `已保存 ${done} 处改动` : "保存失败", done ? "ok" : "err");
  };

  const bulkByPicked = async () => {
    if (!pickedCodes.length) {
      toast("请先勾选要批量处理的经销商", "err");
      return;
    }
    try {
      const res = await api<{ updated: number; owner: string }>("/api/metrics/dealers/bulk", {
        method: "PUT",
        body: { codes: pickedCodes, owner: bulkOwner },
      });
      toast(`已把 ${res.updated} 家经销商设为「${res.owner}」`);
      setPicked({});
      setDraft({});
      setRegionDraft({});
      await list.refetch();
    } catch (err) {
      toast((err as Error).message || "批量保存失败", "err");
    }
  };

  const bulkByRegion = async () => {
    if (!region) {
      toast("请先选择区域组，再整组批量调整", "err");
      return;
    }
    try {
      const res = await api<{ updated: number; owner: string }>("/api/metrics/dealers/bulk", {
        method: "PUT",
        body: { region, owner: bulkOwner, only_unmapped: onlyUnmapped },
      });
      toast(`已把该区域组 ${res.updated} 家经销商设为「${res.owner}」`);
      setPicked({});
      setDraft({});
      setRegionDraft({});
      await list.refetch();
    } catch (err) {
      toast((err as Error).message || "批量保存失败", "err");
    }
  };

  const regionLabel = (code: string) =>
    code === "__blank__" ? "未归组" : code || "全部区域组";

  return (
    <Modal
      xl
      title="经销商负责人映射"
      onClose={onClose}
      footer={
        <span className="muted">
          改动立即生效，重新计算后负责人维度自动更新；全部 {num(list.data?.total ?? 0)} 家，
          未映射 {num(list.data?.unmapped ?? 0)} 家
        </span>
      }
    >
      <div
        style={{
          display: "flex",
          gap: 8,
          alignItems: "center",
          flexWrap: "wrap",
          marginBottom: 10,
        }}
      >
        <input
          className="input"
          placeholder="搜索经销商编码 / 名称 / 负责人"
          value={keyword}
          onChange={(event) => setKeyword(event.target.value)}
          style={{ width: 260 }}
        />
        <select
          className="input"
          value={region}
          onChange={(event) => setRegion(event.target.value)}
          style={{ width: 210 }}
        >
          <option value="">全部区域组</option>
          {regions.map((item) => (
            <option key={item.region_group} value={item.region_group}>
              {regionLabel(item.region_group)}（{item.total}，未映射 {item.unmapped}）
            </option>
          ))}
        </select>
        <label className="check" style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
          <input
            type="checkbox"
            checked={onlyUnmapped}
            onChange={(event) => setOnlyUnmapped(event.target.checked)}
          />
          只看未映射
        </label>
        <span className="muted">
          共 {num(list.data?.filtered_total ?? 0)} 家
          {list.data?.truncated
            ? `（仅列出前 ${num(rows.length)} 家，请用搜索或区域组缩小范围）`
            : ""}
        </span>
      </div>

      <div
        style={{
          display: "flex",
          gap: 8,
          alignItems: "center",
          flexWrap: "wrap",
          marginBottom: 10,
          padding: "8px 10px",
          background: "#f7f8fa",
          borderRadius: 6,
        }}
      >
        <span>批量设为</span>
        <input
          className="input"
          placeholder="负责人姓名，留空=设为未分配"
          value={bulkOwner}
          onChange={(event) => setBulkOwner(event.target.value)}
          style={{ width: 220 }}
        />
        <button
          className="btn btn-sm"
          onClick={() => void bulkByPicked()}
          disabled={!pickedCodes.length}
        >
          应用到勾选（{pickedCodes.length}）
        </button>
        <button className="btn btn-sm" onClick={() => void bulkByRegion()} disabled={!region}>
          应用到本区域组{onlyUnmapped ? "未映射" : "全部"}
        </button>
        <span style={{ flex: 1 }} />
        <button
          className="btn btn-primary btn-sm"
          onClick={() => void saveAll()}
          disabled={!dirtyRows.length}
          title="把表格里改动过区域组或负责人的行一次性保存"
        >
          保存全部改动（{dirtyRows.length}）
        </button>
      </div>

      {list.isLoading ? (
        <Loading />
      ) : list.isError ? (
        <Empty
          title="经销商列表读取失败"
          hint={(list.error as Error)?.message || "请稍后重试。"}
          action={
            <button className="btn" onClick={() => void list.refetch()}>
              重试
            </button>
          }
        />
      ) : !rows.length ? (
        <Empty text="没有匹配的经销商" />
      ) : (
        <div className="table-wrap mapping-wrap" style={{ maxHeight: "calc(88vh - 330px)" }}>
          <datalist id="metrics-region-options">
            {regions
              .filter((item) => item.region_group !== "__blank__")
              .map((item) => (
                <option key={item.region_group} value={item.region_group} />
              ))}
          </datalist>
          {/* 固定列宽 + 名称列自适应省略：弹窗内不再横向滚动，保存按钮始终可见 */}
          <table className="tbl mapping-table" style={{ width: "100%", tableLayout: "fixed" }}>
            <colgroup>
              <col style={{ width: 40 }} />
              <col style={{ width: 116 }} />
              <col />
              <col style={{ width: 168 }} />
              <col style={{ width: 92 }} />
              <col style={{ width: 152 }} />
              <col style={{ width: 78 }} />
            </colgroup>
            <thead>
              <tr>
                <th>
                  <input
                    type="checkbox"
                    checked={allPicked}
                    onChange={(event) =>
                      setPicked(
                        event.target.checked
                          ? Object.fromEntries(rows.map((row) => [row.dealer_code, true]))
                          : {}
                      )
                    }
                  />
                </th>
                <th>经销商编码</th>
                <th>经销商名称</th>
                <th>区域组</th>
                <th className="num">本月行数</th>
                <th>负责人</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => {
                const missing = !(row.owner || "").trim();
                const dirty = rowDirty(row);
                return (
                  <tr key={row.dealer_code} className={missing ? "danger-row" : undefined}>
                    <td>
                      <input
                        type="checkbox"
                        checked={Boolean(picked[row.dealer_code])}
                        onChange={(event) =>
                          setPicked((prev) => ({ ...prev, [row.dealer_code]: event.target.checked }))
                        }
                      />
                    </td>
                    <td>{row.dealer_code}</td>
                    <td
                      title={row.dealer_name}
                      style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                    >
                      {row.dealer_name}
                    </td>
                    <td>
                      <input
                        className="input"
                        list="metrics-region-options"
                        value={regionDraft[row.dealer_code] ?? row.region_group ?? ""}
                        placeholder="未归组"
                        onChange={(event) =>
                          setRegionDraft((prev) => ({
                            ...prev,
                            [row.dealer_code]: event.target.value,
                          }))
                        }
                        style={{ width: "100%" }}
                      />
                    </td>
                    <td className="num muted">{row.lines ? num(row.lines) : "-"}</td>
                    <td>
                      <input
                        className="input"
                        value={draft[row.dealer_code] ?? row.owner ?? ""}
                        placeholder={missing ? "未映射" : ""}
                        onChange={(event) =>
                          setDraft((prev) => ({ ...prev, [row.dealer_code]: event.target.value }))
                        }
                        style={{ width: "100%" }}
                      />
                    </td>
                    <td>
                      <button
                        className={dirty ? "btn btn-primary btn-sm" : "btn btn-sm"}
                        onClick={() => void save(row)}
                        title={dirty ? "保存这一行的改动" : "未改动"}
                      >
                        保存
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </Modal>
  );
}
