import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Empty, Kpi, KpiBand, Loading, PageHead, Panel } from "../../../components/ui";
import { api } from "../../../lib/api";
import { num, pct } from "../../../lib/format";
import { hasPerm, useApp } from "../../../lib/store";
import { errText } from "../shared";

function metricsOf(raw: unknown): any {
  try {
    return raw ? JSON.parse(String(raw)) : {};
  } catch {
    return {};
  }
}

export default function ModelPage() {
  const toast = useApp((state) => state.toast);
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const now = new Date();
  const [period, setPeriod] = useState(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`);
  const status = useQuery({ queryKey: ["plan", "model"], queryFn: () => api<any>("/api/plan/model") });
  const train = useMutation({
    mutationFn: () => api<any>("/api/plan/model/train", { method: "POST", body: { period } }),
    onSuccess: () => {
      toast("模型训练完成");
      void queryClient.invalidateQueries({ queryKey: ["plan", "model"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });
  const activate = useMutation({
    mutationFn: (id: number) => api<any>(`/api/plan/model/${id}/activate`, { method: "POST" }),
    onSuccess: () => {
      toast("模型已启用");
      void queryClient.invalidateQueries({ queryKey: ["plan", "model"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });

  if (status.isLoading) return <Loading text="正在加载模型状态" />;
  if (status.error) return <Empty title="模型状态加载失败" hint={errText(status.error)} />;
  const data = status.data || {};
  const models = data.models || [];
  const active = data.active;
  const activeMetrics = metricsOf(active?.metrics_json);

  return (
    <>
      <PageHead title="模型与回测" sub="LightGBM/Tweedie 为可选预测源；模型不可用或未启用时，V1.5/V2.0 自动回退统计预测。">
        <button
          className="btn btn-primary"
          disabled={train.isPending || !data.enabled || !hasPerm(me, "action.plan.ml_train")}
          onClick={() => train.mutate()}
        >
          {train.isPending ? "训练中…" : "训练模型"}
        </button>
      </PageHead>

      <KpiBand cols={4}>
        <Kpi label="ML 环境" value={data.enabled ? "已启用" : "未启用"} sub={data.python || "配置 ml_python"} />
        <Kpi label="模型数" value={num(models.length)} sub="最近 20 个" />
        <Kpi label="当前模型" value={active ? active.name : "—"} sub={active ? active.version : "回退统计预测"} />
        <Kpi
          label="回测 WAPE"
          value={activeMetrics.wape == null ? "—" : pct(activeMetrics.wape, 1)}
          sub="启用模型最近一次"
        />
      </KpiBand>

      <Panel title="训练" sub="使用独立 ML venv，不改变 Web 进程依赖">
        <div className="form-row">
          <label>目标期</label>
          <input value={period} onChange={(event) => setPeriod(event.target.value)} placeholder="2026-12" />
          <span className="muted" style={{ marginLeft: 12 }}>
            训练数据取该期之前 18 个月的 plan_sales_month；至少 200 行有效样本。
          </span>
        </div>
        {!data.enabled && (
          <p className="plan-warn">
            尚未配置 ML 环境：运行 <code>deploy/setup-ml.sh</code>，并在 config.json 设置
            <code> ml_enabled=true</code>、<code>ml_python=/opt/work-atlas/ml-venv/bin/python</code>。
            当前可以直接使用 V1.5 统计预测与安全库存。
          </p>
        )}
      </Panel>

      <Panel title="模型列表" flush>
        {models.length === 0 ? (
          <Empty title="还没有模型" hint="配置 ML 环境后点“训练模型”；不训练也可以正常使用 V1.5/V2.0 统计预测。" />
        ) : (
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>名称</th>
                  <th>版本</th>
                  <th>状态</th>
                  <th className="num">WAPE</th>
                  <th className="num">偏差</th>
                  <th>训练时间</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {models.map((model: any) => {
                  let metrics: any = {};
                  try {
                    metrics = JSON.parse(model.metrics_json || "{}");
                  } catch {
                    metrics = {};
                  }
                  return (
                    <tr key={model.id}>
                      <td>{model.id}</td>
                      <td>{model.name}</td>
                      <td>{model.version}</td>
                      <td>{model.status}</td>
                      <td className="num">{metrics.wape == null ? "—" : pct(metrics.wape, 1)}</td>
                      <td className="num">{metrics.bias == null ? "—" : pct(metrics.bias, 1)}</td>
                      <td className="muted">{model.trained_at || "—"}</td>
                      <td>
                        {model.status !== "active" && (
                          <button
                            className="btn small"
                            disabled={activate.isPending || !hasPerm(me, "action.plan.ml_train")}
                            onClick={() => activate.mutate(model.id)}
                          >
                            启用
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
    </>
  );
}
