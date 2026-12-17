#!/usr/bin/env bash
set -euo pipefail

# Independent 10-second verification against the public npm package.
# Dynamically resolves the minified default-cap variable across patch builds
# (CLI 2.191.3: AP=1e3; CLI 2.191.1: Ak=1e3).
PKG_VER="${1:-2.191.3}"
TMPDIR_WORK="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_WORK"' EXIT

cd "$TMPDIR_WORK"
npm pack "@tencent-ai/codebuddy-code@${PKG_VER}" --silent
tar -xzf "tencent-ai-codebuddy-code-${PKG_VER}.tgz"

node -e '
  const fs = require("fs");
  const s = fs.readFileSync("package/dist/codebuddy-headless.js", "utf8");
  const m = s.match(/function\s+resolveSessionMaxItems\([^)]*process\.env\.CODEBUDDY_SESSION_MAX_ITEMS\s*,\s*\w+\s*=\s*([A-Za-z0-9_$]+)\)/);
  if (!m) { console.error("resolveSessionMaxItems not found"); process.exit(1); }
  const capVar = m[1], i = m.index;
  const up = s.slice(Math.max(0, i - 4000), i);
  const defs = [...up.matchAll(new RegExp("\\b" + capVar.replace(/\$/g, "\\$") + "\\s*=\\s*[^,;}\\n]+", "g"))];
  const j = s.indexOf("readLinesFromEnd");
  console.log("[1] default cap:", capVar, "->", defs.at(-1)?.[0]);
  console.log("[2] env resolver:", s.slice(i, i + 220));
  console.log("[3] stop condition:", s.slice(Math.max(0, j - 220), j + 80));
'
