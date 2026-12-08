import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";

import { Empty, Loading, PageHead, Panel } from "../../components/ui";
import { api } from "../../lib/api";
import { num } from "../../lib/format";
import { hasPerm, useApp } from "../../lib/store";
import { errText, KINDS, KIND_LABEL, shortTime } from "./shared";
import PlanTabs from "./PlanTabs";

export default function SourcesPage() {
  const toast = useApp((state) => state.toast);
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const meta = useQuery({
    queryKey: ["plan", "meta"],
    queryFn: () => api<any>("/api/plan/meta"),
  });
  const canUpload = hasPerm(me, "action.plan.upload");

  const upload = useMutation({
    mutationFn: ({ kind, file }: { kind: string; file: File }) =>
      api<any>(`/api/plan/upload?kind=${encodeURIComponent(kind)}&name=${encodeURIComponent(file.name)}`, {
        method: "POST",
        rawBody: file,
      }),
    onSuccess: (data, input) => {
      toast(`${KIND_LABEL[input.kind] || input.kind} 已上传（${num(data.rows)} 行）`);
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });

  const historyUpload = useMutation({
    mutationFn: async (files: FileList) => {
      for (const file of Array.from(files)) {
        await api<any>(
          `/api/plan/history/upload?name=${encodeURIComponent(file.name)}`,
          { method: "POST", rawBody: file },
        );
      }
    },
    onSuccess: () => {
      toast("历史订单池已上传，下次计算会重新生成月度面板");
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });

  if (meta.isLoading) return <Loading text="正在加载数据源" />;
  if (meta.error) return <Empty title="数据源加载失败" hint={errText(meta.error)} />;
  const data = meta.data || {};
  const latest = data.latest || {};
  const historyFiles = Number(data.history_files || 0);
  const requiredKinds = KINDS.filter((kind) => (data.required || []).includes(kind.key));
  const readinessKinds = requiredKinds.length ? requiredKinds : KINDS;
  const missing = readinessKinds.filter((kind) => !latest[kind.key]);
  const readyCount = readinessKinds.length - missing.length;

  return (
    <>
      <PageHead
        title="数据源"
        sub="ASN、库存、订单池、供应信息与价格表；历史订单池只在首次或补历史时上传。"
      />
      <PlanTabs />
      <Panel
        title="数据源就绪度"
        sub="每次计划前先确认必需数据；缺项会导致包装、价格或库存口径不完整。"
      >
        <div className="plan-readiness">
          <div>
            <strong className={missing.length ? "plan-readiness-warn" : "plan-readiness-ok"}>
              {readyCount}/{readinessKinds.length}
            </strong>
            <span className="muted"> 项必需数据已就绪</span>
          </div>
          {missing.length > 0 ? (
            <div className="plan-readiness-list">
              待补：{missing.map((kind) => <span className="plan-tag" key={kind.key}>{kind.label}</span>)}
            </div>
          ) : (
            <div className="muted" style={{ fontSize: 12 }}>必需数据齐全，可以新建或重算计划。</div>
          )}
          {historyFiles === 0 && (
            <div className="muted" style={{ fontSize: 12 }}>
              历史订单池还没有文件；首次计算前需要上传，或在下方确认自动目录。
            </div>
          )}
        </div>
      </Panel>
      <div className="plan-two-col">
      <Panel title="基础数据（按需更新）" sub="主数据、替换件、价格表更新后也会刷新配置；不做调拨清单会随供应信息/价格自动派生。">
        <div className="plan-source-list">
          {KINDS.map((kind) => {
            const required = (data.required || []).includes(kind.key);
            const item = latest[kind.key];
            return (
              <div className="plan-source-row" key={kind.key}>
                <div>
                  <strong>{kind.label}</strong>
                  {required ? <span className="plan-tag">每次计划</span> : <span className="plan-tag muted">按需</span>}
                  <div className="muted" style={{ fontSize: 12 }}>
                    {item
                      ? `${item.name} · ${num(item.rows)} 行 · ${shortTime(item.uploaded_at)}`
                      : "尚未上传"}
                  </div>
                </div>
                <label className={`btn${canUpload ? "" : " disabled"}`}>
                  上传
                  <input
                    type="file"
                    accept=".xlsx"
                    hidden
                    disabled={!canUpload}
                    onChange={(event) => {
                      const file = event.target.files?.[0];
                      if (file) upload.mutate({ kind: kind.key, file });
                      event.target.value = "";
                    }}
                  />
                </label>
              </div>
            );
          })}
        </div>
      </Panel>

      <Panel
        title="历史数据维护"
        sub="历史订单池只用于生成 6-11 月销量与全国月度面板，通常只需上传一次；之后每次计划不用重复上传。"
      >
        <div className="plan-history-count">
          已发现 <strong>{num(historyFiles)}</strong> 个历史文件
          {historyFiles > 0 && <span className="muted"> · 已有历史数据，无需重复上传</span>}
        </div>
        <details className="plan-history-more" open={historyFiles === 0}>
          <summary>{historyFiles > 0 ? "查看目录 / 补传历史文件" : "查看目录 / 上传历史文件"}</summary>
          <div className="plan-history">
            <div className="muted" style={{ fontSize: 12 }}>
              自动目录：{data.history_root || "—"}
              <br />
              上传目录：{data.history_upload_dir || "—"}
            </div>
            <label className={`btn${canUpload ? "" : " disabled"}`}>
              上传历史订单池
              <input
                type="file"
                accept=".xlsx"
                multiple
                hidden
                disabled={!canUpload}
                onChange={(event) => {
                  const files = event.target.files;
                  if (files && files.length) historyUpload.mutate(files);
                  event.target.value = "";
                }}
              />
            </label>
          </div>
          <p className="muted" style={{ fontSize: 12, marginBottom: 0 }}>
            上传后不会立刻重算；下一次计算会重新扫描全部历史文件。首次全量解析约 4-5 分钟。
          </p>
        </details>
        <p className="muted" style={{ fontSize: 12, marginTop: 10 }}>
          手工增删不做调拨明细，请进入 <Link to="/plan/no-transfer">不做调拨清单</Link>。
        </p>
      </Panel>
    </div>
    </>
  );
}
