#!/usr/bin/env bash
set -euo pipefail

# Independent 10-second verification against the public npm package.
# Requirements: bash (or Git Bash / WSL), npm, tar, Node.js >= 16.6 (uses Array.prototype.at).
# Dynamically resolves the minified default-cap variable across patch builds
# (e.g., CLI 2.191.3: AP=1e3; CLI 2.191.1: Ak=1e3), including $-prefixed identifiers.

PKG_VER="${1:-2.191.3}"
TMPDIR_WORK="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_WORK"' EXIT

cd "$TMPDIR_WORK"
TGZ="$(npm pack "@tencent-ai/codebuddy-code@${PKG_VER}" | tail -n 1)"
if [[ -z "$TGZ" || ! -f "$TGZ" ]]; then
  echo "ERROR: npm pack did not produce a tarball for @tencent-ai/codebuddy-code@${PKG_VER}" >&2
  exit 1
fi
tar -xzf "$TGZ"

node -e '
  const fs = require("fs");
  const target = "package/dist/codebuddy-headless.js";
  if (!fs.existsSync(target)) {
    console.error("ERROR: expected file not found:", target);
    process.exit(1);
  }
  const s = fs.readFileSync(target, "utf8");
  const m = s.match(/function\s+resolveSessionMaxItems\([^)]*process\.env\.CODEBUDDY_SESSION_MAX_ITEMS\s*,\s*[A-Za-z0-9_$]+\s*=\s*([A-Za-z0-9_$]+)\)/);
  if (!m) {
    console.error("ERROR: resolveSessionMaxItems signature not found");
    process.exit(1);
  }
  const capVar = m[1], i = m.index;
  const up = s.slice(Math.max(0, i - 4000), i);
  const esc = capVar.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const re = new RegExp("(?<![A-Za-z0-9_$])" + esc + "\\s*=(?![=>])\\s*[^,;}\\n]+", "g");
  const defs = [...up.matchAll(re)];
  if (!defs.length) {
    console.error("ERROR: definition for default cap variable not found:", capVar);
    process.exit(1);
  }
  const j = s.indexOf("readLinesFromEnd");
  if (j < 0) {
    console.error("ERROR: readLinesFromEnd not found");
    process.exit(1);
  }
  console.log("[1] default cap:", capVar, "->", defs.at(-1)[0]);
  console.log("[2] env resolver:", s.slice(i, i + 220));
  console.log("[3] stop condition:", s.slice(Math.max(0, j - 220), j + 80));
'
