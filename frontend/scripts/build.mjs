// 前端构建入口：把 esbuild 的临时目录固定到项目内，避免 Windows 上
// %TEMP%（C:\Users\...\AppData\Local\Temp）清理被拒导致的
// `[vite:esbuild-transpile] remove ...: Access is denied.`。
//
// 用法：npm run build（等价于原来的 `tsc --noEmit && vite build`）
import { spawnSync } from "node:child_process";
import { mkdirSync, rmSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const tmpDir = path.join(root, ".build-tmp");

function cleanTmp() {
  for (let i = 0; i < 5; i++) {
    try {
      rmSync(tmpDir, { recursive: true, force: true });
      return;
    } catch {
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 200);
    }
  }
}

function run(entry, args) {
  const result = spawnSync(process.execPath, [path.join(root, "node_modules", ...entry), ...args], {
    cwd: root,
    stdio: "inherit",
    env: { ...process.env, TMP: tmpDir, TEMP: tmpDir, TEMPDIR: tmpDir },
  });
  if (result.error) throw result.error;
  if (result.status !== 0) {
    cleanTmp();
    process.exit(result.status ?? 1);
  }
}

mkdirSync(tmpDir, { recursive: true });
try {
  run(["typescript", "bin", "tsc"], ["--noEmit"]);
  run(["vite", "bin", "vite.js"], ["build"]);
} finally {
  cleanTmp();
}
