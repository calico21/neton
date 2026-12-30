import fs from "node:fs";
import path from "node:path";

const root = process.cwd();
const cesiumBuild = path.join(root, "node_modules", "cesium", "Build", "Cesium");
const dest = path.join(root, "public", "cesium");
const dirs = ["Workers", "ThirdParty", "Assets", "Widgets"];

if (!fs.existsSync(cesiumBuild)) {
  console.warn("[copy-cesium] node_modules/cesium/Build/Cesium not found; skipping.");
  process.exit(0);
}

fs.mkdirSync(dest, { recursive: true });
for (const dir of dirs) {
  const src = path.join(cesiumBuild, dir);
  const target = path.join(dest, dir);
  if (fs.existsSync(src)) {
    fs.cpSync(src, target, { recursive: true, force: true });
  }
}
const cesiumJsSrc = path.join(cesiumBuild, "Cesium.js");
if (fs.existsSync(cesiumJsSrc)) {
  fs.cpSync(cesiumJsSrc, path.join(dest, "Cesium.js"), { force: true });
}
console.log("[copy-cesium] Copied Cesium static assets + Cesium.js to public/cesium/");
