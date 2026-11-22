#!/usr/bin/env node
/* 首次配置辅助：打开可见 Chrome，人工登录并导航到查询页，然后抓取截图 / 各 frame 的 DOM 与控件清单。
 *
 * 用法：
 *   node setup_capture.js --config wms.config.json
 *   node setup_capture.js --url https://wms.example.com/
 *   node setup_capture.js --config pms.config.json --wait-file        # 不占用 stdin，等 logs/_capture_go 出现
 *
 * 说明（2026-11-22）：
 *   1) 现在会逐个 frame（含 iframe）抓取 URL 与控件清单 —— 门户型系统（如长安 PMS 的
 *      MenuShow/menuDisplay.do）报表在 iframe 里，只抓主文档会拿到一片空白。
 *   2) 加 --wait-file 后不再等待终端回车，而是轮询 logs/_capture_go 文件；适合由 Agent 远程
 *      控制节奏（人在浏览器里登录，Agent 建文件即开始抓取）。
 */
'use strict';

const fs = require('fs');
const path = require('path');
const readline = require('readline');

const ROOT = __dirname;
const DEFAULT_PUPPETEER = 'C:\\Users\\Administrator\\.dsh\\profiles\\desktop\\node_modules\\puppeteer-core';
const DEFAULT_CHROME = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe';
const GO_FILE = path.join(ROOT, 'logs', '_capture_go');

function loadJson(file, fallback) {
  try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch (_) { return fallback; }
}
function resolvePath(value) {
  return path.isAbsolute(value) ? value : path.resolve(ROOT, value);
}
function arg(name) {
  const index = process.argv.indexOf(name);
  return index >= 0 ? process.argv[index + 1] : null;
}
function hasFlag(name) {
  return process.argv.indexOf(name) >= 0;
}
function stamp() {
  return new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14);
}
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

/* 在某个 frame / page 内枚举可见控件（Page 与 Frame 接口同构，两处共用） */
async function collectControls(ctx) {
  return ctx.evaluate(() => {
    function selectorOf(el) {
      if (el.id) return '#' + CSS.escape(el.id);
      if (el.getAttribute('name')) return el.tagName.toLowerCase() + '[name="' + el.getAttribute('name') + '"]';
      const cls = (el.className || '').toString().trim().split(/\s+/).filter(Boolean).slice(0, 2);
      if (cls.length) return el.tagName.toLowerCase() + '.' + cls.map((c) => CSS.escape(c)).join('.');
      return el.tagName.toLowerCase();
    }
    const nodes = Array.from(document.querySelectorAll('input, textarea, select, button, a, li'));
    return nodes.filter((el) => {
      const style = getComputedStyle(el);
      return style.display !== 'none' && style.visibility !== 'hidden' && !!(el.offsetWidth || el.offsetHeight);
    }).map((el) => ({
      selector: selectorOf(el),
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || '',
      name: el.getAttribute('name') || '',
      id: el.id || '',
      className: (el.className || '').toString().slice(0, 120),
      onclick: (el.getAttribute('onclick') || '').slice(0, 300),
      formAction: (el.form && el.form.getAttribute('action')) || '',
      formTarget: (el.form && el.form.getAttribute('target')) || '',
      text: (el.innerText || el.value || el.getAttribute('placeholder') || el.getAttribute('aria-label') || el.getAttribute('title') || '').trim().slice(0, 80)
    }));
  });
}

async function waitForGo(useFile) {
  if (useFile) {
    fs.mkdirSync(path.dirname(GO_FILE), { recursive: true });
    try { fs.unlinkSync(GO_FILE); } catch (_) { /* 不存在 */ }
    console.log(`等待文件：${GO_FILE}（创建即开始抓取）`);
    while (!fs.existsSync(GO_FILE)) await sleep(1000);
    console.log('检测到 GO 文件，开始抓取。');
    return;
  }
  await new Promise((resolve) => {
    const rl = readline.createInterface({ input: process.stdin, output: process.stdout });
    rl.question('准备好后按 Enter：', () => { rl.close(); resolve(); });
  });
}

(async () => {
  const configPath = resolvePath(arg('--config') || 'wms.config.json');
  const config = loadJson(configPath, {});
  const url = arg('--url') || config.url;
  if (!url) {
    console.error('缺少 URL：请用 --url 或填写配置文件的 url');
    process.exit(1);
  }
  const puppeteerPath = process.env.PUPPETEER_CORE_PATH || config.puppeteerPath || DEFAULT_PUPPETEER;
  const puppeteer = require(puppeteerPath);
  const chromePath = config.chromePath || DEFAULT_CHROME;
  const userDataDir = resolvePath(config.profileDir || 'profile');
  fs.mkdirSync(userDataDir, { recursive: true });
  const browser = await puppeteer.launch({
    executablePath: chromePath,
    headless: false,
    userDataDir,
    args: ['--no-sandbox', '--disable-dev-shm-usage', '--window-size=1500,1000', '--no-first-run']
  });
  const page = await browser.newPage();
  await page.setViewport({ width: 1500, height: 1000 });
  console.log('打开：' + url);
  await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 60000 });
  console.log('');
  console.log('请在打开的浏览器里完成：');
  console.log('  1) 登录 PMS；');
  console.log('  2) 进入「派单监控表」页面（看清楚日期框里默认是什么、有没有数据）；');
  console.log('  3) 保持页面停在报表上，然后' + (hasFlag('--wait-file') ? '在对话里说一声（Agent 会建 GO 文件）' : '回到这个窗口按 Enter'));
  console.log('');
  await waitForGo(hasFlag('--wait-file'));

  const dir = path.join(ROOT, 'logs');
  fs.mkdirSync(dir, { recursive: true });
  const base = path.join(dir, 'setup-' + stamp());
  await page.screenshot({ path: base + '.png', fullPage: false });
  await page.screenshot({ path: base + '.full.png', fullPage: true }).catch(() => {});
  fs.writeFileSync(base + '.html', await page.content(), 'utf8');

  const frames = [];
  const mainControls = await collectControls(page).catch(() => []);
  frames.push({ url: page.url(), name: 'main', isMain: true, controls: mainControls });
  let fi = 0;
  for (const frame of page.frames()) {
    if (frame === page.mainFrame()) continue;
    fi += 1;
    let controls = [];
    try { controls = await collectControls(frame); } catch (_) { controls = []; }
    let html = '';
    try { html = await frame.content(); } catch (_) { html = ''; }
    if (html) {
      try { fs.writeFileSync(`${base}.frame${fi}.html`, html, 'utf8'); } catch (_) { /* ignore */ }
    }
    frames.push({ url: frame.url(), name: frame.name(), isMain: false, controls, htmlFile: html ? `${base}.frame${fi}.html` : '' });
  }
  fs.writeFileSync(base + '.frames.json', JSON.stringify(frames, null, 2), 'utf8');
  fs.writeFileSync(base + '.controls.json', JSON.stringify(mainControls, null, 2), 'utf8');

  console.log('');
  console.log('已保存：');
  console.log('  ' + base + '.png / .full.png');
  console.log('  ' + base + '.html');
  console.log('  ' + base + '.frames.json   ← 重点看这里（含 iframe）');
  console.log('');
  frames.forEach((f, i) => {
    console.log(`[${i}] ${f.isMain ? 'MAIN' : 'FRAME'} ${f.name || '-'}  ${f.url}`);
    console.log(`    控件 ${f.controls.length} 个`);
    f.controls
      .filter((c) => c.tag !== 'li')
      .slice(0, 40)
      .forEach((item) => console.log(`    ${item.selector}  <${item.tag}${item.type ? ' type=' + item.type : ''}>  ${item.text}`));
  });
  try { fs.unlinkSync(GO_FILE); } catch (_) { /* ignore */ }
  await browser.close();
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
