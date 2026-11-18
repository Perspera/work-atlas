import { useEffect, useMemo, useState } from "react";

import { api } from "../lib/api";
import { playBeep, speakText } from "../lib/screen-audio";
import { useApp } from "../lib/store";
import type {
  ScreenAudioMode,
  ScreenAudioTrigger,
  ScreenCatalogEntry,
  ScreenConfig,
  ScreenItemConfig,
} from "../lib/types";
import { Modal } from "../components/ui";

const TRIGGER_LABELS: { key: ScreenAudioTrigger; label: string }[] = [
  { key: "overdue_new", label: "新增超时未复核" },
  { key: "due_soon_new", label: "新增临近截止" },
  { key: "overdue_repeat", label: "超时持续提醒" },
  { key: "unread_new", label: "新增未读预警" },
];

const MODE_LABELS: { key: ScreenAudioMode; label: string }[] = [
  { key: "off", label: "关闭" },
  { key: "beep", label: "提示音" },
  { key: "speak", label: "语音播报" },
  { key: "both", label: "提示音 + 语音" },
];

function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

function asInt(value: string, fallback: number): number {
  const parsed = Number.parseInt(value, 10);
  return Number.isFinite(parsed) ? parsed : fallback;
}

export default function ScreenSettings({
  config,
  catalog,
  onClose,
  onSaved,
}: {
  config: ScreenConfig;
  catalog: ScreenCatalogEntry[];
  onClose: () => void;
  onSaved: (config: ScreenConfig) => void;
}) {
  const toast = useApp((state) => state.toast);
  const [draft, setDraft] = useState<ScreenConfig>(() => clone(config));
  const [expanded, setExpanded] = useState<string | null>(null);
  const [addId, setAddId] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setDraft(clone(config));
  }, [config]);

  const byId = useMemo(() => {
    const map = new Map<string, ScreenCatalogEntry>();
    catalog.forEach((entry) => map.set(entry.id, entry));
    return map;
  }, [catalog]);

  const missing = catalog.filter((entry) => !draft.items.some((item) => item.id === entry.id));
  const loopSeconds = draft.items.reduce(
    (total, item) => total + (item.dwell || draft.interval),
    0,
  );
  const hiddenTotal = draft.items.reduce((total, item) => total + item.hidden.length, 0);

  const patchItem = (id: string, patch: Partial<ScreenItemConfig>) => {
    setDraft((prev) => ({
      ...prev,
      items: prev.items.map((item) => (item.id === id ? { ...item, ...patch } : item)),
    }));
  };

  const move = (index: number, delta: number) => {
    setDraft((prev) => {
      const items = [...prev.items];
      const at = index + delta;
      if (at < 0 || at >= items.length) return prev;
      const [moved] = items.splice(index, 1);
      items.splice(at, 0, moved);
      return { ...prev, items };
    });
  };

  const remove = (id: string) => {
    setDraft((prev) => ({ ...prev, items: prev.items.filter((item) => item.id !== id) }));
  };

  const add = (id: string) => {
    if (!id) return;
    setDraft((prev) =>
      prev.items.some((item) => item.id === id)
        ? prev
        : { ...prev, items: [...prev.items, { id, dwell: null, hidden: [], period: null, offset: 0 }] },
    );
    setAddId("");
  };

  const toggleWidget = (item: ScreenItemConfig, widgetId: string) => {
    const has = item.hidden.includes(widgetId);
    patchItem(item.id, {
      hidden: has ? item.hidden.filter((value) => value !== widgetId) : [...item.hidden, widgetId],
    });
  };

  const save = async () => {
    setSaving(true);
    try {
      const result = await api<{ config: ScreenConfig }>("/api/screen", {
        method: "PUT",
        body: draft,
      });
      toast("大屏设置已保存", "ok");
      onSaved(result.config);
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      title="大屏设置"
      wide
      onClose={onClose}
      footer={
        <>
          <span className="small muted" style={{ marginRight: "auto" }}>
            共 {draft.items.length} 页 · 隐藏 {hiddenTotal} 个组件 · 轮完一圈约 {loopSeconds}s
          </span>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={saving} onClick={() => void save()}>
            {saving ? "保存中…" : "保存"}
          </button>
        </>
      }
    >
      <div className="ss-grid">
        <div>
          <div className="ss-sec">
            <h4>播放清单（按顺序轮播）</h4>
            {draft.items.length === 0 && <div className="ss-hint">还没有页面，从下面下拉框加入。</div>}
            {draft.items.map((item, index) => {
              const entry = byId.get(item.id);
              const widgets = entry?.widgets || [];
              return (
                <div className="ss-item" key={item.id}>
                  <div className="ss-item-head">
                    <span className="ss-item-title" title={entry?.title || item.id}>
                      {index + 1}. {entry?.title || item.id}
                    </span>
                    <button className="btn btn-sm btn-ghost" disabled={index === 0} onClick={() => move(index, -1)} title="上移">↑</button>
                    <button className="btn btn-sm btn-ghost" disabled={index === draft.items.length - 1} onClick={() => move(index, 1)} title="下移">↓</button>
                    <button className="btn btn-sm btn-ghost" onClick={() => remove(item.id)}>移除</button>
                  </div>
                  <div className="ss-row">
                    <label className="ss-hint">汇总周期</label>
                    <select
                      className="input"
                      value={item.period || ""}
                      onChange={(event) =>
                        patchItem(item.id, {
                          period: (event.target.value || null) as ScreenItemConfig["period"],
                          offset: 0,
                        })
                      }
                      title="仅对人工作业量汇总页里按周/月/季度统计的组件生效"
                    >
                      <option value="">跟随看板（本周）</option>
                      <option value="week">本周</option>
                      <option value="month">本月</option>
                      <option value="quarter">本季度</option>
                    </select>
                    {item.period && (
                      <select
                        className="input"
                        value={String(item.offset || 0)}
                        onChange={(event) =>
                          patchItem(item.id, { offset: asInt(event.target.value, 0) })
                        }
                      >
                        <option value="0">本期</option>
                        <option value="-1">上一期</option>
                        <option value="-2">上上期</option>
                      </select>
                    )}
                    <span className="ss-hint">仅「作业量汇总」页生效</span>
                  </div>
                  <div className="ss-row">
                    <label className="ss-hint">停留</label>
                    <input
                      className="input"
                      style={{ width: 76 }}
                      type="number"
                      min={5}
                      max={600}
                      placeholder={`${draft.interval}`}
                      value={item.dwell ?? ""}
                      onChange={(event) =>
                        patchItem(item.id, {
                          dwell: event.target.value === "" ? null : asInt(event.target.value, draft.interval),
                        })
                      }
                    />
                    <span className="ss-hint">秒（留空 = 全局 {draft.interval}s）</span>
                    <button
                      className="btn btn-sm btn-ghost"
                      onClick={() => setExpanded(expanded === item.id ? null : item.id)}
                      disabled={widgets.length === 0}
                    >
                      隐藏组件{item.hidden.length ? `（${item.hidden.length}）` : ""}
                    </button>
                  </div>
                  {expanded === item.id && widgets.length > 0 && (
                    <div className="ss-widgets">
                      {widgets.map((widget) => (
                        <label className="check" key={widget.id}>
                          <input
                            type="checkbox"
                            checked={item.hidden.includes(widget.id)}
                            onChange={() => toggleWidget(item, widget.id)}
                          />
                          <span title={`${widget.type} · ${widget.id}`}>{widget.title}</span>
                        </label>
                      ))}
                    </div>
                  )}
                </div>
              );
            })}
            <div className="ss-row" style={{ marginTop: 10 }}>
              <select className="input" value={addId} onChange={(event) => setAddId(event.target.value)}>
                <option value="">选择要加入的看板…</option>
                {missing.map((entry) => (
                  <option key={entry.id} value={entry.id}>
                    {entry.title}（{entry.widgets.length} 个组件）
                  </option>
                ))}
              </select>
              <button className="btn btn-sm" disabled={!addId} onClick={() => add(addId)}>加入</button>
            </div>
          </div>

          <div className="ss-sec" style={{ marginTop: 12 }}>
            <h4>播放与显示</h4>
            <div className="ss-row">
              <label className="ss-hint">默认每页停留</label>
              <input
                className="input"
                style={{ width: 76 }}
                type="number"
                min={5}
                max={300}
                value={draft.interval}
                onChange={(event) => setDraft((prev) => ({ ...prev, interval: asInt(event.target.value, prev.interval) }))}
              />
              <span className="ss-hint">秒</span>
              <label className="ss-hint" style={{ marginLeft: 12 }}>数据刷新</label>
              <input
                className="input"
                style={{ width: 76 }}
                type="number"
                min={30}
                max={600}
                value={draft.refresh_seconds}
                onChange={(event) => setDraft((prev) => ({ ...prev, refresh_seconds: asInt(event.target.value, prev.refresh_seconds) }))}
              />
              <span className="ss-hint">秒</span>
            </div>
            <div className="ss-row">
              <label className="check">
                <input type="checkbox" checked={draft.show_title} onChange={(event) => setDraft((prev) => ({ ...prev, show_title: event.target.checked }))} />
                标题与页码
              </label>
              <label className="check">
                <input type="checkbox" checked={draft.show_clock} onChange={(event) => setDraft((prev) => ({ ...prev, show_clock: event.target.checked }))} />
                日期时钟
              </label>
              <label className="check">
                <input type="checkbox" checked={draft.show_banner} onChange={(event) => setDraft((prev) => ({ ...prev, show_banner: event.target.checked }))} />
                预警滚动条
              </label>
            </div>
          </div>
        </div>

        <div>
          <div className="ss-sec">
            <h4>预警提示音 / 语音播报</h4>
            <div className="ss-row">
              <label className="ss-hint">方式</label>
              <select
                className="input"
                value={draft.audio.mode}
                onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, mode: event.target.value as ScreenAudioMode } }))}
              >
                {MODE_LABELS.map((mode) => (
                  <option key={mode.key} value={mode.key}>{mode.label}</option>
                ))}
              </select>
            </div>
            <div className="ss-row" style={{ alignItems: "flex-start" }}>
              <label className="ss-hint" style={{ paddingTop: 2 }}>触发</label>
              <div className="metric-checks">
                {TRIGGER_LABELS.map((trigger) => (
                  <label className="check" key={trigger.key}>
                    <input
                      type="checkbox"
                      checked={draft.audio.triggers.includes(trigger.key)}
                      onChange={(event) =>
                        setDraft((prev) => ({
                          ...prev,
                          audio: {
                            ...prev.audio,
                            triggers: event.target.checked
                              ? [...prev.audio.triggers, trigger.key]
                              : prev.audio.triggers.filter((item) => item !== trigger.key),
                          },
                        }))
                      }
                    />
                    {trigger.label}
                  </label>
                ))}
              </div>
            </div>
            <div className="ss-row">
              <label className="ss-hint">最短间隔</label>
              <input
                className="input"
                style={{ width: 66 }}
                type="number"
                min={0}
                max={600}
                value={draft.audio.min_gap_seconds}
                onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, min_gap_seconds: asInt(event.target.value, prev.audio.min_gap_seconds) } }))}
              />
              <span className="ss-hint">秒</span>
              <label className="ss-hint" style={{ marginLeft: 10 }}>持续提醒</label>
              <input
                className="input"
                style={{ width: 66 }}
                type="number"
                min={0}
                max={3600}
                value={draft.audio.repeat_seconds}
                onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, repeat_seconds: asInt(event.target.value, prev.audio.repeat_seconds) } }))}
              />
              <span className="ss-hint">秒</span>
            </div>

            <h4 style={{ marginTop: 12 }}>提示音</h4>
            <div className="ss-row">
              <label className="ss-hint">音高</label>
              <select
                className="input"
                style={{ width: 96 }}
                value={draft.audio.beep.tone}
                onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, beep: { ...prev.audio.beep, tone: asInt(event.target.value, prev.audio.beep.tone) } } }))}
              >
                <option value={440}>低 440</option>
                <option value={660}>中 660</option>
                <option value={880}>标准 880</option>
                <option value={1040}>高 1040</option>
              </select>
              <label className="ss-hint">次数</label>
              <input
                className="input"
                style={{ width: 56 }}
                type="number"
                min={1}
                max={5}
                value={draft.audio.beep.times}
                onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, beep: { ...prev.audio.beep, times: asInt(event.target.value, prev.audio.beep.times) } } }))}
              />
              <label className="ss-hint">音量</label>
              <input
                className="input"
                style={{ width: 66 }}
                type="number"
                min={0}
                max={1}
                step={0.02}
                value={draft.audio.beep.volume}
                onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, beep: { ...prev.audio.beep, volume: Number(event.target.value) } } }))}
              />
            </div>
            <div className="ss-row">
              <label className="ss-hint">单响时长</label>
              <input
                className="input"
                style={{ width: 70 }}
                type="number"
                min={100}
                max={2000}
                step={50}
                value={draft.audio.beep.duration_ms}
                onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, beep: { ...prev.audio.beep, duration_ms: asInt(event.target.value, prev.audio.beep.duration_ms) } } }))}
              />
              <span className="ss-hint">毫秒</span>
              <label className="ss-hint" style={{ marginLeft: 10 }}>连响间隔</label>
              <input
                className="input"
                style={{ width: 70 }}
                type="number"
                min={0}
                max={2000}
                step={20}
                value={draft.audio.beep.gap_ms}
                onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, beep: { ...prev.audio.beep, gap_ms: asInt(event.target.value, prev.audio.beep.gap_ms) } } }))}
              />
              <span className="ss-hint">毫秒</span>
              <button className="btn btn-sm" onClick={() => playBeep(draft.audio.beep)}>试听</button>
            </div>

            <h4 style={{ marginTop: 12 }}>语音播报</h4>
            <div className="ss-row">
              <label className="ss-hint">语速</label>
              <input
                className="input"
                style={{ width: 66 }}
                type="number"
                min={0.5}
                max={2}
                step={0.1}
                value={draft.audio.speak.rate}
                onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, speak: { ...prev.audio.speak, rate: Number(event.target.value) } } }))}
              />
              <label className="ss-hint">音量</label>
              <input
                className="input"
                style={{ width: 66 }}
                type="number"
                min={0}
                max={1}
                step={0.05}
                value={draft.audio.speak.volume}
                onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, speak: { ...prev.audio.speak, volume: Number(event.target.value) } } }))}
              />
              <label className="check">
                <input
                  type="checkbox"
                  checked={draft.audio.speak.routes}
                  onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, speak: { ...prev.audio.speak, routes: event.target.checked } } }))}
                />
                念出线路名
              </label>
            </div>
            <div className="ss-row">
              <label className="ss-hint">最长字数</label>
              <input
                className="input"
                style={{ width: 70 }}
                type="number"
                min={20}
                max={200}
                value={draft.audio.speak.max_chars}
                onChange={(event) => setDraft((prev) => ({ ...prev, audio: { ...prev.audio, speak: { ...prev.audio.speak, max_chars: asInt(event.target.value, prev.audio.speak.max_chars) } } }))}
              />
              <button
                className="btn btn-sm"
                onClick={() => {
                  const text = "3 条波次超时未复核，示例线路剩余 12 行截止 18:30";
                  if (!speakText(text, draft.audio.speak)) toast("当前浏览器不支持语音播报", "err");
                }}
              >
                试读
              </button>
            </div>
            <div className="ss-hint" style={{ marginTop: 8 }}>
              浏览器要求先有一次点击才能出声：大屏打开后点右上「启用声音」即可按此配置播报。
            </div>
          </div>
        </div>
      </div>
    </Modal>
  );
}
