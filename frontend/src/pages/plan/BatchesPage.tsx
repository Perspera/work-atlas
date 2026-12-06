import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";

import { Empty, Loading, Modal, Panel } from "../../components/ui";
import { api } from "../../lib/api";
import { money, num } from "../../lib/format";
import { useApp } from "../../lib/store";
import { errText, shortTime, statusBadge } from "./shared";

export default function BatchesPage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const runs = useQuery({
    queryKey: ["plan", "runs"],
    queryFn: () => api<any>("/api/plan/runs"),
  });

  if (runs.isLoading) return <Loading text="正在加载计划批次" />;
  if (runs.error) return <Empty title="计划批次加载失败" hint={errText(runs.error)} />;

  const rows = runs.data?.rows || [];
  return (
    <>
      <div className="plan-toolbar">
        <div className="muted">
          共 {num(runs.data?.total ?? rows.length)} 个批次；点击行进入详情，先上传源文件再计算。
        </div>
        <div>
          <button className="btn" onClick={() => void runs.refetch()}>
            刷新
          </button>
          <button className="btn primary" onClick={() => setOpen(true)}>
            新建计划
          </button>
        </div>
      </div>

      {rows.length === 0 ? (
        <Panel>
          <Empty
            title="还没有计划批次"
            hint="先到“数据源”上传 ASN、库存、订单池、供应信息和价格表，再新建计划。"
          />
          <div className="plan-empty-actions">
            <button className="btn" onClick={() => navigate("/plan/sources")}>
              去上传数据源
            </button>
            <button className="btn primary" onClick={() => setOpen(true)}>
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
                  <th>状态</th>
                  <th className="num">建议零件</th>
                  <th className="num">建议数量</th>
                  <th className="num">总体积（m³）</th>
                  <th className="num">金额（万元）</th>
                  <th>创建时间</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((run: any) => (
                  <tr
                    key={run.id}
                    className="clickable"
                    onClick={() => navigate(`/plan/runs/${run.id}`)}
                    title="进入计划详情"
                  >
                    <td>
                      <strong>{run.period}</strong>
                    </td>
                    <td>{run.warehouse}</td>
                    <td>{statusBadge(run.status)}</td>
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
          onClose={() => setOpen(false)}
          onDone={(id) => {
            void queryClient.invalidateQueries({ queryKey: ["plan"] });
            navigate(`/plan/runs/${id}`);
          }}
        />
      )}
    </>
  );
}

function CreateRunModal({ onClose, onDone }: { onClose: () => void; onDone: (id: number) => void }) {
  const toast = useApp((state) => state.toast);
  const now = new Date();
  const [period, setPeriod] = useState(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`);
  const [note, setNote] = useState("");
  const create = useMutation({
    mutationFn: () =>
      api<any>("/api/plan/runs", {
        method: "POST",
        body: { period, warehouse: "华南分仓", note },
      }),
    onSuccess: (run) => {
      toast("计划批次已创建，请确认源文件后计算");
      onDone(run.id);
      onClose();
    },
    onError: (error) => toast(errText(error), "err"),
  });

  return (
    <Modal
      title="新建计划批次"
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            取消
          </button>
          <button className="btn primary" disabled={create.isPending} onClick={() => create.mutate()}>
            {create.isPending ? "创建中…" : "创建"}
          </button>
        </>
      }
    >
      <div className="form-row">
        <label>计划期</label>
        <input value={period} onChange={(event) => setPeriod(event.target.value)} placeholder="2026-12" />
      </div>
      <div className="form-row">
        <label>仓库</label>
        <input value="华南分仓（AWH03）" disabled />
      </div>
      <div className="form-row">
        <label>备注</label>
        <input value={note} onChange={(event) => setNote(event.target.value)} placeholder="可选" />
      </div>
      <p className="muted" style={{ fontSize: 12 }}>
        v1 只开放华南分仓；其他分仓在 v2 推广。创建前请先在“数据源”上传 ASN、库存、订单池、供应信息与价格表。
      </p>
    </Modal>
  );
}
