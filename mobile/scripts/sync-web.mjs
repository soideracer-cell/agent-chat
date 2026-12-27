import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const mobileDir = path.resolve(__dirname, "..");
const repoRoot = path.resolve(mobileDir, "..");
const srcWeb = path.join(repoRoot, "web");
const dstWww = path.join(mobileDir, "www");
const bridgeFile = path.join(mobileDir, "native-bridge.js");

if (!fs.existsSync(srcWeb)) {
  console.error(`Source web directory missing: ${srcWeb}`);
  process.exit(1);
}

fs.rmSync(dstWww, { recursive: true, force: true });
fs.cpSync(srcWeb, dstWww, { recursive: true });
fs.copyFileSync(bridgeFile, path.join(dstWww, "native-bridge.js"));

// Inject native-bridge.js strictly in mobile/www/index.html BEFORE app.js runs.
const indexPath = path.join(dstWww, "index.html");
let html = fs.readFileSync(indexPath, "utf8");
const marker = '<script type="module" src="./app.js"></script>';
const injection = '<script src="./native-bridge.js"></script>\n  ' + marker;
if (!html.includes("native-bridge.js")) {
  if (!html.includes(marker)) {
    console.error("Failed to locate app.js script tag in index.html");
    process.exit(1);
  }
  html = html.replace(marker, injection);
  fs.writeFileSync(indexPath, html, "utf8");
}

console.log(`Synced ${srcWeb} -> ${dstWww} (with native-bridge.js)`);
