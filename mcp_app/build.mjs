import { execFile } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const run = promisify(execFile);
const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
if (args.length > 1 || (args.length === 1 && !["--notice-only", "--app"].includes(args[0]))) {
  throw new Error("Usage: node build.mjs [--notice-only | --app]");
}
const noticeOnly = args[0] === "--notice-only";
const entry = noticeOnly ? "src/notice_card.ts" : "src/main.ts";
const outHtml = resolve(here, noticeOnly ? "../web/notice_card.html" : "../web/mcp_app.html");

// Linked worktrees can share the primary checkout's build tools.
async function esbuildPath() {
  const bin = "node_modules/@esbuild/" + process.platform + "-" + process.arch +
    (process.platform === "win32" ? "/esbuild.exe" : "/bin/esbuild");
  const roots = [here];
  try {
    const { stdout } = await run("git", ["rev-parse", "--path-format=absolute", "--git-common-dir"], {
      cwd: here, encoding: "utf8",
    });
    roots.push(resolve(dirname(stdout.trim()), "mcp_app"));
  } catch { /* A release archive may have no Git metadata. */ }
  for (const root of roots) {
    for (const rel of [bin, "node_modules/.bin/esbuild"]) {
      const path = resolve(root, rel);
      if (existsSync(path)) return path;
    }
  }
  return "esbuild";
}

const esbuild = await esbuildPath();
const { stdout: js } = await run(esbuild, [
  entry, "--bundle", "--format=iife", "--platform=browser", "--target=es2022",
  "--loader:.svg=dataurl", "--charset=utf8", "--minify",
], { cwd: here, encoding: "utf8", maxBuffer: 20 * 1024 * 1024 });
const jsBundle = js.replace(/<\/script>/gi, "<\\/script>");
const css = noticeOnly
  ? (await run(esbuild, ["src/notice_card.css", "--minify", "--target=es2022"], { cwd: here, encoding: "utf8" })).stdout.trim()
  : readFileSync(resolve(here, "src/styles.css"), "utf8");
const cssText = css.replace(/<\/style>/gi, "<\\/style>");
const title = noticeOnly ? "Ajia Harness Notice" : "Ajia Harness";
const markup = noticeOnly
  ? `<div id="notice-root"><p class="notice-placeholder" role="status">正在接收任务通知…</p></div>`
  : `<main id="app-root" class="app-root">
    <div class="loading-shell">正在连接 Ajia Harness...</div>
  </main>`;

const html = `<!doctype html>
<!-- Ajia Harness MCP App — MIT License (Copyright (c) 2026 Ajia Harness Contributors) -->
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>${title}</title>
  <style>${cssText}</style>
</head>
<body>
  ${markup}
  <script>${jsBundle}</script>
</body>
</html>
`;

const bytes = Buffer.byteLength(html);
if (bytes >= 10 * 1024 * 1024) throw new Error(`Bundle exceeds 10 MiB MCP App resource limit: ${bytes} bytes`);
mkdirSync(dirname(outHtml), { recursive: true });
writeFileSync(outHtml, html, "utf8");
console.log(`Built ${outHtml} (${(bytes / 1024).toFixed(1)} KiB)`);
