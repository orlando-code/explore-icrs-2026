#!/usr/bin/env node
/**
 * Copy deployable static assets for hosting under a subpath (e.g. /explore-icrs-2026/).
 *
 * Usage:
 *   node scripts/site/bundle_static_site.mjs <target-dir> [--base-path=/explore-icrs-2026]
 */

import { cpSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..", "..");

const args = process.argv.slice(2);
const basePathArg = args.find((arg) => arg.startsWith("--base-path="));
const basePath = basePathArg ? basePathArg.split("=")[1] : "/explore-icrs-2026";
const canonicalUrl = `https://orlando-codes.com${basePath.endsWith("/") ? basePath : `${basePath}/`}`;
const targetDir = args.find((arg) => !arg.startsWith("--"));
if (!targetDir) {
  console.error("Usage: node scripts/site/bundle_static_site.mjs <target-dir> [--base-path=/explore-icrs-2026]");
  process.exit(1);
}

const resolvedTargetDir = path.resolve(targetDir);

/** The target is wiped below: refuse the repo, anything containing it, or anything inside a source folder. */
export function isUnsafeTarget(target, root = ROOT) {
  const within = (child, parent) => {
    const rel = path.relative(parent, child);
    return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
  };
  return within(root, target) || ["css", "js", "assets", "data"].some((entry) => within(target, path.join(root, entry)));
}
if (isUnsafeTarget(resolvedTargetDir)) {
  console.error(`Refusing to bundle into ${resolvedTargetDir}: it would delete repository files.`);
  process.exit(1);
}

function patchIndexHtml(html) {
  let next = html;
  next = next.replace(
    /(<meta name="icrs-base-path" content=")[^"]*(")/,
    `$1${basePath}$2`
  );
  next = next.replace(
    /(<meta\s+name="icrs-canonical-url"\s+content=")[^"]*(")/,
    `$1${canonicalUrl}$2`
  );
  next = next.replace(
    /<link rel="canonical" href="[^"]*"/,
    `<link rel="canonical" href="${canonicalUrl}"`
  );
  return next;
}

rmSync(resolvedTargetDir, { recursive: true, force: true });
mkdirSync(resolvedTargetDir, { recursive: true });

for (const entry of ["css", "js", "assets"]) {
  cpSync(path.join(ROOT, entry), path.join(resolvedTargetDir, entry), { recursive: true });
}

mkdirSync(path.join(resolvedTargetDir, "data"), { recursive: true });
cpSync(
  path.join(ROOT, "data", "offset-registrations.json"),
  path.join(resolvedTargetDir, "data", "offset-registrations.json")
);
cpSync(
  path.join(ROOT, "data", "geography"),
  path.join(resolvedTargetDir, "data", "geography"),
  { recursive: true }
);

// GitHub Pages-style hosts serve 404.html for /<base>/<tab> deep links (see js/router.js).
cpSync(path.join(ROOT, "404.html"), path.join(resolvedTargetDir, "404.html"));

const indexHtml = patchIndexHtml(readFileSync(path.join(ROOT, "index.html"), "utf8"));
writeFileSync(path.join(resolvedTargetDir, "index.html"), indexHtml);

console.log(`Bundled static site to ${resolvedTargetDir}`);
console.log(`  base path: ${basePath}`);
console.log(`  canonical: ${canonicalUrl}`);
