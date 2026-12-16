import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const outHtml = resolve(here, "../web/mcp_app.html");

// Linked worktrees can share the primary checkout's build tools.
function esbuildPath() {
  const bin = "node_modules/@esbuild/" + process.platform + "-" + process.arch +
    (process.platform === "win32" ? "/esbuild.exe" : "/bin/esbuild");
  const roots = [here];
  try {
    const common = execFileSync("git", ["rev-parse", "--path-format=absolute", "--git-common-dir"], {
      cwd: here, encoding: "utf8", stdio: ["ignore", "pipe", "ignore"],
    }).trim();
    roots.push(resolve(dirname(common), "mcp_app"));
  } catch { /* A release archive may have no Git metadata. */ }
  for (const root of roots) {
    for (const rel of [bin, "node_modules/.bin/esbuild"]) {
      const path = resolve(root, rel);
      if (existsSync(path)) return path;
    }
  }
  return "esbuild";
}

const jsBundle = execFileSync(esbuildPath(), [
  "src/main.ts", "--bundle", "--format=iife", "--platform=browser", "--target=es2022",
  "--loader:.svg=dataurl", "--charset=utf8", "--minify",
], { cwd: here, encoding: "utf8", maxBuffer: 20 * 1024 * 1024 }).replace(/<\/script>/gi, "<\\/script>");
const cssText = readFileSync(resolve(here, "src/styles.css"), "utf8").replace(/<\/style>/gi, "<\\/style>");

const html = `<!doctype html>
<!-- Ajia Harness MCP App — MIT License (Copyright (c) 2026 Ajia Harness Contributors) -->
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Ajia Harness</title>
  <style>${cssText}</style>
</head>
<body>
  <main id="app-root" class="app-root">
    <div class="loading-shell">正在连接 Ajia Harness...</div>
  </main>
  <script>${jsBundle}</script>
</body>
</html>
`;

const bytes = Buffer.byteLength(html);
if (bytes >= 10 * 1024 * 1024) throw new Error(`Bundle exceeds 10 MiB MCP App resource limit: ${bytes} bytes`);
mkdirSync(dirname(outHtml), { recursive: true });
writeFileSync(outHtml, html, "utf8");
console.log(`Built ${outHtml} (${(bytes / 1024).toFixed(1)} KiB)`);
