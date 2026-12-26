import { useState } from "react";

import { Badge, Modal } from "../components/ui";
import { DATE_MODES, WmsPageConfig, WmsTaskConfig, WmsTaskState } from "./wms-types";

interface TaskCardProps {
  task: WmsTaskConfig;
  state?: WmsTaskState;
  editable: boolean;
  busy: boolean;
  onChange: (patch: Partial<WmsTaskConfig>) => void;
  onScheduleChange: (patch: Partial<WmsTaskConfig["schedule"]>) => void;
  onRemove: () => void;
  onRun: () => void;
  onEditPage: () => void;
}

function taskStatus(task: WmsTaskConfig, state?: WmsTaskState): string {
  if (!task.enabled) return "已停用";
  if (!state) return "未应用";
  if (!state.installed) return "未安装";
  if (state.needs_reinstall) return "启动器缺失";
  return state.enabled ? "已启用" : "已暂停";
}

export function TaskCard({ task, state, editable, busy, onChange, onScheduleChange, onRemove, onRun, onEditPage }: TaskCardProps) {
  const schedule = task.schedule || {};
  const [open, setOpen] = useState(false);
  return (
    <div className="wms-task">
      <div className="wms-task-head" style={{ marginBottom: open ? undefined : 0 }}>
        <button
          type="button"
          className="btn btn-sm btn-ghost"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
        >
          {open ? "收起" : "展开"}
        </button>
        <input
          className="input wms-task-name"
          value={task.name}
          disabled={!editable}
          aria-label="任务名称"
          onChange={(event) => onChange({ name: event.target.value })}
        />
        <label className="check">
          <input
            type="checkbox"
            checked={task.enabled}
            disabled={!editable}
            onChange={(event) => onChange({ enabled: event.target.checked })}
          />
          启用
        </label>
        <Badge kind={task.enabled && state?.enabled ? "ok" : "muted"}>{taskStatus(task, state)}</Badge>
        {state?.nextRun && <span className="small muted">下次 {state.nextRun}</span>}
      </div>

      {open && (
        <>
      <div className="grid cols-3">
        <div className="field">
          <label>页面菜单</label>
          <input
            className="input"
            value={task.page?.menuItemText || ""}
            disabled={!editable}
            placeholder="WMS 左侧菜单文字"
            onChange={(event) => onChange({ page: { ...(task.page || {}), menuItemText: event.target.value } })}
          />
        </div>
        <div className="field">
          <label>文件名前缀（可选）</label>
          <input
            className="input"
            value={task.namePrefix || ""}
            disabled={!editable}
            placeholder="用于区分不同报表"
            onChange={(event) => onChange({ namePrefix: event.target.value })}
          />
        </div>
        <div className="field">
          <label>查询日期</label>
          <select
            className="select"
            value={task.dateMode}
            disabled={!editable}
            onChange={(event) => onChange({ dateMode: event.target.value })}
          >
            {DATE_MODES.map(([value, label]) => (
              <option key={value} value={value}>{label}</option>
            ))}
          </select>
        </div>
        <div className="field" style={{ display: task.dateMode === "fixed" ? "flex" : "none" }}>
          <label>固定日期</label>
          <input
            className="input"
            type="date"
            value={task.fixedDate || ""}
            disabled={!editable}
            onChange={(event) => onChange({ fixedDate: event.target.value })}
          />
        </div>
        <div className="field" style={{ display: task.dateMode === "relative" ? "flex" : "none" }}>
          <label>相对今天（天）</label>
          <input
            className="input"
            type="number"
            min={-365}
            max={365}
            value={String(task.relativeDays ?? 0)}
            disabled={!editable}
            onChange={(event) => onChange({ relativeDays: Number(event.target.value) || 0 })}
          />
        </div>
        <div className="field" style={{ display: task.dateMode === "range" ? "flex" : "none" }}>
          <label>开始（今天加减天数）</label>
          <input
            className="input"
            type="number"
            min={-30}
            max={30}
            value={String(task.rangeStartDays ?? -3)}
            disabled={!editable}
            onChange={(event) => onChange({ rangeStartDays: Number(event.target.value) || 0 })}
          />
        </div>
        <div className="field" style={{ display: task.dateMode === "range" ? "flex" : "none" }}>
          <label>结束（今天加减天数）</label>
          <input
            className="input"
            type="number"
            min={-30}
            max={30}
            value={String(task.rangeEndDays ?? 1)}
            disabled={!editable}
            onChange={(event) => onChange({ rangeEndDays: Number(event.target.value) || 0 })}
          />
        </div>
        <div className="field">
          <label>执行方式</label>
          <select
            className="select"
            value={schedule.mode === "daily" ? "daily" : "interval"}
            disabled={!editable}
            onChange={(event) => onScheduleChange({ mode: event.target.value })}
          >
            <option value="interval">间隔执行</option>
            <option value="daily">每天固定时间</option>
          </select>
        </div>
        <div className="field" style={{ display: schedule.mode === "daily" ? "flex" : "none" }}>
          <label>每天时间点（逗号分隔）</label>
          <input
            className="input"
            value={(schedule.times || []).join(",")}
            disabled={!editable}
            placeholder="08:30,21:10"
            onChange={(event) => onScheduleChange({
              times: event.target.value.split(",").map((item) => item.trim()).filter(Boolean),
            })}
          />
        </div>
      </div>

      <div className="grid cols-3" style={{ display: schedule.mode === "interval" ? undefined : "none" }}>
        <div className="field">
          <label>间隔分钟</label>
          <input
            className="input"
            type="number"
            min={1}
            max={1440}
            value={String(schedule.intervalMinutes ?? 10)}
            disabled={!editable}
            onChange={(event) => onScheduleChange({ intervalMinutes: Number(event.target.value) || 10 })}
          />
        </div>
        <div className="field">
          <label>开始时间</label>
          <input
            className="input"
            type="time"
            value={schedule.startTime || "08:00"}
            disabled={!editable}
            onChange={(event) => onScheduleChange({ startTime: event.target.value })}
          />
        </div>
        <div className="field">
          <label>结束时间</label>
          <input
            className="input"
            type="time"
            value={schedule.endTime || "21:00"}
            disabled={!editable}
            onChange={(event) => onScheduleChange({ endTime: event.target.value })}
          />
        </div>
      </div>

      <div className="wms-task-actions">
        <button className="btn btn-sm" disabled={!editable} onClick={onEditPage}>页面配置</button>
        <button className="btn btn-sm" disabled={!editable || busy || !task.enabled} onClick={onRun}>
          立即下载
        </button>
        <button className="btn btn-sm btn-ghost" disabled={!editable || busy} onClick={onRemove}>删除任务</button>
        {state?.lastRun && <span className="small muted">上次运行 {state.lastRun}</span>}
      </div>
        </>
      )}
    </div>
  );
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function textOf(value: unknown): string {
  return typeof value === "string" ? value : "";
}

interface PageConfigModalProps {
  task: WmsTaskConfig;
  onClose: () => void;
  onSave: (page: WmsPageConfig) => void;
}

export function PageConfigModal({ task, onClose, onSave }: PageConfigModalProps) {
  const page = task.page || {};
  const query = asRecord(page.query);
  const search = asRecord(query.search);
  const download = asRecord(query.download);
  const exportDialog = asRecord(query.exportDialog);
  const validation = asRecord(page.validation);

  const [menuItemText, setMenuItemText] = useState(page.menuItemText || "");
  const [queryUrl, setQueryUrl] = useState(page.queryUrl || "");
  const [dateInput, setDateInput] = useState(textOf(query.dateInput));
  const [searchText, setSearchText] = useState(textOf(search.text));
  const [downloadText, setDownloadText] = useState(textOf(download.text));
  const [result, setResult] = useState(textOf(query.result));
  const [grid, setGrid] = useState(textOf(exportDialog.grid));
  const [headers, setHeaders] = useState(
    Array.isArray(validation.requiredHeaders) ? (validation.requiredHeaders as string[]).join(",") : "",
  );

  const save = () => {
    if (!menuItemText.trim() && !queryUrl.trim()) return;
    onSave({
      ...page,
      menuItemText: menuItemText.trim(),
      queryUrl: queryUrl.trim(),
      query: {
        ...query,
        dateInput: dateInput.trim(),
        result: result.trim(),
        search: { ...search, text: searchText.trim() },
        download: { ...download, text: downloadText.trim() },
        exportDialog: { ...exportDialog, grid: grid.trim() },
      },
      validation: {
        ...validation,
        requiredHeaders: headers.split(",").map((item) => item.trim()).filter(Boolean),
      },
    });
  };

  return (
    <Modal
      title={`页面配置 · ${task.name || task.id}`}
      wide
      onClose={onClose}
      footer={(
        <>
          <button className="btn btn-sm" onClick={onClose}>取消</button>
          <button className="btn btn-sm btn-primary" disabled={!menuItemText.trim() && !queryUrl.trim()} onClick={save}>保存页面配置</button>
        </>
      )}
    >
      <div className="small muted" style={{ marginBottom: 10 }}>
        每个任务可以下载 WMS 里的不同页面。菜单文字按左侧菜单模糊匹配；选择器留空时沿用全局配置。
      </div>
      <div className="grid cols-2">
        <div className="field">
          <label>页面菜单文字</label>
          <input className="input" value={menuItemText} onChange={(event) => setMenuItemText(event.target.value)}
            placeholder="例如：出库流程节点时间跟踪" />
        </div>
        <div className="field">
          <label>页面地址（可选）</label>
          <input className="input" value={queryUrl} onChange={(event) => setQueryUrl(event.target.value)}
            placeholder="直接打开报表的 URL；填了就不再点菜单" />
        </div>
        <div className="field">
          <label>日期输入框选择器</label>
          <input className="input" value={dateInput} onChange={(event) => setDateInput(event.target.value)}
            placeholder='例如：input[name="订单日期"]' />
        </div>
        <div className="field">
          <label>查询按钮文字</label>
          <input className="input" value={searchText} onChange={(event) => setSearchText(event.target.value)}
            placeholder="例如：查询" />
        </div>
        <div className="field">
          <label>导出按钮文字</label>
          <input className="input" value={downloadText} onChange={(event) => setDownloadText(event.target.value)}
            placeholder="例如：导出" />
        </div>
        <div className="field">
          <label>结果行选择器</label>
          <input className="input" value={result} onChange={(event) => setResult(event.target.value)}
            placeholder="例如：#customize_report_view_grid_180 tr.jqgrow" />
        </div>
        <div className="field">
          <label>导出弹窗选择器</label>
          <input className="input" value={grid} onChange={(event) => setGrid(event.target.value)}
            placeholder="例如：#g_plat_customize_report_export_settings" />
        </div>
        <div className="field">
          <label>必需表头（逗号分隔，留空不校验）</label>
          <input className="input" value={headers} onChange={(event) => setHeaders(event.target.value)}
            placeholder="例如：订单日期,波次号" />
        </div>
      </div>
    </Modal>
  );
}
