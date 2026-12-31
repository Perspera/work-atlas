import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";

import { Empty, Loading, Modal, PageHead, Panel, Seg } from "../../components/ui";
import { api } from "../../lib/api";
import { money, num } from "../../lib/format";
import { useApp } from "../../lib/store";
import { errText, shortTime, statusBadge } from "./shared";

export type PlanVersion = "v1.0" | "v1.5" | "v2.0";

const VERSION_LABEL: Record<PlanVersion, string> = {
  "v1.0": "V1.0 现行",
  "v1.5": "V1.5 预测版",
  "v2.0": "V2.0 多仓版",
};

/** 版本口径说明：只作为下拉的悬浮提示，不在表单里常驻成段。 */
const VERSION_HINT: Record<PlanVersion, string> = {
  "v1.0": "沿用现行 6 个月加权口径。",
  "v1.5": "历史需求预测 + 安全库存计算目标库存，再生成调拨建议。",
  "v2.0": "按 3 个总仓 → 10 个分仓统一分配，按覆盖率优先级；不做分仓间调拨。",
};

const BRANCHES = [
  "华南分仓", "华北分仓", "华东分仓", "华中分仓", "四川分仓",
  "云南分仓", "贵州分仓", "重庆分仓", "西北分仓", "新疆前置仓",
];

export default function BatchesPage({ versions = ["v1.0", "v1.5", "v2.0"] }: { versions?: PlanVersion[] }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState("");
  const [versionFilter, setVersionFilter] = useState<string>("all");
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [scopeFilter, setScopeFilter] = useState<string>("all");
  const toast = useApp((state) => state.toast);
  const runBase = "/plan/runs";
  const runs = useQuery({
    queryKey: ["plan", "runs", versions.join(",")],
    queryFn: async () => {
      const results = await Promise.all(
        versions.map((version) => api<any>(`/api/plan/runs?version=${encodeURIComponent(version)}&limit=200`)),
      );
      const rows = results
        .flatMap((result) => result.rows || [])
        .sort((a: any, b: any) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
      return { rows, total: results.reduce((sum, result) => sum + Number(result.total || 0), 0) };
    },
  });

  const meta = useQuery({
    queryKey: ["plan", "meta"],
    queryFn: () => api<any>("/api/plan/meta"),
  });
  const countsByStatus = (meta.data?.counts?.by_status || {}) as Record<string, number>;

  if (runs.isLoading) return <Loading text="正在加载计划批次" />;
  if (runs.error) return <Empty title="计划批次加载失败" hint={errText(runs.error)} />;

  const rows = runs.data?.rows || [];
  const keyword = q.trim().toLowerCase();
  const shown = keyword
    ? rows.filter((run: any) =>
        [run.period, run.warehouse, run.plan_version, run.status]
          .some((value) => String(value || "").toLowerCase().includes(keyword)),
      )
    : rows;
  const filtered = shown.filter((run: any) => {
    if (versionFilter !== "all" && String(run.plan_version || "v1.0") !== versionFilter) return false;
    if (statusFilter !== "all" && run.status !== statusFilter) return false;
    if (scopeFilter !== "all" && run.warehouse !== scopeFilter) return false;
    return true;
  });
  const hasFilter = Boolean(keyword) || statusFilter !== "all" || versionFilter !== "all" || scopeFilter !== "all";
  return (
    <>
      <PageHead title="计划批次" />

      <div className="todo-strip">
          <button type="button" className={`todo${statusFilter === "all" ? " is-active" : ""}`} onClick={() => setStatusFilter("all")}>
            <span className="t-label">全部批次</span>
            <span className="t-value">{num(rows.length)}<span>批</span></span>
          </button>
          <button type="button" className={`todo warn${statusFilter === "ready" ? " is-active" : ""}`} onClick={() => setStatusFilter("ready")}>
            <span className="t-label">计算完成</span>
            <span className="t-value">{num(countsByStatus.ready)}<span>批</span></span>
          </button>
          <button type="button" className={`todo${statusFilter === "computing" ? " is-active" : ""}`} onClick={() => setStatusFilter("computing")}>
            <span className="t-label">计算中</span>
            <span className="t-value">{num(countsByStatus.computing)}<span>批</span></span>
          </button>
          <button type="button" className={`todo fail${statusFilter === "failed" ? " is-active" : ""}`} onClick={() => setStatusFilter("failed")}>
            <span className="t-label">计算失败</span>
            <span className="t-value">{num(countsByStatus.failed)}<span>批</span></span>
          </button>
        </div>

      <div className="plan-toolbar">
        <Seg<string>
          items={[
            { key: "all", label: "全部", count: rows.length },
            ...versions.map((version) => ({
              key: version as string,
              label: version.toUpperCase(),
              count: rows.filter((run: any) => String(run.plan_version || "v1.0") === version).length,
            })),
          ]}
          value={versionFilter}
          onChange={setVersionFilter}
        />
        <div className="plan-toolbar-actions">
          <select
            className="input"
            value={statusFilter}
            onChange={(event) => setStatusFilter(event.target.value)}
            aria-label="状态筛选"
          >
            <option value="all">全部状态</option>
            <option value="draft">草稿</option>
            <option value="queued">排队中</option>
            <option value="computing">计算中</option>
            <option value="ready">计算完成</option>
            <option value="archived">已归档</option>
            <option value="failed">计算失败</option>
          </select>
          <select
            className="input"
            value={scopeFilter}
            onChange={(event) => setScopeFilter(event.target.value)}
            aria-label="范围筛选"
          >
            <option value="all">全部分仓</option>
            {BRANCHES.map((branch) => (
              <option key={branch} value={branch}>{branch}</option>
            ))}
          </select>
          <input
            className="input"
            placeholder="搜索计划期 / 仓库 / 版本 / 状态"
            value={q}
            onChange={(event) => setQ(event.target.value)}
          />
          <button
            className="btn"
            onClick={() => toast("列配置：计划期、范围、版本、状态、建议零件、金额、更新时间（演示）")}
          >
            列配置
          </button>
          <button className="btn btn-primary" onClick={() => setOpen(true)}>
            新建计划
          </button>
        </div>
      </div>

      {filtered.length === 0 ? (
        <Panel>
          <Empty
            title={hasFilter ? "没有匹配的计划批次" : "还没有计划批次"}
            hint={hasFilter ? "换个关键词或清空筛选。" : "先到“数据源”上传 ASN、库存、订单池、供应信息和价格表，再新建计划。"}
          />
          <div className="plan-empty-actions">
            <button className="btn" onClick={() => navigate("/plan/sources")}>
              去上传数据源
            </button>
            <button className="btn btn-primary" onClick={() => setOpen(true)}>
              新建计划
            </button>
          </div>
        </Panel>
      ) : (
        <Panel flush>
          <div className="tbl-wrap">
            <table className="tbl plan-batches">
              <thead>
                <tr>
                  <th>计划期</th>
                  <th>仓库</th>
                  <th>版本</th>
                  <th>状态</th>
                  <th className="num">建议零件</th>
                  <th className="num">建议数量</th>
                  <th className="num">总体积（m³）</th>
                  <th className="num">金额（万元）</th>
                  <th>创建时间</th>
                </tr>
              </thead>
              <tbody>
                {filtered.map((run: any) => (
                  <tr
                    key={run.id}
                    className="clickable"
                    onClick={() => navigate(`${runBase}/${run.id}`)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        navigate(`${runBase}/${run.id}`);
                      }
                    }}
                    role="button"
                    tabIndex={0}
                    title="进入计划详情"
                  >
                    <td>
                      <strong>{run.period}</strong>
                    </td>
                    <td>{run.warehouse}</td>
                    <td>
                      <span className={`plan-version-tag ${String(run.plan_version || "v1.0").replace(".", "-")}`}>
                        {run.plan_version || "v1.0"}
                      </span>
                    </td>
                    <td>
                      {statusBadge(run.status)}
                      {run.error ? (
                        <div className="muted plan-run-error" title={String(run.error)}>
                          {run.error}
                        </div>
                      ) : null}
                    </td>
                    <td className="num">{num(run.counts?.suggest_parts)}</td>
                    <td className="num">{num(run.counts?.suggest_qty)}</td>
                    <td className="num">{num(run.counts?.suggest_volume, 2)}</td>
                    <td className="num">{money(run.counts?.amount_wan)}</td>
                    <td className="muted">{shortTime(run.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
      )}

      {open && (
        <CreateRunModal
          versions={versions}
          onClose={() => setOpen(false)}
          onDone={(id) => {
            void queryClient.invalidateQueries({ queryKey: ["plan"] });
            navigate(`${runBase}/${id}`);
          }}
        />
      )}
    </>
  );
}

function CreateRunModal({
  versions,
  onClose,
  onDone,
}: {
  versions: PlanVersion[];
  onClose: () => void;
  onDone: (id: number) => void;
}) {
  const toast = useApp((state) => state.toast);
  const now = new Date();
  const [period, setPeriod] = useState(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`);
  const [note, setNote] = useState("");
  const [warehouses, setWarehouses] = useState<string[]>(["华南分仓"]);
  const [selectedVersion, setSelectedVersion] = useState<PlanVersion>(versions[0] || "v1.0");
  const isV2 = selectedVersion === "v2.0";
  const targets = isV2 ? ["ALL"] : warehouses;
  const toggleWarehouse = (name: string) => {
    setWarehouses((current) =>
      current.includes(name) ? current.filter((item) => item !== name) : [...current, name],
    );
  };
  const create = useMutation({
    mutationFn: async () => {
      const created: any[] = [];
      for (const warehouse of targets) {
        created.push(
          await api<any>("/api/plan/runs", {
            method: "POST",
            body: {
              period,
              warehouse,
              note,
              plan_version: selectedVersion,
              strategy: isV2 ? "coverage" : selectedVersion === "v1.5" ? "forecast" : "",
            },
          }),
        );
      }
      return created;
    },
    onSuccess: (runs) => {
      toast(`已创建 ${runs.length} 个计划批次，请确认源文件后计算`);
      onDone(runs[0].id);
      onClose();
    },
    onError: (error) => toast(errText(error), "err"),
  });

  return (
    <Modal
      title={`新建 ${VERSION_LABEL[selectedVersion]} 批次`}
      wide
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            取消
          </button>
          <button className="btn btn-primary" disabled={create.isPending || targets.length === 0} onClick={() => create.mutate()}>
            {create.isPending ? "创建中…" : "创建"}
          </button>
        </>
      }
    >
      {versions.length > 1 && (
        <div className="form-row">
          <label>计划版本</label>
          <select
            className="input"
            value={selectedVersion}
            title={VERSION_HINT[selectedVersion]}
            onChange={(event) => setSelectedVersion(event.target.value as PlanVersion)}
          >
            {versions.map((version) => (
              <option key={version} value={version}>
                {VERSION_LABEL[version]}
              </option>
            ))}
          </select>
        </div>
      )}
      <div className="form-row">
        <label>计划期</label>
        <input className="input" value={period} onChange={(event) => setPeriod(event.target.value)} placeholder="2026-12" />
      </div>
      <div className="form-row">
        <label>仓库</label>
        {isV2 ? (
          <input className="input" value="全部分仓（10 个）" disabled />
        ) : (
          <div className="plan-warehouse-block">
            <div style={{ display: "flex", gap: 6, marginBottom: 6 }}>
              <button type="button" className="btn" onClick={() => setWarehouses([...BRANCHES])}>全选</button>
              <button type="button" className="btn" onClick={() => setWarehouses([])}>清空</button>
            </div>
            <div className="plan-warehouse-picks">
              {BRANCHES.map((name) => (
                <label key={name} className="plan-warehouse-pick">
                  <input
                    type="checkbox"
                    checked={warehouses.includes(name)}
                    onChange={() => toggleWarehouse(name)}
                  />
                  {name}
                </label>
              ))}
            </div>
            <div className="muted" style={{ fontSize: 12, marginTop: 6 }}>
              已选 {warehouses.length} 个仓
            </div>
          </div>
        )}
      </div>
      <div className="form-row">
        <label>备注</label>
        <input className="input" value={note} onChange={(event) => setNote(event.target.value)} placeholder="可选" />
      </div>
    </Modal>
  );
}
