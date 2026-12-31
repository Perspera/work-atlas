// 轻量真值表测试：直接用仓库已有的 typescript 转译 sseScope.ts，不新增依赖、不启动浏览器。
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const here = path.dirname(fileURLToPath(import.meta.url));
const sourcePath = path.resolve(here, "../src/lib/sseScope.ts");
const source = fs.readFileSync(sourcePath, "utf8");
const output = ts.transpileModule(source, {
  fileName: sourcePath,
  compilerOptions: {
    module: ts.ModuleKind.ESNext,
    target: ts.ScriptTarget.ES2022,
  },
}).outputText;
const dataUrl = "data:text/javascript;base64," + Buffer.from(output, "utf8").toString("base64");
const { isScopeRelevant } = await import(dataUrl);

let passed = 0;
let failed = 0;
for (const [name, scope, selected, expected] of [
  ["单仓视角：本仓事件放行", "warehouse:WMWHSE1", "WMWHSE1", true],
  ["单仓视角：其它仓事件跳过", "warehouse:WMWHSE2", "WMWHSE1", false],
  ["单仓视角：global 放行", "global", "WMWHSE1", true],
  ["单仓视角：仓号前缀不误判（WMWHSE10 ≠ WMWHSE1）", "warehouse:WMWHSE10", "WMWHSE1", false],
  ["未选仓（全部/总部多仓）：其它仓事件也放行", "warehouse:WMWHSE2", "", true],
  ["未选仓：global 放行", "global", "", true],
  ["未选仓：null 视为全部", "warehouse:WMWHSE2", null, true],
  ["scope 缺失：fail-safe 放行", undefined, "WMWHSE1", true],
  ["scope 为 null：fail-safe 放行", null, "WMWHSE1", true],
  ["未知 scope：fail-safe 放行", "users:7", "WMWHSE1", true],
  ["畸形 warehouse scope（空仓号）：fail-safe 放行", "warehouse:", "WMWHSE1", true],
  ["畸形 warehouse scope（逗号列表）：fail-safe 放行", "warehouse:WMWHSE1,WMWHSE2", "WMWHSE1", true],
  ["多 scope 列表：任一相关即放行", ["warehouse:WMWHSE2", "warehouse:WMWHSE1"], "WMWHSE1", true],
  ["多 scope 列表：含 global 即放行", ["warehouse:WMWHSE2", "global"], "WMWHSE1", true],
  ["多 scope 列表：全部不相关则跳过", ["warehouse:WMWHSE2", "warehouse:WMWHSE3"], "WMWHSE1", false],
  ["空 scope 列表：fail-safe 放行", [], "WMWHSE1", true],
]) {
  const actual = isScopeRelevant(scope, selected);
  if (actual === expected) {
    passed += 1;
    console.log("OK   " + name);
  } else {
    failed += 1;
    console.log("FAIL " + name + " :: expected " + expected + ", got " + actual);
  }
}
console.log(`PASSED=${passed} FAILED=${failed}`);
process.exitCode = failed === 0 ? 0 : 1;
