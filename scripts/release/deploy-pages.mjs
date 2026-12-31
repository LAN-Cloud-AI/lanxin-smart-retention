#!/usr/bin/env node
/**
 * 构建并部署 dist-global/ 至海外 Cloudflare Pages（retention-global-website -> global-retention.lancloudtech.com）
 */
import fsSync from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { buildProduction } from "./build-production.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const PROJECT = process.env.CF_PAGES_PROJECT || "retention-global-website";
const BRANCH = process.env.CF_PAGES_PRODUCTION_BRANCH || "main";
const HOMEPAGE_WRANGLER = "/Users/i/myCode/lanCloudAI/LAN_Web_Homepage/node_modules/.bin/wrangler";

function loadEnvFile(filePath) {
  if (!fsSync.existsSync(filePath)) return;
  const raw = fsSync.readFileSync(filePath, "utf8");
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const eq = trimmed.indexOf("=");
    if (eq <= 0) continue;
    const key = trimmed.slice(0, eq).trim();
    let val = trimmed.slice(eq + 1).trim();
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
      val = val.slice(1, -1);
    }
    if (!process.env[key]) process.env[key] = val;
  }
}

const envRoot = process.env.LANXIN_ENV_ROOT || path.join(process.env.HOME || "", ".config/lanxin/env");
loadEnvFile(path.join(envRoot, "cloudflare/pages.env"));

await buildProduction({ root: ROOT, target: "global" });

const wranglerCmd = fsSync.existsSync(HOMEPAGE_WRANGLER) ? HOMEPAGE_WRANGLER : "npx";
const wranglerArgs =
  wranglerCmd === "npx"
    ? ["wrangler", "pages", "deploy", "dist-global", `--project-name=${PROJECT}`, `--branch=${BRANCH}`, "--commit-dirty=true"]
    : ["pages", "deploy", "dist-global", `--project-name=${PROJECT}`, `--branch=${BRANCH}`, "--commit-dirty=true"];

const res = spawnSync(wranglerCmd, wranglerArgs, {
  cwd: ROOT,
  stdio: "inherit",
  env: process.env,
});
if (res.status !== 0) process.exit(res.status ?? 1);
console.log(`Deployed overseas Cloudflare Pages project: ${PROJECT}`);
