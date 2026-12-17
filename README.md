# How a 1,000-Item JSONL Loader Silently Busts 99.8% LLM KV-Cache Prefixes

## Summary

In long-context coding agents backed by prefix-cached LLMs, a subtle mismatch between disk-persistence loading and token-based compaction can silently invalidate 99%+ of the KV-cache and multiply per-turn API spend by 30x–45x.

While running long-horizon engineering tasks over ~6 weeks on a 1M-context coding agent stack (WorkBuddy Desktop `v5.12.1–v5.13.1` and `@tencent-ai/codebuddy-code` CLI `v2.190.0–v2.191.3`, calling DeepSeek long-context endpoints), I observed these exact single-step credit spikes (typically 32.3x–45.2x over warm cached turns; theoretically 20x–50x depending on context length) despite continuous conversation within the same session, unchanged system prompts, and short inter-turn intervals.

Auditing local `.jsonl` session transcripts and inspecting the publicly published CLI package narrowed the behavior to two coupled architectural defects:

1. Client-side head-slicing on disk reload (`DEFAULT_SESSION_MAX_ITEMS = 1000`): On session reload or resume, the persistence loader reads backward from the end of the `.jsonl` file and stops after ~1,000 entries at the earliest `user` message boundary, dropping the oldest turn(s) while retaining the system header. Because LLM prefix caching requires exact prefix matching from token 0, trimming 6%–9% from the front invalidates 90%–99%+ of the remaining KV-cache. Worse, in tool-heavy agent loops, capping history at 1,000 JSONL lines keeps effective token counts around `350K–550K`, structurally starving token-based auto-compaction (`810K–920K`) so it never triggers.
2. Backend cache collapses on monotonic input: Even when zero bytes of history are dropped and input grows monotonically, adjacent requests separated by under 10 seconds periodically drop from `99.8%` cache hit to `512` cached tokens (`0.1%`), then snap right back to `99.9%` on the next turn. This pattern is consistent with stateless per-request routing across isolated KV-cache pools (upstream vs. self-hosted) and/or intermittent cache eviction on self-hosted pools.

Because neither the desktop UI nor CLI displays live cache-hit ratios or miss alerts, both failure modes are objectively invisible to end users during normal use.

---

## 1. Two Distinct Failure Signatures (With Sub-Minute Hot-State Proofs)

Inspecting consecutive `usage` records in local session transcripts separates the anomalies into two clean signatures (line numbers such as `L2433` refer to line offsets in my local `.jsonl` files):

### Pattern A2: Sub-Minute Minor Input Dip (6%), Catastrophic Cache Collapse
To rule out 5-minute TTL expiration, consider this strictly sub-minute event (`2026-12-14 04:59:20 UTC+8`, `DeepSeek-V4.1-Flash`, `CodeBuddy CLI v2.191.1`):

- Turn N (`04:58:35`): `input_tokens = 402,360`, `cache_read = 401,920` (`99.89%` hit), cost `0.35` credits.
- Turn N+1 (`04:59:20`, `Δt = 44.6s`): `input_tokens = 378,146` (`94.0%` retained), `cache_read = 26,880` (`7.11%` hit).
- Impact: `375,040` cached tokens invalidated in one step; cost jumped from `0.35` to `12.64` credits (`36.1x`).

At higher context watermarks upon idle reload (analyzed in Section 4), single-step losses reached `745,984` cached tokens (`768,512 → 22,528`, `0.76 → 24.58` credits, `32.3x`).

### Pattern B1: Sub-10-Second Monotonic Growth, Instant Collapse to `512` and Rebound
Even with zero history removed, single-step cache collapses occur within seconds. Most recently on `2026-12-17 00:53:07 (UTC+8)` (`DeepSeek-V4.1-Flash`):

| Timestamp (UTC+8) | `Δt` | `input_tokens` | `cache_read_input_tokens` | Hit Rate | Note |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `00:52:57` (`L2433`) | `9.9s` | `487,925` | `487,168` | `99.84%` | Warm steady state |
| `00:53:07` (`L2436`) | `9.6s` | `488,837` (`+912`) | `512` | `0.10%` | Net -486,656 tokens lost |
| `00:53:11` (`L2439`) | `4.5s` | `489,373` (`+536`) | `488,960` | `99.92%` | Immediate full rebound |

In an earlier `DeepSeek-V4.1-Flash-1214` run (`2026-12-15 23:38:05 UTC+8`), the same B1 pattern wiped `670,208` cached tokens in a single step (`670,720 → 512`, `41.7x`, `25.83` credits); another session recorded a `45.2x` single-step multiplier and simultaneous B1 events across two independent concurrent sessions within 11 seconds (shortest `Δt = 4.64s`).

![Figure 1: Sub-minute hot-state real telemetry (44.6s A2 vs 9.6s B1)](./charts/fig03_hotstate_a2_44s_and_b1_9s_en.png)

---

## 2. Prefix-Cache Asymmetry & Four-Window Telemetry Breakdown

Modern LLM APIs with prefix caching (e.g., RadixAttention / automatic KV-cache reuse) exhibit steep price asymmetry between uncached input tokens and cached read tokens, commonly 30:1 to 50:1 (higher during peak multipliers). At `500K` context with `99.8%` prefix reuse, a single step costs fractions of a credit (`~0.35–0.76`); if that prefix misses cache, recomputing the full prefill multiplies single-step billing by 32x–45x in measured sessions.

**Key takeaway across 6 weeks of logs**: After upgrading to `v5.12.1`, A2 events jumped **39.9x** (or **37.8x** under a strict `<5 min` filter); across `16,157` calls in the 14-day dual-client window, A2 and B1 invalidated **`228M` cached tokens**, accounting for **`46.5%–55.1%`** of estimated credit spend (strict `<5 min` lower bound: **`42.7%`**).

To avoid conflating measurement periods, the table below separates all four distinct statistical windows from my local `.jsonl` audit. Normal summary compactions (`input_ratio < 0.70`) are excluded across all windows; for backend-only B events, natural TTL expirations are excluded strictly at `<5 min`, and for client-side A2 events both full and strict `<5 min` counts are reported side by side:

| Window | Exact Range (UTC+8) | Days | Client / Model Scope | Measured Events, Lost Cache & Accounting Identity |
| :--- | :--- | :--- | :--- | :--- |
| Pre-upgrade baseline | `11-07 18:26 ~ 11-27 16:07` *(11-03~11-07 had 0 events; conservative 20d from first event)* | `20d` (`19.90d`) | WorkBuddy `v5.11.x` | A2: `24` (`1.2/day`; strict `<5m`: `17` / `0.85/day`), avg `~222K` (sum `5.32M`) |
| Post-`v5.12.1` 8-day surge | `11-27 16:08 ~ 12-05 22:59` | `8d` (`8.29d`) | WorkBuddy `v5.12.1–v5.12.3` | A2: `383` (`47.9/day`, **39.9x**; strict `<5m`: `257` / `32.1/day`, **37.8x**), avg `~322K` (sum `123.3M`), in-window peak `611,584` (`12-05 22:59`) |
| 14-day dual-client window | `11-28 00:00 ~ 12-11 15:08` | `14d` | WorkBuddy `v5.12.1–5.13.1` + CLI `v2.190.0–2.191.0` (incl. `367` Pro) | `16,157` DeepSeek calls; `623` A2 (`212.1M`) + `60` B1 (`15.9M`) = `227,978,112` (`~228M` tokens); abnormal share `46.5%–55.1%` of `19,010.3` est. credits (strict `<5m` lower bound: `42.7%`) |
| Subsequent record peaks | `12-15 18:56 ~ 12-16 06:09` | — | CLI `v2.191.1` + `DeepSeek-V4.1-Flash-1214` | Single-step all-time peaks: `745,984` (A2, `12-16 05:27`) and `670,208` (B1, `12-15 23:38`) |

Switching to an independent account and explicitly locking the CLI window (`CODEBUDDY_CONTEXT_WINDOW=900000`, `CODEBUDDY_AUTO_COMPACT_WINDOW=900000`) still reproduced the issue at 100% reliability, with zero `[Compact]` or `[ContextTruncation]` log lines emitted.

---

## 3. Root Cause of A2: Line-Count Head-Slicing & Compaction Starvation

Why did explicit `900,000`-token window limits fail, and why were zero compaction logs written?

Because the truncation does not happen in the context-compaction subsystem. It happens inside the JSONL session deserializer when reloading a session from disk.

Inspecting the publicly published npm package `@tencent-ai/codebuddy-code@2.191.3` (`dist/codebuddy-headless.js`) reveals a default line-count limit controlled by `CODEBUDDY_SESSION_MAX_ITEMS` (defaulting to `1000`). Notably, this `1000`-item reverse-read stop behavior is also described in Tencent Cloud's own public WorkBuddy Enterprise / CodeBuddy environment-variable documentation (`session/load` stops reading JSONL history in reverse once the `1000`-item threshold is reached at a `user` message; zero, negative, or non-numeric values fall back to `1000`), though the documentation treats it purely as a history replay bound and makes no mention of its prefix KV-cache invalidation or compaction-starvation side effects. Below is an equivalent conceptual pseudocode summary based on the public package for local debugging and interoperability analysis (readers can verify directly against the npm tarball using the dynamic script in the appendix or `scripts/verify_npm_package.sh`):

```javascript
// Conceptual pseudocode summary based on @tencent-ai/codebuddy-code@2.191.3
// (Minified default-cap identifier varies across builds: CLI 2.191.3 = AP=1e3, CLI 2.191.1 = Ak=1e3)
const DEFAULT_SESSION_MAX_ITEMS = 1000;

function resolveSessionMaxItems(envValue = process.env.CODEBUDDY_SESSION_MAX_ITEMS) {
  const n = Number(envValue);
  return Number.isInteger(n) && n > 0 ? n : DEFAULT_SESSION_MAX_ITEMS;
}

// During SessionStore.deserializeSessionFromPath() -> readLinesFromEnd():
// Reads JSONL backwards from EOF and stops early once item count reaches the cap:
if (
  (pendingToolIds.size === 0 && items.length >= maxItems && rec.type === "message" && rec.role === "user") ||
  (pendingToolIds.size === 0 && items.length > maxItems + 100)
) {
  truncated = true;
  return false; // Stop reading older turns from disk (on-disk JSONL remains intact)
}
```

This single design decision explains every symptom:

1. Exact `v5.12.1` inflection (`39.9x` full / `37.8x` strict `<5m`): Scanning all `516` local historical session files shows the very first `session-meta.contextWindow` persistence record appeared at `2026-11-27 16:09:38 (UTC+8)`, exactly `1m 44s` after `v5.12.1` was installed (`16:07:54`).
2. Why even a `44.6s` hot-state turn triggers disk reload: In CLI `--resume` or per-turn headless invocations, each wake-up deserializes the session from disk; on Desktop `v5.12.1+`, more aggressive idle-session reclamation similarly routes short suspend/resume boundaries back through `deserializeSessionFromPath()`. Once a file exceeds 1,000 lines, any such reload slices off the earliest `user` turn and its tool-call round-trips (`reasoning` + `function_call` + `function_call_result`, each occupying one JSONL line) while preserving the system/tool definitions at the front. Every subsequent token shifts left, breaking exact prefix hashes from link #1 onward.
3. Compaction Starvation: In tool-dense sessions, 1,000 JSONL items cap effective loaded context around `350K–550K` tokens. Meanwhile, emergency auto-compaction on a `900K–1M` window sits at `810K–920K` (and pre-message compaction does not fire early under default large-window settings). Healthy one-shot compaction is structurally starved: instead of compacting cleanly once from `830K → 47K`, the session enters a sawtooth loop of `grow to ~450K → reload & slice head → full prefill miss → repeat`.

---

## 4. Same-Machine Post-Hoc Observational Pair (`n = 1`): `L915` vs. `L2051`

While the `44.6s` A2 event in Section 1 provides the strict sub-minute causal proof ruling out TTL expiry, two live production sessions running on the same host, same model (`DeepSeek-V4.1-Flash`), same `900K` window config, and the same night (`2026-12-16 UTC+8`) provide a clear post-hoc observational contrast (`n = 1`, illustrative of the mechanism):

| Metric | Session A (`< 1,000` lines) | Session B (`> 1,000` lines) |
| :--- | :--- | :--- |
| JSONL line at trigger | `L915` (`< 1,000`) | Triggered at `L2051` (`> 1,000`; `2,324` lines at snapshot) |
| Timestamp (UTC+8) | `2026-12-16 00:51:22 → 00:52:22` | `2026-12-16 05:27:47` (`Δt = 18.2 min`) |
| Context trajectory | Climbed past `828K` to `829,989` | Dropped `70,654` tokens with 0 compact logs (`768,855 → 698,201`) |
| System behavior | Healthy auto-compaction (`→ 47,374`, `~99%` reuse afterward) | Compaction starved; A2 head-slice (`cache_read: 768,512 → 22,528`, `-745,984`) |
| Single-step credit cost | `0.44` credits | `24.58` credits (55.9x vs. Session A; 32.3x vs. own prior turn `0.76`) |

Why is Session B (`Δt = 18.2 min`) not simply normal TTL expiration? Two physical facts rule that out directly:
1. Natural TTL expiry never removes input tokens. Without any compaction event, `input_tokens` should have grown monotonically rather than shrinking by `70,654` tokens (`768,855 → 698,201`).
2. `cache_read` hit `22,528` tokens rather than `0`. That proves the server-side cache was still alive after 18.2 minutes; prefix matching broke precisely at the `22.5K` system-header boundary left intact after 1,000-line head-slicing removed the oldest turn.

![Figure 2: Same-machine observational pair (L915 vs L2051)](./charts/fig04_controlled_915_vs_2324_en.png)

---

## 5. Backend B1 Pattern & Disclosure Timeline

For Pattern B1 (`9.6s` drop to `512` followed by `4.5s` rebound to `99.92%`), the observed signature is consistent with stateless load balancing across isolated KV-cache pools (routing requests independently between upstream model endpoints and self-hosted inference pools without sticky session affinity) and/or intermittent cache eviction on self-hosted pools.

Communication timeline (from my own support ticket and email records; no raw messages or screenshots are published without authorization):
- Initial email report on December 6, 2026, followed by a formal support ticket on December 8, 2026. Support engineering reviewed server logs and responded that both front-end truncation and cross-deployment routing occurred on the product side rather than from user input changes.
- On the afternoon of December 16, 2026, product engineering responded via email that A2 stemmed from heightened idle-session reclamation introduced between `v5.11.3` and `v5.12.1` (noting an expected fix date of December 16), and that for B1 a primary optimization for earlier overnight routing issues had been deployed on December 10 while remaining sporadic drops were attributed to longer intervals or occasional self-hosted pool cache invalidation, acknowledging extra credit consumption. However, a live session still recorded the `9.6s` monotonic-input B1 drop (`487,168 → 512`) and `4.5s` rebound at `2026-12-17 00:53:07 (UTC+8)`.
- As of December 17, 2026 (`08:30 UTC+8`): the latest public npm release of `@tencent-ai/codebuddy-code` remains `2.191.3` (published `2026-12-15`), my local desktop updater log for `v5.13.1` (`12-17 00:07`) still returned `HTTP 204` (no update), the public changelog still stops at `5.13.1 (2026-12-10)`, and no public workaround advisory has been posted.
- Pre-publication note (`2026-12-17 14:35 UTC+8`): the WorkBuddy desktop updater began rolling out `v5.13.2` this afternoon; as of publication, `@tencent-ai/codebuddy-code` on npm remains at `2.191.3` (unchanged default cap), and whether `v5.13.2` fully eliminates prefix head-slicing and hot-state B1 misses in long sessions remains to be verified.

---

## 6. Practical Takeaways

### Immediate Workarounds for Affected Users
1. Track JSONL line count, not just token count: In tool-heavy tasks, manually run `/compact` or start a fresh session around `200K–250K` tokens (or before local session files approach ~800 lines) to stay clear of the 1,000-line reload cliff.
2. Raise `CODEBUDDY_SESSION_MAX_ITEMS` (shell env or `settings.json`): For `@tencent-ai/codebuddy-code`, raising the reload item cap before starting a long session avoids default 1,000-line head-slicing (monitor local memory usage accordingly). Per Tencent Cloud's public environment-variable documentation, it can also be set persistently under the `env` field in `settings.json` (actual precedence on Desktop builds depends on whether the launcher explicitly sets child-process env vars):
   ```bash
   # macOS / Linux
   export CODEBUDDY_SESSION_MAX_ITEMS=10000
   ```
   ```powershell
   # Windows PowerShell
   $env:CODEBUDDY_SESSION_MAX_ITEMS = "10000"
   ```
   ```json
   // settings.json (per public environment-variable documentation)
   {
     "env": {
       "CODEBUDDY_SESSION_MAX_ITEMS": "10000"
     }
   }
   ```
3. Avoid cold restarts or resumes at `400K+` context until a patch ships.

### Architectural Lessons for Coding-Agent & LLM Gateway Builders
1. Never head-slice LLM conversation histories by fixed item/line count. Context pruning must be driven by token budgets and prefix-preserving summary compaction, never silently inside a persistence deserializer.
2. Enforce sticky routing by `sessionId` or prefix hash at the inference gateway. Per-request routing across heterogeneous (upstream + self-hosted) pools breaks prefix caches and multiplies both user spend and backend GPU prefill load.
3. Surface live cache-hit telemetry and miss alerts in the client UI. A sudden drop from `>90%` to `<5%` cache hit within 5 minutes without explicit compaction should be visible to users.
4. Log every context mutation. Any loader-level truncation altering the prompt prefix sent upstream should emit explicit diagnostic events.

---

## Quick Diagnostic Reference (FAQ)

**Why do WorkBuddy or CodeBuddy CLI credits burn unexpectedly fast in long sessions?**
Two coupled mechanisms repeatedly break prompt KV-cache reuse without UI warnings: (1) once a local `.jsonl` session exceeds 1,000 items, any reload/resume drops the earliest turn(s) while keeping the system header (`CODEBUDDY_SESSION_MAX_ITEMS = 1000`), invalidating 90%–99.8% of downstream cached tokens and starving token-based auto-compaction (`810K–920K`); (2) backend cache collapses (`B1`) periodically drop hot-state `<10s` monotonic turns to `512` cached tokens before rebounding on the next turn. Because uncached input costs 30x–50x more than cached reads, each miss multiplies single-step credit spend by 32x–45x.

**Is the 1,000-line truncation in WorkBuddy / CodeBuddy documented?**
Yes. Tencent Cloud's public WorkBuddy Enterprise / CodeBuddy environment-variable documentation explicitly describes `CODEBUDDY_SESSION_MAX_ITEMS` (default `1000`), stating that `session/load` stops reading JSONL history in reverse once the threshold is hit at a `user` message, and that larger values can be configured via environment variables or `settings.json`. However, the documentation does not warn that front-end slicing invalidates LLM prefix caches or prevents high-threshold token compaction from triggering.

**How can I verify whether my own WorkBuddy / CodeBuddy sessions were affected?**
Run the read-only Python checker (`scripts/check_local_jsonl.py` or Appendix §2) against `~/.workbuddy/projects` and `~/.codebuddy/projects`. It scans local `.jsonl` usage records strictly under `<5 min` intervals (ruling out natural TTL expiry) and reports counts of A2 (minor input dip + cache cliff) and B1 (monotonic input + cache cliff) plus total invalidated cached tokens.

**What is the fastest workaround to reduce credit burn today?**
Manually run `/compact` or open a new session around `200K–250K` tokens (before the session `.jsonl` nears ~800 lines), and for CLI workflows set `CODEBUDDY_SESSION_MAX_ITEMS=10000` in your shell or `settings.json` `env` block.

---

## Methodology & Disclosure

I have no employment or commercial relationship with the vendor discussed above. All telemetry in this write-up comes exclusively from my own paid developer sessions (local `.jsonl` usage logs). All client-behavior observations come solely from inspecting the publicly distributed npm package `@tencent-ai/codebuddy-code@2.191.3` and Tencent Cloud's public WorkBuddy Enterprise / CodeBuddy environment-variable documentation for local debugging and interoperability analysis. No synthetic load generation, stress testing, or unauthorized probing was performed against any production service, and no private support emails or screenshots are reproduced.

---

## Appendix: Independent Verification

### 1. Dynamic 10-Second Verification on Public npm Package (Bash / zsh / Git Bash)
Because minified identifier names drift across patch builds (`CLI 2.191.3`: `AP=1e3`; `CLI 2.191.1`: `Ak=1e3` while `AP="{}"`), this snippet dynamically extracts the default-cap variable from `resolveSessionMaxItems` and locates its definition (~950 bytes above it in `2.191.3`):

```bash
npm pack @tencent-ai/codebuddy-code@2.191.3
tar -xzf tencent-ai-codebuddy-code-2.191.3.tgz
node -e '
  const fs = require("fs");
  const s = fs.readFileSync("package/dist/codebuddy-headless.js", "utf8");
  const m = s.match(/function\s+resolveSessionMaxItems\([^)]*process\.env\.CODEBUDDY_SESSION_MAX_ITEMS\s*,\s*\w+\s*=\s*([A-Za-z0-9_$]+)\)/);
  const capVar = m[1], i = m.index;
  const up = s.slice(Math.max(0, i - 4000), i);
  const defs = [...up.matchAll(new RegExp("\\b" + capVar.replace(/\$/g, "\\$") + "\\s*=\\s*[^,;}\\n]+", "g"))];
  const j = s.indexOf("readLinesFromEnd");
  console.log("[1] default cap:", capVar, "->", defs.at(-1)?.[0]);
  console.log("[2] env resolver:", s.slice(i, i + 220));
  console.log("[3] stop condition:", s.slice(Math.max(0, j - 220), j + 80));
'
```
*(Windows PowerShell 5.1 strips nested quotes in `node -e '...'`; use Git Bash or save as a `.js` file. `CODEBUDDY_CONTEXT_WINDOW` and `CODEBUDDY_AUTO_COMPACT_WINDOW` can be verified similarly via `grep`.)*

### 2. Read-Only Self-Check on Your Own Local `.jsonl` Sessions
*(Designed for single-model continuous sessions; filter by `model` if you manually switched models mid-session. Standalone copy also in `scripts/check_local_jsonl.py`.)*

```python
import datetime, glob, json, os

def parse_ts(v):
    if isinstance(v, (int, float)): return v / 1000.0 if v > 1e12 else float(v)
    if isinstance(v, str):
        try:
            dt = datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
            if dt.tzinfo is None: dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except Exception: return None
    return None

roots = [os.path.expanduser("~/.workbuddy/projects"), os.path.expanduser("~/.codebuddy/projects")]
scanned_usage_rows, a2, b1, lost = 0, 0, 0, 0
for r in roots:
    for fp in glob.glob(os.path.join(r, "**", "*.jsonl"), recursive=True):
        prev = None
        with open(fp, encoding="utf-8", errors="ignore") as f:
            for ln in f:
                try: o = json.loads(ln)
                except Exception: continue
                if not isinstance(o, dict): continue
                msg = o.get("message") if isinstance(o.get("message"), dict) else o
                u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
                if not u: continue
                inp = u.get("input_tokens") or u.get("prompt_tokens") or 0
                if inp <= 0: continue
                scanned_usage_rows += 1
                cr = u.get("cache_read_input_tokens") or u.get("cache_read") or u.get("cached_tokens") or 0
                t = parse_ts(o.get("timestamp") or o.get("ts"))
                if prev and prev[1] >= 50000 and (prev[1] - cr) >= 50000 and (cr / inp) < 0.35:
                    dt = (t - prev[2]) if (t is not None and prev[2] is not None) else -1
                    ratio = inp / max(1, prev[0])
                    if ratio >= 1.0 and 0 <= dt < 300: b1 += 1; lost += (prev[1] - cr)
                    elif 0.70 <= ratio < 1.0 and 0 <= dt < 300: a2 += 1; lost += (prev[1] - cr)
                prev = (inp, cr, t)
print(f"Scanned usage rows={scanned_usage_rows:,} | Hot-state (<5m): A2={a2}, B1={b1}, lost_cache={lost:,} tokens")
```
