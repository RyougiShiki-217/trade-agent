import { cpSync, mkdirSync, rmSync } from "node:fs";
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

cpSync(join(import.meta.dir, "src/styles.css"), join(dist, "assets/styles.css"));
cpSync(join(import.meta.dir, "index.html"), join(dist, "index.html"));
console.log("Built frontend successfully into ./dist");
