import { cpSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const dist = join(import.meta.dir, "dist");
rmSync(dist, { recursive: true, force: true });
mkdirSync(join(dist, "assets"), { recursive: true });

const result = await Bun.build({
  entrypoints: [join(import.meta.dir, "src/main.tsx")],
  outdir: join(dist, "assets"),
  target: "browser",
  minify: true,
  splitting: false,
  naming: "[name].[ext]",
});

if (!result.success) {
  console.error("Build failed:");
  for (const log of result.logs) {
    console.error(log);
  }
  process.exit(1);
}

const buildTag = Date.now().toString();
cpSync(join(import.meta.dir, "src/styles.css"), join(dist, "assets/styles.css"));
const html = readFileSync(join(import.meta.dir, "index.html"), "utf-8")
  .replace("/assets/styles.css", `/assets/styles.css?v=${buildTag}`)
  .replace("/assets/main.js", `/assets/main.js?v=${buildTag}`);
writeFileSync(join(dist, "index.html"), html, "utf-8");
console.log("Built frontend successfully into ./dist");
