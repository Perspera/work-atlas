import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";

import { Empty, Loading, Modal, PageHead, Panel } from "../../components/ui";
import { api } from "../../lib/api";
import { money, num } from "../../lib/format";
import { hasPerm, useApp } from "../../lib/store";
import { errText, shortTime, statusBadge } from "./shared";
import PlanTabs from "./PlanTabs";

export type PlanVersion = "v1.0" | "v1.5" | "v2.0";

const VERSION_LABEL: Record<PlanVersion, string> = {
  "v1.0": "V1.0 现行",
  "v1.5": "V1.5 预测版",
  "v2.0": "V2.0 多仓版",
};

const BRANCHES = [
  "华南分仓", "华北分仓", "华东分仓", "华中分仓", "四川分仓",
  "云南分仓", "贵州分仓", "重庆分仓", "西北分仓", "新疆前置仓",
];

export default function BatchesPage({ versions = ["v1.0", "v1.5"] }: { versions?: PlanVersion[] }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const me = useApp((state) => state.me);
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState("");
  const canUseV15 = hasPerm(me, "page.plan.v15");
  const visibleVersions = versions.filter((version) => version !== "v1.5" || canUseV15);
  const effectiveVersions = visibleVersions.length ? visibleVersions : ["v1.0" as PlanVersion];
  const isV2Only = effectiveVersions.length === 1 && effectiveVersions[0] === "v2.0";
  const runBase = isV2Only ? "/plan/v2/runs" : "/plan/runs";
  const runs = useQuery({
    queryKey: ["plan", "runs", effectiveVersions.join(",")],
    queryFn: async () => {
      const results = await Promise.all(
        effectiveVersions.map((version) => api<any>(`/api/plan/runs?version=${encodeURIComponent(version)}&limit=200`)),
      );
      const rows = results
        .flatMap((result) => result.rows || [])
        .sort((a: any, b: any) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
      return { rows, total: results.reduce((sum, result) => sum + Number(result.total || 0), 0) };
    },
  });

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
  return (
    <>
      <PageHead
        title={isV2Only ? "分仓调拨 V2 · 计划批次" : "计划批次"}
        sub={
          isV2Only
            ? "V2.0 多仓批次独立审核与导出；网络总览、模型与参数在 V2 功能内维护。"
            : "按计划期管理 V1 批次；新建后进入详情提交审核，审核通过后发布。"
        }
      />
      {!isV2Only && <PlanTabs />}
      <div className="plan-toolbar">
        <div className="muted">
          {isV2Only ? VERSION_LABEL["v2.0"] : "V1 计划"} · 共 {num(runs.data?.total ?? rows.length)} 个批次；点击行进入详情。
        </div>
        <div className="plan-toolbar-actions">
          <input
            className="input"
            placeholder="搜索计划期 / 仓库 / 版本 / 状态"
            value={q}
            onChange={(event) => setQ(event.target.value)}
          />
          {isV2Only && (
            <button className="btn" onClick={() => void runs.refetch()}>
              刷新
            </button>
          )}
          <button className="btn btn-primary" onClick={() => setOpen(true)}>
            新建计划
          </button>
        </div>
      </div>

      {shown.length === 0 ? (
        <Panel>
          <Empty
            title={keyword ? "没有匹配的计划批次" : "还没有计划批次"}
            hint={keyword ? "换个关键词，或清空搜索。" : "先到“数据源”上传 ASN、库存、订单池、供应信息和价格表，再新建计划。"}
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
                {shown.map((run: any) => (
                  <tr
                    key={run.id}
                    className="clickable"
                    onClick={() => navigate(`${runBase}/${run.id}`)}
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
          versions={effectiveVersions}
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
            value={selectedVersion}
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
        <input value={period} onChange={(event) => setPeriod(event.target.value)} placeholder="2026-12" />
      </div>
      <div className="form-row">
        <label>仓库</label>
        {isV2 ? (
          <input value="全部分仓（10 个）" disabled />
        ) : (
          <>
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
              已选 {warehouses.length} 个仓；可一次创建多个分仓批次。
            </div>
          </>
        )}
      </div>
      <div className="form-row">
        <label>备注</label>
        <input value={note} onChange={(event) => setNote(event.target.value)} placeholder="可选" />
      </div>
      <p className="muted" style={{ fontSize: 12 }}>
        {isV2
          ? "V2.0 按 3 个总仓 → 10 个分仓统一分配，按覆盖率优先级；不做分仓间调拨。"
          : selectedVersion === "v1.5"
            ? "V1.5 用历史需求预测 + 安全库存计算目标库存，再生成调拨建议。"
            : "V1.0 沿用现行 6 个月加权口径。"}
      </p>
    </Modal>
  );
}
