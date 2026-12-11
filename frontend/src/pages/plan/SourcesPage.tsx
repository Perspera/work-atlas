import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";

import { Empty, Loading, Modal, PageHead, Panel } from "../../components/ui";
import { api } from "../../lib/api";
import { num } from "../../lib/format";
import { hasPerm, useApp } from "../../lib/store";
import { errText, KINDS, KIND_LABEL, shortTime } from "./shared";

export default function SourcesPage() {
  const toast = useApp((state) => state.toast);
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const fileInput = useRef<HTMLInputElement>(null);
  const [uploadKind, setUploadKind] = useState<string | null>(null);
  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const [precheck, setPrecheck] = useState<any | null>(null);
  const meta = useQuery({
    queryKey: ["plan", "meta"],
    queryFn: () => api<any>("/api/plan/meta"),
  });
  const canUpload = hasPerm(me, "action.plan.upload");

  const precheckRun = useMutation({
    mutationFn: ({ kind, file }: { kind: string; file: File }) =>
      api<any>(`/api/plan/sources/precheck?kind=${encodeURIComponent(kind)}`, {
        method: "POST",
        rawBody: file,
      }),
    onSuccess: (data) => setPrecheck(data),
    onError: (error) => toast(errText(error), "err"),
  });

  const upload = useMutation({
    mutationFn: ({ kind, file }: { kind: string; file: File }) =>
      api<any>(`/api/plan/upload?kind=${encodeURIComponent(kind)}&name=${encodeURIComponent(file.name)}`, {
        method: "POST",
        rawBody: file,
      }),
    onSuccess: (data, input) => {
      toast(`${KIND_LABEL[input.kind] || input.kind} 已上传（${num(data.rows)} 行）`);
      setPrecheck(null);
      setUploadFile(null);
      setUploadKind(null);
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });

  const historyUpload = useMutation({
    // FileList 是活动对象：onChange 里清空 input.value 后它就变空，
    // 必须先快照成 File[] 再提交，否则异步 mutationFn 遍历到的是空列表（上传静默丢失）。
    mutationFn: async (files: File[]) => {
      for (const file of files) {
        await api<any>(
          `/api/plan/history/upload?name=${encodeURIComponent(file.name)}`,
          { method: "POST", rawBody: file },
        );
      }
      return files.length;
    },
    onSuccess: (count) => {
      toast(`已上传 ${count} 个历史订单池文件，下次计算会重新生成月度面板`);
      void queryClient.invalidateQueries({ queryKey: ["plan"] });
    },
    onError: (error) => toast(errText(error), "err"),
  });

  const pickFile = (kind: string) => {
    setUploadKind(kind);
    setPrecheck(null);
    setUploadFile(null);
    fileInput.current?.click();
  };

  if (meta.isLoading) return <Loading text="正在加载数据源" />;
  if (meta.error) return <Empty title="数据源加载失败" hint={errText(meta.error)} />;
  const data = meta.data || {};
  const latest = data.latest || {};
  const historyFiles = Number(data.history_files || 0);
  const requiredKinds = KINDS.filter((kind) => (data.required || []).includes(kind.key));
  const readinessKinds = requiredKinds.length ? requiredKinds : KINDS;
  const missing = readinessKinds.filter((kind) => !latest[kind.key]);
  const readyCount = readinessKinds.length - missing.length;
  const uploadedAny = Object.values(latest).some(Boolean);

  return (
    <>
      <PageHead
        title="数据源"
        sub="ASN、库存、订单池、供应信息与价格表；历史订单池只在首次或补历史时上传。"
      />

      <input
        ref={fileInput}
        type="file"
        accept=".xlsx"
        hidden
        disabled={!canUpload}
        onChange={(event) => {
          const file = event.target.files?.[0];
          event.target.value = "";
          if (file && uploadKind) {
            setUploadFile(file);
            precheckRun.mutate({ kind: uploadKind, file });
          }
        }}
      />

      {!uploadedAny && (
        <div className="plan-binding unbound">
          <span>尚未上传任何源文件，本批计算将回退全局数据。</span>
          {canUpload && KINDS.length > 0 && (
            <button className="btn" onClick={() => pickFile(KINDS[0].key)}>
              上传
            </button>
          )}
        </div>
      )}

      <Panel
        title="数据源就绪度"
        sub="每次计划前先确认必需数据；缺项会导致包装、价格或库存口径不完整。"
      >
        <div className="plan-readiness">
          <div className="plan-readiness-bar" aria-hidden="true">
            {readinessKinds.map((kind) => (
              <span
                key={kind.key}
                className={`plan-dot${latest[kind.key] ? " on" : ""}`}
                title={kind.label}
              />
            ))}
          </div>
          <div>
            <strong className={missing.length ? "plan-readiness-warn" : "plan-readiness-ok"}>
              {readyCount}/{readinessKinds.length}
            </strong>
            <span className="muted"> 项必需数据已就绪</span>
          </div>
          {missing.length > 0 ? (
            <div className="plan-readiness-list">
              缺失：{missing.map((kind) => <span className="plan-tag" key={kind.key}>{kind.label}</span>)}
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
              <div className={`plan-source-row${item ? "" : " missing"}`} key={kind.key}>
                <div>
                  <strong>{kind.label}</strong>
                  {required ? <span className="plan-tag">每次计划</span> : <span className="plan-tag muted">按需</span>}
                  <div className="muted" style={{ fontSize: 12 }}>
                    {item
                      ? `${item.name} · ${num(item.rows)} 行 · ${shortTime(item.uploaded_at)}`
                      : "未上传，本批将回退全局数据"}
                  </div>
                </div>
                <button className="btn" disabled={!canUpload} onClick={() => pickFile(kind.key)}>
                  上传
                </button>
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
                  const files = Array.from(event.target.files || []);
                  event.target.value = "";
                  if (files.length) historyUpload.mutate(files);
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

    {precheck && uploadFile && uploadKind && (
      <Modal
        title={`上传前校验：${KIND_LABEL[uploadKind] || uploadKind}`}
        onClose={() => setPrecheck(null)}
        footer={
          <>
            <span className="muted" style={{ marginRight: "auto", fontSize: 12 }}>
              {num(precheck.rows)} 行 · {precheck.sheet || "—"}
            </span>
            <button className="btn" onClick={() => setPrecheck(null)}>
              取消
            </button>
            <button
              className="btn btn-primary"
              disabled={!precheck.ok || upload.isPending || precheckRun.isPending}
              onClick={() => upload.mutate({ kind: uploadKind, file: uploadFile })}
            >
              {upload.isPending ? "上传中…" : "确认上传"}
            </button>
          </>
        }
      >
        <div className="export-form">
          {precheck.errors && precheck.errors.length > 0 && (
            <div className="plan-precheck-block errors">
              <strong>校验失败（{precheck.errors.length}）</strong>
              <ul>
                {precheck.errors.map((err: string, index: number) => (
                  <li key={index}>{err}</li>
                ))}
              </ul>
            </div>
          )}
          {precheck.warnings && precheck.warnings.length > 0 && (
            <div className="plan-precheck-block warnings">
              <strong>警告（{precheck.warnings.length}）</strong>
              <ul>
                {precheck.warnings.map((warn: string, index: number) => (
                  <li key={index}>{warn}</li>
                ))}
              </ul>
            </div>
          )}
          {precheck.date_min ? (
            <div className="muted" style={{ fontSize: 12 }}>
              日期范围：{precheck.date_min} ~ {precheck.date_max || "—"}
            </div>
          ) : null}
          {precheck.preview && precheck.preview.length > 0 && (
            <div className="tbl-wrap plan-preview">
              <table className="tbl">
                <thead>
                  <tr>
                    {(precheck.headers || []).map((header: string, index: number) => (
                      <th key={index}>{header}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {precheck.preview.map((row: any[], rowIndex: number) => (
                    <tr key={rowIndex}>
                      {row.map((cell, cellIndex) => (
                        <td key={cellIndex} className="mono">{String(cell ?? "")}</td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </Modal>
    )}
    </>
  );
}
