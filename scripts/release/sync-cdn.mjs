#!/usr/bin/env node
/**
 * 将 dist-cdn/ 不可变静态资源幂等上传至阿里云 OSS（lan-cloud-webpage）对应产品前缀：
 * lanxin/apps/smart-retention/releases/compact-<16hex>/...
 */
import fs from "node:fs/promises";
import fsSync from "node:fs";
import path from "node:path";
import { createHash } from "node:crypto";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const HOMEPAGE_NM = "/Users/i/myCode/lanCloudAI/LAN_Web_Homepage/node_modules";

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
loadEnvFile(path.join(envRoot, "aliyun/oss.env"));
loadEnvFile(path.join(envRoot, "projects/lan-web-homepage.env"));

const required = [
  "ALIYUN_ACCESS_KEY_ID",
  "ALIYUN_ACCESS_KEY_SECRET",
  "ALIYUN_OSS_REGION",
  "ALIYUN_OSS_BUCKET",
  "ALIYUN_OSS_ENDPOINT",
];
const missing = required.filter((k) => !process.env[k]);
if (missing.length) {
  throw new Error(`Missing Aliyun OSS env vars: ${missing.join(", ")}`);
}

const req = createRequire(
  fsSync.existsSync(HOMEPAGE_NM) ? path.join(HOMEPAGE_NM, "ali-oss/package.json") : import.meta.url
);
const OSS = req("ali-oss");

const manifest = JSON.parse(await fs.readFile(path.join(ROOT, "release-manifest.json"), "utf8"));
if (!/^lanxin\/apps\/smart-retention\/releases\/compact-[a-f0-9]{16}$/.test(manifest.cdnPrefix)) {
  throw new Error(`Unexpected cdnPrefix: ${manifest.cdnPrefix}`);
}

const CONTENT_TYPES = {
  ".js": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".webp": "image/webp",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".ico": "image/x-icon",
  ".woff2": "font/woff2",
  ".woff": "font/woff",
  ".ttf": "font/ttf",
  ".txt": "text/plain; charset=utf-8",
  ".pdf": "application/pdf",
};
const sha256 = (buf) => createHash("sha256").update(buf).digest("hex");

const client = new OSS({
  region: process.env.ALIYUN_OSS_REGION,
  bucket: process.env.ALIYUN_OSS_BUCKET,
  endpoint: process.env.ALIYUN_OSS_ENDPOINT,
  accessKeyId: process.env.ALIYUN_ACCESS_KEY_ID,
  accessKeySecret: process.env.ALIYUN_ACCESS_KEY_SECRET,
  secure: true,
  timeout: 120_000,
});

let next = 0;
const uploaded = [];
await Promise.all(
  Array.from({ length: 6 }, async () => {
    while (next < manifest.cdnFiles.length) {
      const file = manifest.cdnFiles[next++];
      const local = path.join(ROOT, "dist-cdn", file.path);
      if (!file.key.startsWith(`${manifest.cdnPrefix}/`)) {
        throw new Error(`Asset outside release prefix: ${file.key}`);
      }
      const data = await fs.readFile(local);
      if (data.length !== file.bytes || sha256(data) !== file.sha256) {
        throw new Error(`Build artifact changed since manifest: ${file.path}`);
      }
      let existing = null;
      try {
        existing = await client.head(file.key);
      } catch (err) {
        if (!["NoSuchKey", "NotFound"].includes(err.code) && err.status !== 404) throw err;
      }
      if (existing) {
        if (existing.res.headers["x-oss-meta-sha256"] !== file.sha256) {
          throw new Error(`Immutable key hash collision: ${file.key}`);
        }
      } else {
        await client.put(file.key, data, {
          headers: {
            "Content-Type": CONTENT_TYPES[path.extname(file.path)] || "application/octet-stream",
            "Cache-Control": "public, max-age=31536000, immutable",
            "x-oss-meta-sha256": file.sha256,
          },
        });
      }
      uploaded.push({
        path: file.path,
        key: file.key,
        bytes: file.bytes,
        sha256: file.sha256,
        alreadyPresent: Boolean(existing),
      });
    }
  })
);

await fs.mkdir(path.join(ROOT, "release-evidence"), { recursive: true });
await fs.writeFile(
  path.join(ROOT, "release-evidence/cdn-upload.json"),
  `${JSON.stringify(
    {
      release: manifest.release,
      cdnBase: manifest.cdnBase,
      uploadedAt: new Date().toISOString(),
      files: uploaded.sort((a, b) => a.path.localeCompare(b.path)),
    },
    null,
    2
  )}\n`
);

console.log(
  JSON.stringify({
    release: manifest.release,
    cdnBase: manifest.cdnBase,
    uploaded: uploaded.length,
    totalBytes: uploaded.reduce((sum, f) => sum + f.bytes, 0),
  })
);
