import { execFile } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const run = promisify(execFile);
const here = dirname(fileURLToPath(import.meta.url));
const entry = resolve(here, "src/main.ts");
const cssPath = resolve(here, "src/styles.css");
const outHtml = resolve(here, "../web/mcp_app.html");

async function resolveNodeModulesDirs() {
  const dirs = [];
  const localNm = resolve(here, "node_modules");
  if (existsSync(localNm)) dirs.push(localNm);
  try {
    const { stdout } = await run("git", ["-C", here, "rev-parse", "--path-format=absolute", "--git-common-dir"], {
      encoding: "utf8",
    });
    const commonDir = stdout.trim();
    if (commonDir) {
      const mainNm = resolve(dirname(commonDir), "mcp_app/node_modules");
      if (existsSync(mainNm) && !dirs.includes(mainNm)) dirs.push(mainNm);
    }
  } catch {
    // ignore outside git
  }
  return dirs;
}

function findEsbuild(nmDirs) {
  for (const nm of nmDirs) {
    for (const rel of ["@esbuild/linux-x64/bin/esbuild", ".bin/esbuild"]) {
      const candidate = resolve(nm, rel);
      if (existsSync(candidate)) return candidate;
    }
  }
  return "esbuild";
}

const nmDirs = await resolveNodeModulesDirs();
const esbuildBin = findEsbuild(nmDirs);
const env = { ...process.env };
if (nmDirs.length) {
  env.NODE_PATH = [env.NODE_PATH, ...nmDirs].filter(Boolean).join(":");
}

const { stdout } = await run(
  esbuildBin,
  [
    entry,
    "--bundle",
    "--format=iife",
    "--platform=browser",
    "--target=es2022",
    "--loader:.svg=dataurl",
    "--minify",
  ],
  { cwd: here, env, encoding: "utf8", maxBuffer: 20 * 1024 * 1024 }
);
const jsBundle = stdout.replace(/<\/script>/gi, "<\\/script>");

const cssText = readFileSync(cssPath, "utf8").replace(/<\/style>/gi, "<\\/style>");

const legalNotice = [
  "Ajia Harness MCP App Bundle — MIT License (Copyright (c) 2026 Ajia Harness Contributors)",
  "Includes third-party libraries (see THIRD_PARTY_NOTICES.md for full license texts):",
  "  - @modelcontextprotocol/ext-apps@2.0.4 (MIT / Apache-2.0) — Copyright (c) 2024-2025 Model Context Protocol a Series of LF Projects, LLC.",
  "  - @modelcontextprotocol/client@2.4.0 & @modelcontextprotocol/core@2.4.0 (Apache-2.0)",
  "  - zod@3.25.76 / @standard-schema/spec@1.1.0 (MIT) — Copyright (c) 2025 Colin McDonnell",
].join("\n");

const html = `<!doctype html>
<!--
${legalNotice}
-->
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

mkdirSync(dirname(outHtml), { recursive: true });
writeFileSync(outHtml, html, "utf8");
const bytes = statSync(outHtml).size;
console.log(`Built ${outHtml} (${(bytes / 1024).toFixed(1)} KiB)`);
if (bytes >= 10 * 1024 * 1024) {
  throw new Error(`Bundle exceeds 10 MiB MCP App resource limit: ${bytes} bytes`);
}
