// Run with node demo/build-focus-folders.mjs [output.html] from any directory.
import { build } from "vite";
import react from "@vitejs/plugin-react";
import { writeFile } from "node:fs/promises";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";

const path = (relative) => fileURLToPath(new URL(relative, import.meta.url));
const result = await build({
  root: path("../"),
  configFile: false,
  envDir: false,
  publicDir: false,
  base: "./",
  plugins: [react(), {
    name: "focus-folder-preview",
    enforce: "pre",
    resolveId(id, importer) {
      if (importer !== path("../src/features/focus-users/FocusUsersPage.tsx")) return;
      if (id === "./AccountSidebar") return path("./FocusFolderSidebar.tsx");
      if (id === "../../services/focusUsers") return path("./focus-preview-data.ts");
    }
  }],
  build: {
    write: false,
    cssCodeSplit: false,
    assetsInlineLimit: Number.MAX_SAFE_INTEGER,
    rollupOptions: {
      input: path("./focus-folder-preview.tsx"),
      output: { format: "iife", inlineDynamicImports: true }
    }
  }
});
const script = result.output.find((item) => item.type === "chunk").code.replace(/<\/script/gi, "<\\/script");
const styles = result.output.find((item) => item.fileName.endsWith(".css")).source;
const html = `<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'">
<title>重点用户管理 · 本地预览</title><style>${styles}</style></head>
<body><div id="root"></div><script>${script}</script></body></html>`;
await writeFile(process.argv[2] ? resolve(process.argv[2]) : path("./focus-user-folders.html"), html);
