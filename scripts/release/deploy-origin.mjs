#!/usr/bin/env node
/**
 * 原子化发布 dist/ 至国内阿里云源站（lanxin-official-direct -> /var/www/retention-lancloudtech-current）
 * 用法：node scripts/release/deploy-origin.mjs --apply
 */
import fs from "node:fs/promises";
import path from "node:path";
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const HOST = process.env.LANXIN_ORIGIN_HOST || "lanxin-official-direct";
const RELEASES_DIR = "/var/www/retention-lancloudtech-releases";
const CURRENT_LINK = "/var/www/retention-lancloudtech-current";

if (!process.argv.includes("--apply")) {
  console.error("Refusing to mutate production origin without --apply.");
  process.exit(2);
}

const manifest = JSON.parse(await fs.readFile(path.join(ROOT, "release-manifest.json"), "utf8"));
const release = manifest.release;
if (!/^compact-[a-f0-9]{16}$/.test(release)) {
  throw new Error(`Invalid release id: ${release}`);
}

const distDir = path.join(ROOT, "dist");
async function walk(dir, prefix = "") {
  const out = [];
  for (const e of await fs.readdir(path.join(dir, prefix), { withFileTypes: true })) {
    const rel = prefix + e.name;
    if (e.isDirectory()) out.push(...(await walk(dir, `${rel}/`)));
    else if (e.isFile()) out.push(rel);
  }
  return out.sort();
}

const files = await walk(distDir);
const checksumLines = [];
for (const rel of files) {
  const buf = await fs.readFile(path.join(distDir, rel));
  const sum = createHash("sha256").update(buf).digest("hex");
  checksumLines.push(`${sum}  ${rel}`);
}
const shaContent = `${checksumLines.join("\n")}\n`;

const remoteStage = `${RELEASES_DIR}/${release}`;
const tarProc = spawnSync(
  "bash",
  [
    "-lc",
    `set -euo pipefail
tar -C "${distDir}" -czf - . | ssh "${HOST}" 'set -euo pipefail
mkdir -p "${RELEASES_DIR}"
rm -rf "${remoteStage}.tmp"
mkdir -p "${remoteStage}.tmp"
tar -xzf - -C "${remoteStage}.tmp"
'`,
  ],
  { stdio: "inherit" }
);
if (tarProc.status !== 0) process.exit(tarProc.status ?? 1);

const verifySwitch = spawnSync(
  "ssh",
  [
    HOST,
    `set -euo pipefail
cd "${remoteStage}.tmp"
sha256sum -c - >/dev/null
rm -rf "${remoteStage}"
mv "${remoteStage}.tmp" "${remoteStage}"
ln -sfn "${remoteStage}" "${CURRENT_LINK}.next"
mv -Tf "${CURRENT_LINK}.next" "${CURRENT_LINK}"
ls -ld "${CURRENT_LINK}"
`,
  ],
  { input: shaContent, stdio: ["pipe", "inherit", "inherit"] }
);
if (verifySwitch.status !== 0) process.exit(verifySwitch.status ?? 1);

await fs.mkdir(path.join(ROOT, "release-evidence"), { recursive: true });
await fs.writeFile(
  path.join(ROOT, "release-evidence/origin-deploy.json"),
  `${JSON.stringify({ host: HOST, release, currentLink: CURRENT_LINK, files: files.length, deployedAt: new Date().toISOString() }, null, 2)}\n`
);
console.log(JSON.stringify({ host: HOST, release, currentLink: CURRENT_LINK, files: files.length }));
