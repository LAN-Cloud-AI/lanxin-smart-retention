#!/usr/bin/env node
/**
 * 兰芯智能保客官网双通道生产构建器（纯 Node 内置模块，零外部依赖）：
 * - dist/        国内阿里云 Nginx 源站包（页面与样式内静态资源自动重写至 img.lancloudtech.com CDN）
 * - dist-cdn/    阿里云 OSS 不可变版本资源包（lanxin/apps/smart-retention/releases/compact-<16hex>/）
 * - dist-global/ 海外 Cloudflare Pages 包（同源相对路径 + _headers 全站 X-Robots-Tag: noindex, follow）
 */
import fs from "node:fs/promises";
import path from "node:path";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
export const ORIGIN = "https://retention.lancloudtech.com";
export const GLOBAL = "https://global-retention.lancloudtech.com";
export const CDN = "https://img.lancloudtech.com";
export const OSS_PRODUCT_PREFIX = "lanxin/apps/smart-retention/releases";

const isTextFile = (file) => /\.(?:html|js|css|svg|txt|xml|json)$/.test(file);
export const isStaticAsset = (file) =>
  /\.(?:js|css|svg|png|webp|jpe?g|gif|ico|avif|woff2?|ttf|otf|mp4|webm|pdf)$/.test(file);
const digest = (bytes) => createHash("sha256").update(bytes).digest("hex");

async function walk(directory, prefix = "") {
  const files = [];
  for (const entry of await fs.readdir(path.join(directory, prefix), { withFileTypes: true })) {
    const file = prefix + entry.name;
    if (entry.name.startsWith(".") || entry.name === "CNAME") continue;
    if (entry.isSymbolicLink()) throw new Error(`Symlinks are not allowed in website/: ${file}`);
    if (entry.isDirectory()) files.push(...(await walk(directory, `${file}/`)));
    else if (entry.isFile()) files.push(file);
  }
  return files.sort();
}

/**
 * 仅重写 HTML/CSS 中引用自本地静态资源（.css/.js/.svg/.png 等）的相对/根路径 URL；
 * 严格保留 canonical、og:*、twitter:*、JSON-LD 绝对规范 URL 与 HTML 站内导航链接不变。
 */
export function rewriteDomesticAssets(text, file, assets, cdnBase) {
  const rebase = (rawUrl) => {
    if (!rawUrl || /^(?:data:|blob:|#|mailto:|tel:|https?:|\/\/)/i.test(rawUrl)) return rawUrl;
    const [pathname] = rawUrl.split(/[?#]/, 1);
    const suffix = rawUrl.slice(pathname.length);
    const resolved = pathname.startsWith("/")
      ? pathname.slice(1)
      : path.posix.normalize(path.posix.join(path.posix.dirname(file), pathname));
    if (!assets.has(resolved)) return rawUrl;
    return `${cdnBase}/${resolved}${suffix}`;
  };

  if (file.endsWith(".html")) {
    return text.replace(
      /\b(href|src)=("([^"]+)"|'([^']+)')/gi,
      (all, attr, quoted, dqVal, sqVal) => {
        const val = dqVal !== undefined ? dqVal : sqVal;
        const quote = dqVal !== undefined ? '"' : "'";
        const next = rebase(val);
        return next === val ? all : `${attr}=${quote}${next}${quote}`;
      }
    );
  }

  if (file.endsWith(".css")) {
    return text.replace(/url\(\s*(["']?)([^"')\s]+)\1\s*\)/g, (all, quote, val) => {
      const next = rebase(val);
      return next === val ? all : `url(${quote}${next}${quote})`;
    });
  }

  return text;
}

const buildPagesHeaders = () => `/*
  X-Frame-Options: DENY
  X-Content-Type-Options: nosniff
  Referrer-Policy: strict-origin-when-cross-origin
  X-Robots-Tag: noindex, follow

/assets/*
  Cache-Control: public, max-age=604800
`;

export async function buildProduction({ root = ROOT, target = "both" } = {}) {
  if (!["both", "domestic", "global"].includes(target)) {
    throw new Error(`Unknown target: ${target}`);
  }
  const sourceDir = path.join(root, "website");
  const names = await walk(sourceDir);
  const source = new Map(
    await Promise.all(names.map(async (file) => [file, await fs.readFile(path.join(sourceDir, file))]))
  );

  const hash = createHash("sha256");
  hash.update(await fs.readFile(fileURLToPath(import.meta.url)));
  for (const [name, bytes] of source) {
    hash.update(name).update("\0").update(bytes).update("\0");
  }
  const release = `compact-${hash.digest("hex").slice(0, 16)}`;
  const cdnPrefix = `${OSS_PRODUCT_PREFIX}/${release}`;
  const cdnBase = `${CDN}/${cdnPrefix}`;
  const assets = new Set(names.filter(isStaticAsset));
  const cdnFiles = [];
  const outputs = [];

  for (const isGlobal of target === "both" ? [false, true] : [target === "global"]) {
    const outDir = path.join(root, isGlobal ? "dist-global" : "dist");
    await fs.rm(outDir, { recursive: true, force: true });
    if (!isGlobal) await fs.rm(path.join(root, "dist-cdn"), { recursive: true, force: true });

    for (const [file, bytes] of source) {
      let data = bytes;
      if (!isGlobal && isTextFile(file)) {
        data = Buffer.from(rewriteDomesticAssets(bytes.toString("utf8"), file, assets, cdnBase), "utf8");
      }
      const targetPath = path.join(outDir, file);
      await fs.mkdir(path.dirname(targetPath), { recursive: true });
      await fs.writeFile(targetPath, data);

      if (!isGlobal && isStaticAsset(file)) {
        const cdnPath = path.join(root, "dist-cdn", file);
        await fs.mkdir(path.dirname(cdnPath), { recursive: true });
        await fs.writeFile(cdnPath, data);
        cdnFiles.push({
          path: file,
          key: `${cdnPrefix}/${file}`,
          bytes: data.length,
          sha256: digest(data),
        });
      }
    }

    if (isGlobal) {
      await fs.writeFile(path.join(outDir, "_headers"), buildPagesHeaders(), "utf8");
    }
    outputs.push(outDir);
  }

  const manifest = {
    schemaVersion: 1,
    product: "lanxin-smart-retention",
    origin: ORIGIN,
    globalHost: GLOBAL,
    release,
    cdnBase,
    cdnPrefix,
    outputs: outputs.map((o) => path.basename(o)),
    cdnFiles,
  };
  if (target !== "global") {
    await fs.writeFile(path.join(root, "release-manifest.json"), `${JSON.stringify(manifest, null, 2)}\n`);
  }
  return manifest;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const target = process.argv.includes("--global")
    ? "global"
    : process.argv.includes("--domestic")
      ? "domestic"
      : "both";
  const result = await buildProduction({ target });
  console.log(
    JSON.stringify({
      release: result.release,
      cdnBase: result.cdnBase,
      outputs: result.outputs,
      cdnAssetCount: result.cdnFiles.length,
    })
  );
}
