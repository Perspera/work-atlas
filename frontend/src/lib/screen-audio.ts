/** 大屏预警声音/语音播报：纯前端 Web Audio + speechSynthesis，不依赖外部资源。 */
import type { ScreenAudioConfig, ScreenBeepConfig, ScreenSpeakConfig } from "./types";

export interface ScreenAlertState {
  overdue: { route: string; remaining: number; deadline: string }[];
  due_soon: { route: string; deadline: string }[];
}

export interface SpeakOptions {
  rate: number;
  volume: number;
}

/** 按配置播放提示音（支持连响、音高、音量、单响时长与间隔）。 */
export function playBeep(beep: ScreenBeepConfig) {
  try {
    const Ctx =
      window.AudioContext ||
      (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!Ctx) return;
    const ctx = new Ctx();
    const times = Math.max(1, Math.min(5, Math.round(beep.times || 1)));
    const tone = Math.max(200, Number(beep.tone) || 880);
    const volume = Math.max(0, Math.min(1, Number(beep.volume ?? 0.08)));
    const duration = Math.max(0.1, Math.min(2, (Number(beep.duration_ms) || 600) / 1000));
    const gap = Math.max(0, Math.min(2, (Number(beep.gap_ms) || 220) / 1000));
    const step = duration + gap;
    for (let i = 0; i < times; i += 1) {
      const at = ctx.currentTime + i * step;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(tone, at);
      // 首尾各留 15ms 渐变，避免爆音。
      gain.gain.setValueAtTime(0, at);
      gain.gain.linearRampToValueAtTime(volume, at + 0.015);
      gain.gain.setValueAtTime(volume, at + duration - 0.02);
      gain.gain.linearRampToValueAtTime(0, at + duration);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(at);
      osc.stop(at + duration + 0.02);
    }
    window.setTimeout(() => void ctx.close(), (times * step + 0.3) * 1000);
  } catch {
    /* 浏览器未授权音频时忽略 */
  }
}

/** 把当前预警拼成一句播报词，超过 max_chars 截断并补「等」。 */
export function buildAlertText(state: ScreenAlertState, speak: ScreenSpeakConfig): string {
  const parts: string[] = [];
  const overdue = state.overdue || [];
  if (overdue.length) {
    parts.push(`${overdue.length} 条波次超时未复核`);
    if (speak.routes) {
      overdue.slice(0, 3).forEach((item) => {
        parts.push(`${item.route}剩余${item.remaining}行截止${item.deadline}`);
      });
    }
  }
  const dueSoon = state.due_soon || [];
  if (dueSoon.length) {
    parts.push(`${dueSoon.length} 条波次临近截止`);
    if (speak.routes) {
      dueSoon.slice(0, 3).forEach((item) => parts.push(`${item.route}截止${item.deadline}`));
    }
  }
  let text = parts.join("，");
  const limit = Math.max(20, Math.min(200, Math.round(speak.max_chars || 80)));
  if (text.length > limit) text = `${text.slice(0, limit - 1)}等`;
  return text;
}

/** 语音播报；不支持或合成失败时返回 false，由调用方回落提示音。 */
export function speakText(text: string, options: SpeakOptions): boolean {
  if (!text) return false;
  try {
    const synth = window.speechSynthesis;
    if (!synth || typeof window.SpeechSynthesisUtterance !== "function") return false;
    const utter = new SpeechSynthesisUtterance(text);
    utter.lang = "zh-CN";
    utter.rate = Math.max(0.5, Math.min(2, Number(options.rate) || 1));
    utter.volume = Math.max(0, Math.min(1, Number(options.volume ?? 0.9)));
    synth.cancel();
    synth.speak(utter);
    return true;
  } catch {
    return false;
  }
}

/** 按 audio.mode 播报：both 时先响提示音再念。 */
export function playAlert(audio: ScreenAudioConfig, state: ScreenAlertState) {
  if (audio.mode === "off") return;
  const text = buildAlertText(state, audio.speak);
  if (audio.mode === "beep") {
    playBeep(audio.beep);
    return;
  }
  const spoken = speakText(text, audio.speak);
  if (audio.mode === "speak") {
    if (!spoken) playBeep(audio.beep);
    return;
  }
  playBeep(audio.beep);
  if (!spoken) window.setTimeout(() => playBeep(audio.beep), 900);
}
