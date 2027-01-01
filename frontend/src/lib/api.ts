/** 统一请求封装：同源 Cookie、写操作带 X-Dashboard-Client、401/428 交给上层处理。 */

import { clearPersistedCache } from "./query";
import { useApp } from "./store";

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
    this.name = "ApiError";
  }
}

/** 会话失效（401）或需要改密（428）时广播，由根组件重新拉取 /api/me 决定界面。 */
export const AUTH_EVENT = "work-atlas:auth";

type QueryValue = string | number | boolean | null | undefined;

export interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "DELETE";
  body?: unknown;
  /** 原始请求体（文件上传 / CSV 文本）：直接发送，不做 JSON 序列化。 */
  rawBody?: BodyInit;
  query?: Record<string, QueryValue>;
}

/** 认证/改密接口不读业务数据，不附带仓库选择头（避免旧账号残留选择阻断改密/登出）。 */
const AUTH_PATHS = new Set(["/api/login", "/api/logout", "/api/change-password", "/api/setup"]);

function buildUrl(path: string, query?: Record<string, QueryValue>) {
  if (!query) return path;
  const params = new URLSearchParams();
  Object.entries(query).forEach(([key, value]) => {
    if (value === undefined || value === null || value === "") return;
    params.set(key, String(value));
  });
  const text = params.toString();
  return text ? `${path}?${text}` : path;
}

export async function api<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method || "GET";
  const headers: Record<string, string> = {};
  let body: BodyInit | undefined;
  if (options.rawBody !== undefined) {
    body = options.rawBody;
  } else if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.body);
  }
  if (method !== "GET") headers["X-Dashboard-Client"] = "1";
  const selectedWarehouse = useApp.getState().warehouse;
  if (selectedWarehouse && !AUTH_PATHS.has(path)) headers["X-Warehouse-Code"] = selectedWarehouse;

  const res = await fetch(buildUrl(path, options.query), {
    method,
    headers,
    body,
    credentials: "same-origin",
  });

  const type = res.headers.get("content-type") || "";
  const data: unknown = type.includes("json") ? await res.json() : await res.text();

  if (!res.ok) {
    let message =
      data && typeof data === "object" && "error" in data
        ? String((data as { error: unknown }).error)
        : `请求失败（${res.status}）`;
    if (res.status === 413) {
      message = "上传文件太大，被服务器拦截（413）；请让管理员调大 nginx 的 client_max_body_size";
    }
    if (res.status === 401 || res.status === 428) {
      clearPersistedCache();
      window.dispatchEvent(new CustomEvent(AUTH_EVENT));
    }
    throw new ApiError(res.status, message);
  }
  return data as T;
}

type DownloadResult = { ok: true; filename: string } | { ok: false; message: string };

function filenameFrom(disposition: string, fallback: string) {
  const utf8 = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
  const plain = /filename="?([^";]+)"?/i.exec(disposition);
  if (utf8) return decodeURIComponent(utf8[1]);
  if (plain) return plain[1];
  return fallback;
}

function saveBlob(blob: Blob, filename: string) {
  const objectUrl = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = objectUrl;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(objectUrl);
}

/** 轮询大导出后台任务，完成后下载文件。 */
async function waitExportJob(jobId: string, headers: Record<string, string>): Promise<DownloadResult> {
  const deadline = Date.now() + 10 * 60 * 1000;
  let filename = "export";
  while (Date.now() < deadline) {
    let res: Response;
    try {
      res = await fetch(`/api/export/jobs/${jobId}`, { headers, credentials: "same-origin" });
    } catch {
      await new Promise((resolve) => setTimeout(resolve, 800));
      continue;
    }
    if (res.status === 401 || res.status === 428) {
      window.dispatchEvent(new CustomEvent(AUTH_EVENT));
      return { ok: false, message: "登录已失效，请重新登录后重试" };
    }
    let data: { status?: string; filename?: string; error?: string } = {};
    try {
      data = (await res.json()) as typeof data;
    } catch {
      data = {};
    }
    if (!res.ok) {
      return { ok: false, message: data.error || `导出任务查询失败（${res.status}）` };
    }
    if (data.filename) filename = data.filename;
    if (data.status === "done") {
      const fileRes = await fetch(`/api/export/jobs/${jobId}/file`, {
        headers,
        credentials: "same-origin",
      });
      if (!fileRes.ok) {
        let message = `导出下载失败（${fileRes.status}）`;
        try {
          const err = (await fileRes.json()) as { error?: string };
          if (err?.error) message = err.error;
        } catch {
          /* ignore */
        }
        return { ok: false, message };
      }
      const blob = await fileRes.blob();
      const disposition = fileRes.headers.get("content-disposition") || "";
      const name = filenameFrom(disposition, filename);
      saveBlob(blob, name);
      return { ok: true, filename: name };
    }
    if (data.status === "failed") {
      return { ok: false, message: `导出失败：${data.error || "未知错误"}` };
    }
    await new Promise((resolve) => setTimeout(resolve, 700));
  }
  return { ok: false, message: "导出任务超时，请稍后重试" };
}

/** 下载导出文件并返回结果（成功已触发浏览器下载；失败返回错误信息，由调用方就地展示）。 */
export async function downloadResult(
  path: string,
  query?: Record<string, QueryValue>,
): Promise<DownloadResult> {
  const url = buildUrl(path, query);
  const headers: Record<string, string> = {};
  const selectedWarehouse = useApp.getState().warehouse;
  if (selectedWarehouse) headers["X-Warehouse-Code"] = selectedWarehouse;
  let res: Response;
  try {
    res = await fetch(url, { method: "GET", headers, credentials: "same-origin" });
  } catch {
    return { ok: false, message: "网络异常，导出失败" };
  }
  if (!res.ok) {
    let message = `导出失败（${res.status}）`;
    if (res.status === 403) message = "无导出权限";
    const type = res.headers.get("content-type") || "";
    if (type.includes("json")) {
      try {
        const data: unknown = await res.json();
        if (data && typeof data === "object" && "error" in data) {
          message = String((data as { error: unknown }).error);
        }
      } catch {
        /* 忽略响应体解析失败 */
      }
    }
    if (res.status === 401 || res.status === 428) {
      window.dispatchEvent(new CustomEvent(AUTH_EVENT));
    }
    return { ok: false, message };
  }
  // 大导出：后端转为后台任务，202 返回 job_id；轮询完成后下载文件
  if (res.status === 202) {
    let job: { job_id?: string } = {};
    try {
      job = (await res.json()) as { job_id?: string };
    } catch {
      job = {};
    }
    if (job.job_id) return waitExportJob(job.job_id, headers);
    return { ok: false, message: "导出任务创建失败" };
  }
  const blob = await res.blob();
  const disposition = res.headers.get("content-disposition") || "";
  const fallback = path.split("/").filter(Boolean).pop() || "download";
  const filename = filenameFrom(disposition, fallback);
  saveBlob(blob, filename);
  return { ok: true, filename };
}

/** 下载导出文件：失败停留当前页并 toast 报错（兼容旧调用）。 */
export async function download(path: string, query?: Record<string, QueryValue>): Promise<void> {
  const result = await downloadResult(path, query);
  if (!result.ok) useApp.getState().toast(result.message, "err");
}
