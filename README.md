English | [简体中文](./README.zh-CN.md)

# WorkBuddy / CodeBuddy CLI: How a 1,000-Item JSONL Loader Busts 99.8%-Hit LLM KV-Cache Prefixes

> **TL;DR**: In **WorkBuddy Desktop (`v5.12.1–v5.13.1`)** and **CodeBuddy CLI (`@tencent-ai/codebuddy-code` `v2.190.0–v2.191.3`)** calling DeepSeek long-context endpoints, reloading a session over `1,000` JSONL lines slices off the oldest turn(s) (`CODEBUDDY_SESSION_MAX_ITEMS=1000`), invalidating 90%–99.8% of downstream prompt KV-cache prefixes and structurally starving `810K–920K` auto-compaction. Combined with sub-10s backend cache collapses (`512`-token floor), single-step credit spend spikes **32x–45x** without any UI alert. **Fastest fix**: `/compact` before `200K–250K` tokens (~800 lines) and raise `CODEBUDDY_SESSION_MAX_ITEMS=10000` via shell env or `settings.json`.

**Contents**: [Summary](#summary) · [1. Sub-Minute Proofs](#1-two-distinct-failure-signatures-with-sub-minute-hot-state-proofs) · [2. Four-Window Telemetry](#2-prefix-cache-asymmetry--four-window-telemetry-breakdown) · [3. Root Cause](#3-root-cause-of-a2-line-count-head-slicing--compaction-starvation) · [4. Observational Pair](#4-same-machine-post-hoc-observational-pair-n--1-l915-vs-l2051) · [5. Backend B1 & Timeline](#5-backend-b1-pattern--disclosure-timeline) · [6. Workarounds & Takeaways](#6-practical-takeaways) · [Fact Sheet](#fact-sheet) · [FAQ](#quick-diagnostic-reference-faq) · [Disclosure](#methodology--disclosure) · [Appendix](#appendix-independent-verification) · [Citation](#citation)

---

## Summary

In long-context coding agents backed by prefix-cached LLMs, a subtle mismatch between disk-persistence loading and token-based compaction can silently invalidate 99%+ of the KV-cache and multiply per-turn spend by **32x–45x** under this platform's credit-billing schedule (measured single-step range: `32.3x–45.2x`; theoretical ceiling ~`50x` from the observed `~30:1–50:1` uncached/cached credit weighting; the `55.9x` figure in [Section 4](#4-same-machine-post-hoc-observational-pair-n--1-l915-vs-l2051) is a cross-session comparison against healthy Session A).

While running long-horizon engineering tasks over ~6 weeks on a 1M-context coding agent stack (WorkBuddy Desktop `v5.12.1–v5.13.1` and [`@tencent-ai/codebuddy-code`](https://www.npmjs.com/package/@tencent-ai/codebuddy-code) CLI `v2.190.0–v2.191.3`, calling DeepSeek long-context endpoints reported in local usage telemetry as `DeepSeek-V4.1-Flash` / `DeepSeek-V4.1-Flash-1214`), I observed these exact single-step credit spikes despite continuous conversation within the same session, unchanged system prompts, and short inter-turn intervals.

Auditing local `.jsonl` session transcripts and inspecting the publicly published CLI package narrowed the behavior to two coupled architectural defects:

1. Client-side head-slicing on disk reload (`DEFAULT_SESSION_MAX_ITEMS = 1000`): On session reload or resume, the persistence loader reads backward from the end of the `.jsonl` file and stops after ~1,000 entries at the earliest `user` message boundary, dropping the oldest turn(s) while retaining the system header. Because LLM prefix caching requires exact prefix matching from token 0, trimming 6%–9% from the front invalidates 90%–99%+ of the remaining KV-cache. Worse, in tool-heavy agent loops, capping history at 1,000 JSONL lines keeps effective token counts around `350K–550K`, structurally starving token-based auto-compaction (`810K–920K`) so it never triggers.
2. Backend cache collapses on monotonic input: Even when zero bytes of history are dropped and input grows monotonically, adjacent requests separated by under 10 seconds periodically drop from `99.8%` cache hit to `512` cached tokens (`0.1%`), then snap right back to `99.9%` on the next turn. This pattern is consistent with stateless per-request routing across isolated KV-cache pools (upstream vs. self-hosted) and/or intermittent cache eviction on self-hosted pools.

Because neither the desktop UI nor CLI displays live cache-hit ratios or miss alerts, both failure modes are objectively invisible to end users during normal use.

---

## 1. Two Distinct Failure Signatures (With Sub-Minute Hot-State Proofs)

Inspecting consecutive `usage` records in local session transcripts separates the anomalies into two clean signatures (line numbers such as `L2433` refer to line offsets in my local `.jsonl` files; model identifiers such as `DeepSeek-V4.1-Flash` and `DeepSeek-V4.1-Flash-1214` reflect the exact strings emitted in the client's local usage telemetry):

### Pattern A2: Sub-Minute Minor Input Dip (6%), Catastrophic Cache Collapse
To rule out 5-minute TTL expiration, consider this strictly sub-minute event (`2026-12-14 04:59:20 UTC+8`, `DeepSeek-V4.1-Flash`, `CodeBuddy CLI v2.191.1`):

- Turn N (`04:58:35`): `input_tokens = 402,360`, `cache_read = 401,920` (`99.89%` hit), cost `0.35` credits.
- Turn N+1 (`04:59:20`, `Δt = 44.6s`): `input_tokens = 378,146` (`94.0%` retained), `cache_read = 26,880` (`7.11%` hit).
- Impact: `375,040` cached tokens invalidated in one step; cost jumped from `0.35` to `12.64` credits (`36.1x`).

At higher context watermarks upon idle reload (analyzed in [Section 4](#4-same-machine-post-hoc-observational-pair-n--1-l915-vs-l2051)), single-step losses reached `745,984` cached tokens (`768,512 → 22,528`, `0.76 → 24.58` credits, `32.3x`).

### Pattern B1: Sub-10-Second Monotonic Growth, Instant Collapse to `512` and Rebound
Even with zero history removed, single-step cache collapses occur within seconds. Most recently on `2026-12-17 00:53:07 (UTC+8)` (`DeepSeek-V4.1-Flash`):

| Timestamp (UTC+8) | `Δt` | `input_tokens` | `cache_read_input_tokens` | Hit Rate | Note |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `00:52:57` (`L2433`) | `9.9s` | `487,925` | `487,168` | `99.84%` | Warm steady state |
| `00:53:07` (`L2436`) | `9.6s` | `488,837` (`+912`) | `512` | `0.10%` | Net -486,656 tokens lost |
| `00:53:11` (`L2439`) | `4.5s` | `489,373` (`+536`) | `488,960` | `99.92%` | Immediate full rebound |

In an earlier `DeepSeek-V4.1-Flash-1214` run (`2026-12-15 23:38:05 UTC+8`), the same B1 pattern wiped `670,208` cached tokens in a single step (`670,720 → 512`, `41.7x`, `25.83` credits); another session recorded a `45.2x` single-step multiplier and simultaneous B1 events across two independent concurrent sessions within 11 seconds (shortest `Δt = 4.64s`).

![WorkBuddy and CodeBuddy CLI hot-state telemetry ruling out 5-minute TTL expiry: Pattern A2 drops cache_read from 401,920 to 26,880 in 44.6s (36.1x credit jump), and Pattern B1 drops cache_read from 487,168 to 512 in 9.6s before rebounding to 488,960 in 4.5s](./charts/fig01_hotstate_a2_44s_and_b1_9s_en.png)

---

## 2. Prefix-Cache Asymmetry & Four-Window Telemetry Breakdown

Modern LLM APIs with prefix caching (e.g., RadixAttention / automatic KV-cache reuse) already price uncached input tokens `4x–10x` higher than cached reads on direct endpoints; under this platform's long-context credit-billing schedule, the effective uncached-to-cached credit asymmetry is even steeper—roughly `30:1` to `50:1` (higher during peak multipliers). At `500K` context with `99.8%` prefix reuse, a single step costs fractions of a credit (`~0.35–0.76`); if that prefix misses cache, recomputing the full prefill multiplies single-step billing by `32x–45x` in measured sessions.

**Key takeaway across 6 weeks of logs**: After upgrading to `v5.12.1`, A2 events jumped **39.9x** (or **37.8x** under a strict `<5 min` filter); across `16,157` calls in the 14-day dual-client window, A2 and B1 invalidated **`228M` cached tokens**, accounting for **`46.5%–55.1%`** of estimated credit spend (strict `<5 min` lower bound: **`42.7%`**).

To avoid conflating measurement periods, the table below separates all four distinct statistical windows from my local `.jsonl` audit. Normal summary compactions (`input_ratio < 0.70`) are excluded across all windows; for backend-only B events, natural TTL expirations are excluded strictly at `<5 min`, and for client-side A2 events both full and strict `<5 min` counts are reported side by side:

| Window | Exact Range (UTC+8) | Days | Client / Model Scope | Measured Events, Lost Cache & Accounting Identity |
| :--- | :--- | :--- | :--- | :--- |
| Pre-upgrade baseline | `11-07 18:26 ~ 11-27 16:07` *(11-03~11-07 had 0 events; conservative 20d from first event)* | `20d` (`19.90d`) | WorkBuddy `v5.11.x` | A2: `24` (`1.2/day`; strict `<5m`: `17` / `0.85/day`), avg `~222K` (sum `5.32M`) |
| Post-`v5.12.1` 8-day surge | `11-27 16:08 ~ 12-05 22:59` | `8d` (`8.29d`) | WorkBuddy `v5.12.1–v5.12.3` | A2: `383` (`47.9/day`, **39.9x**; strict `<5m`: `257` / `32.1/day`, **37.8x**), avg `~322K` (sum `123.3M`), in-window peak `611,584` (`12-05 22:59`) |
| 14-day dual-client window | `11-28 00:00 ~ 12-11 15:08` | `14d` | WorkBuddy `v5.12.1–5.13.1` + CLI `v2.190.0–2.191.0` (incl. `367` `deepseek-v4-pro` calls) | `16,157` DeepSeek calls; `623` A2 (`212.1M`) + `60` B1 (`15.9M`) = `227,978,112` (`~228M` tokens); abnormal share `46.5%–55.1%` of `19,010.3` est. credits (strict `<5m` lower bound: `42.7%`) |
| Subsequent record peaks | `12-15 18:56 ~ 12-16 06:09` | — | CLI `v2.191.1` + `DeepSeek-V4.1-Flash-1214` | Single-step all-time peaks: `745,984` (A2, `12-16 05:27`) and `670,208` (B1, `12-15 23:38`) |

*Accounting notes*:
- *Daily rates and surge multipliers use nominal window lengths (`20d` / `8d`); using exact elapsed durations (`19.90d` / `8.29d`) yields `46.2/day` (`38.3x`) overall and `31.0/day` (`36.3x`) for strict `<5m`.*
- *14-day spend share = abnormal-turn estimated credits / `19,010.3` total estimated credits across `16,157` calls (`8,838.3 / 19,010.3 = 46.5%` baseline-adjusted lower bound; `10,469.8 / 19,010.3 = 55.1%` direct upper bound; strict `<5m` lower bound = `8,117.9 / 19,010.3 = 42.7%`, using the DeepSeek long-context tier pricing snapshot).*

Switching to an independent second paid account and explicitly locking the CLI window (`CODEBUDDY_CONTEXT_WINDOW=900000`, `CODEBUDDY_AUTO_COMPACT_WINDOW=900000`) still reproduced the issue at 100% reliability, with zero `[Compact]` or `[ContextTruncation]` log lines emitted.

---

## 3. Root Cause of A2: Line-Count Head-Slicing & Compaction Starvation

Why did explicit `900,000`-token window limits fail, and why were zero compaction logs written?

Because the truncation does not happen in the context-compaction subsystem. It happens inside the JSONL session deserializer when reloading a session from disk.

Inspecting the publicly published npm package [`@tencent-ai/codebuddy-code@2.191.3`](https://www.npmjs.com/package/@tencent-ai/codebuddy-code) (`dist/codebuddy-headless.js`) reveals a default line-count limit controlled by `CODEBUDDY_SESSION_MAX_ITEMS` (defaulting to `1000`). Notably, this `1000`-item reverse-read stop behavior is also described in Tencent Cloud's own public WorkBuddy Enterprise / CodeBuddy environment-variable documentation (`session/load` stops reading JSONL history in reverse once the `1000`-item threshold is reached at a `user` message; zero, negative, or non-numeric values fall back to `1000`), though the documentation treats it purely as a history replay bound and makes no mention of its prefix KV-cache invalidation or compaction-starvation side effects. Below is an equivalent conceptual pseudocode summary based on the public package for local debugging and interoperability analysis (readers can verify directly against the npm tarball using the dynamic script in [Appendix §1](#1-dynamic-10-second-verification-on-public-npm-package-bash--zsh--git-bash) or [scripts/verify_npm_package.sh](./scripts/verify_npm_package.sh)):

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

While the `44.6s` A2 event in [Section 1](#1-two-distinct-failure-signatures-with-sub-minute-hot-state-proofs) provides the strict sub-minute causal proof ruling out TTL expiry, two live production sessions running on the same host, same model (`DeepSeek-V4.1-Flash`), same `900K` window config, and the same night (`2026-12-16 UTC+8`) provide a clear post-hoc observational contrast (`n = 1`, illustrative of the mechanism):

| Metric | Session A (`< 1,000` lines) | Session B (`> 1,000` lines) |
| :--- | :--- | :--- |
| JSONL line at trigger | `L915` (`< 1,000`) | Triggered at `L2051` (`> 1,000`; `2,324` lines at snapshot) |
| Timestamp (UTC+8) | `2026-12-16 00:51:22` (crossed `828K`) → `00:52:22` (compacted at `L923`) | `2026-12-16 05:27:47` (`Δt = 18.2 min`) |
| Context trajectory | Climbed past `828K` to `829,989` | Dropped `70,654` tokens with 0 compact logs (`768,855 → 698,201`) |
| System behavior | Healthy auto-compaction (`→ 47,374`, `~99%` reuse afterward) | Compaction starved; A2 head-slice (`cache_read: 768,512 → 22,528`, `-745,984`) |
| Single-step credit cost | `0.44` credits | `24.58` credits (`55.9x` vs. Session A; `32.3x` vs. own prior turn `0.76`) |

Why is Session B (`Δt = 18.2 min`) not simply normal TTL expiration? Two physical facts rule that out directly:
1. Natural TTL expiry never removes input tokens. Without any compaction event, `input_tokens` should have grown monotonically rather than shrinking by `70,654` tokens (`768,855 → 698,201`).
2. `cache_read` hit `22,528` tokens rather than `0`. That proves the server-side cache was still alive after 18.2 minutes; prefix matching broke precisely at the `22.5K` system-header boundary left intact after 1,000-line head-slicing removed the oldest turn.

![Same-machine observational pair on CodeBuddy CLI with 900K context window: Session A under 1,000 lines (L915) triggers healthy auto-compaction at 829,989 tokens for 0.44 credits, while Session B over 1,000 lines (L2051) suffers head-slicing and drops cache_read from 768,512 to 22,528 for 24.58 credits (55.9x vs Session A)](./charts/fig02_observational_pair_l915_vs_l2051_en.png)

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

## Fact Sheet

| Field | Verified Value |
| :--- | :--- |
| Affected products | WorkBuddy Desktop (`v5.12.1–v5.13.1`), CodeBuddy CLI ([`@tencent-ai/codebuddy-code`](https://www.npmjs.com/package/@tencent-ai/codebuddy-code) `v2.190.0–v2.191.3`) |
| Root-cause env variable | `CODEBUDDY_SESSION_MAX_ITEMS` (default `1000`, documented in Tencent Cloud WorkBuddy Enterprise / CodeBuddy env-var docs) |
| Client failure mechanism (A2) | `SessionStore.deserializeSessionFromPath()` → `readLinesFromEnd()` head-slices oldest turn(s) on reload, busting 90%–99.8% KV-cache & starving `810K–920K` compaction |
| Backend failure mechanism (B1) | Sub-10s monotonic-input cache collapses to `512` cached tokens, followed by immediate next-turn rebound to `99.9%` |
| Single-step credit multiplier | `32.3x–45.2x` vs. own prior warm turn (`55.9x` cross-session vs. healthy compaction in §4) |
| Post-`v5.12.1` surge | `39.9x` full (`1.2 → 47.9/day`, nominal `20d/8d`) / `37.8x` strict `<5m` (`0.85 → 32.1/day`; exact elapsed: `38.3x` / `36.3x`) |
| 14-day dual-client impact | `16,157` calls · `623` A2 + `60` B1 · `227,978,112` (~`228M`) cached tokens lost · `46.5%–55.1%` of `19,010.3` est. credits (`<5m` floor `42.7%`) |
| Record single-step losses | A2: `745,984` tokens (`768,512 → 22,528`, `24.58` cr) · B1: `670,208` tokens (`670,720 → 512`, `25.83` cr) |
| Self-check scripts | [scripts/verify_npm_package.sh](./scripts/verify_npm_package.sh) · [scripts/check_local_jsonl.py](./scripts/check_local_jsonl.py) |
| Immediate user mitigation | `/compact` before `200K–250K` tokens (~800 JSONL lines) + `CODEBUDDY_SESSION_MAX_ITEMS=10000` |

---

## Quick Diagnostic Reference (FAQ)

**1. Why do WorkBuddy or CodeBuddy CLI credits burn unexpectedly fast in long sessions?**
Two coupled mechanisms repeatedly break prompt KV-cache reuse without UI warnings: (1) once a local `.jsonl` session exceeds 1,000 items, any reload/resume drops the earliest turn(s) while keeping the system header (`CODEBUDDY_SESSION_MAX_ITEMS = 1000`), invalidating 90%–99.8% of downstream cached tokens and starving token-based auto-compaction (`810K–920K`); (2) backend cache collapses (`B1`) periodically drop hot-state `<10s` monotonic turns to `512` cached tokens before rebounding on the next turn. Under this platform's credit-billing schedule (`~30:1–50:1` uncached vs. cached weighting, vs. `4:1–10:1` on typical direct LLM APIs), each miss multiplies single-step credit spend by `32x–45x`.

**2. Is the 1,000-line truncation in WorkBuddy / CodeBuddy documented?**
Yes. Tencent Cloud's public WorkBuddy Enterprise / CodeBuddy environment-variable documentation explicitly describes `CODEBUDDY_SESSION_MAX_ITEMS` (default `1000`), stating that `session/load` stops reading JSONL history in reverse once the threshold is hit at a `user` message, and that larger values can be configured via environment variables or `settings.json`. However, the documentation does not warn that front-end slicing invalidates LLM prefix caches or prevents high-threshold token compaction from triggering.

**3. Why does `cache_read_input_tokens` drop to `512` during B1 events (whereas A2 retains ~22.5K–26.9K)?**
In A2, the request remains on the same warm cache pool, so the entire session-specific system header (workspace instructions + tool schemas, `~22.5K–26.9K` tokens) still hits cache up to the sliced first user turn. In B1, dropping from `487,168` (`99.84%`) down to `512` (`8 × 64`-token blocks, `0.10%`) is consistent with landing on a cold pool that shares only a minimal global static preamble before session-specific instructions—effectively a ~99.9% cache miss forcing near-full prefill recomputation.

**4. Why didn't setting `CODEBUDDY_CONTEXT_WINDOW=900000` and `CODEBUDDY_AUTO_COMPACT_WINDOW=900000` stop the issue?**
Because A2 head-slicing occurs inside `SessionStore` disk deserialization (`readLinesFromEnd`), completely independent of token-window or compaction settings. Worse, in tool-dense sessions, capping deserialization at `1,000` JSONL items traps loaded tokens around `350K–550K`, structurally starving the `810K–920K` auto-compaction trigger so it never fires.

**5. What are `DeepSeek-V4.1-Flash` and `DeepSeek-V4.1-Flash-1214` in the logs?**
Those are the exact model identifiers recorded inside the client's local `.jsonl` `usage` telemetry on WorkBuddy / CodeBuddy endpoints during the Dec 2026 observation window, quoted verbatim for audit traceability.

**6. Which versions are affected, and does `v5.13.2` fix it?**
Confirmed in telemetry across WorkBuddy Desktop `v5.12.1–v5.13.1` and `@tencent-ai/codebuddy-code` CLI `v2.190.0–v2.191.3`. Desktop `v5.13.2` began rolling out on `2026-12-17` afternoon; as of publication (`14:35 UTC+8`), npm `@tencent-ai/codebuddy-code` remains at `2.191.3` and long-session verification on `v5.13.2` is pending.

**7. How can I verify whether my own WorkBuddy / CodeBuddy sessions were affected?**
Run the read-only Python checker ([scripts/check_local_jsonl.py](./scripts/check_local_jsonl.py) or [Appendix §2](#2-read-only-self-check-on-your-own-local-jsonl-sessions)) against `~/.workbuddy/projects` and `~/.codebuddy/projects`. It scans local `.jsonl` usage records strictly under `<5 min` intervals (ruling out natural TTL expiry), exits `INCONCLUSIVE` rather than silently reporting zero if logs or fields are missing, and outputs A2/B1 counts plus total invalidated cached tokens.

**8. What is the fastest workaround to reduce credit burn today?**
Manually run `/compact` or open a new session around `200K–250K` tokens (before the session `.jsonl` nears ~800 lines), and for CLI workflows set `CODEBUDDY_SESSION_MAX_ITEMS=10000` in your shell or `settings.json` `env` block.

---

## Methodology & Disclosure

I have no employment or commercial relationship with the vendor discussed above. All telemetry in this write-up comes exclusively from my own paid developer sessions (local `.jsonl` usage logs). All client-behavior observations come solely from inspecting the publicly distributed npm package [`@tencent-ai/codebuddy-code@2.191.3`](https://www.npmjs.com/package/@tencent-ai/codebuddy-code) and Tencent Cloud's public WorkBuddy Enterprise / CodeBuddy environment-variable documentation for local debugging and interoperability analysis. No synthetic load generation, stress testing, or unauthorized probing was performed against any production service, and no private support emails or screenshots are reproduced.

---

## Appendix: Independent Verification

### 1. Dynamic 10-Second Verification on Public npm Package (Bash / zsh / Git Bash)
*Requirements: `bash` / `zsh` / Git Bash / WSL, `npm`, `tar`, and `Node.js >= 16.6` (standalone copy in [scripts/verify_npm_package.sh](./scripts/verify_npm_package.sh)).*

Because minified identifier names drift across patch builds (`CLI 2.191.3`: `AP=1e3`; `CLI 2.191.1`: `Ak=1e3` while `AP="{}"`), this fail-closed snippet uses a temporary directory, captures the exact tarball name from `npm pack`, dynamically extracts the default-cap variable (including `$`-prefixed minified identifiers via lookbehind), and prints `readLinesFromEnd`:

```bash
TMP="$(mktemp -d)" && trap 'rm -rf "$TMP"' EXIT
TGZ="$(cd "$TMP" && npm pack @tencent-ai/codebuddy-code@2.191.3 | tail -n 1)"
tar -xzf "$TMP/$TGZ" -C "$TMP"
node -e '
  const fs = require("fs");
  const s = fs.readFileSync(process.argv[1] + "/package/dist/codebuddy-headless.js", "utf8");
  const m = s.match(/function\s+resolveSessionMaxItems\([^)]*process\.env\.CODEBUDDY_SESSION_MAX_ITEMS\s*,\s*[A-Za-z0-9_$]+\s*=\s*([A-Za-z0-9_$]+)\)/);
  if (!m) { console.error("resolveSessionMaxItems not found"); process.exit(1); }
  const capVar = m[1], i = m.index;
  const up = s.slice(Math.max(0, i - 4000), i);
  const esc = capVar.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const defs = [...up.matchAll(new RegExp("(?<![A-Za-z0-9_$])" + esc + "\\s*=(?![=>])\\s*[^,;}\\n]+", "g"))];
  const j = s.indexOf("readLinesFromEnd");
  if (!defs.length || j < 0) { console.error("cap def or readLinesFromEnd missing"); process.exit(1); }
  console.log("[1] default cap:", capVar, "->", defs.at(-1)[0]);
  console.log("[2] env resolver:", s.slice(i, i + 220));
  console.log("[3] stop condition:", s.slice(Math.max(0, j - 220), j + 80));
' "$TMP"
```
*(Windows PowerShell 5.1 strips nested quotes in `node -e '...'`; use Git Bash / WSL or run `bash scripts/verify_npm_package.sh` from [scripts/verify_npm_package.sh](./scripts/verify_npm_package.sh). `CODEBUDDY_CONTEXT_WINDOW` and `CODEBUDDY_AUTO_COMPACT_WINDOW` can be verified similarly via `grep`.)*

### 2. Read-Only Self-Check on Your Own Local `.jsonl` Sessions
*(Standalone CLI version with `--model` filter, custom path support, and `OSError` lock safety is in [scripts/check_local_jsonl.py](./scripts/check_local_jsonl.py) — run via `python3 scripts/check_local_jsonl.py`.)*

```python
import datetime, glob, json, math, os, re, sys

def parse_ts(v):
    if isinstance(v, bool): return None
    if isinstance(v, (int, float)): return v / 1000.0 if v > 1e12 else float(v)
    if isinstance(v, str):
        s = v.strip()
        if s.endswith(("Z", "z")): s = s[:-1] + "+00:00"
        s = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), s, count=1)
        try:
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is None: dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except Exception: return None
    return None

def first_num(d, keys):
    if not isinstance(d, dict): return None
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v): return int(v)
    return None

roots = [os.path.expanduser(p) for p in ("~/.workbuddy/projects", "~/.codebuddy/projects")]
if not any(os.path.isdir(r) for r in roots):
    sys.exit("INCONCLUSIVE: no ~/.workbuddy/projects or ~/.codebuddy/projects directory found.")

scanned_usage, valid_ts, cache_rows, a2, b1, lost = 0, 0, 0, 0, 0, 0
for r in roots:
    for fp in glob.glob(os.path.join(r, "**", "*.jsonl"), recursive=True):
        prev = None
        try: f = open(fp, encoding="utf-8", errors="ignore")
        except OSError: continue
        with f:
            for ln in f:
                try: o = json.loads(ln)
                except Exception: continue
                if not isinstance(o, dict): continue
                msg = o.get("message") if isinstance(o.get("message"), dict) else o
                pd = o.get("providerData") if isinstance(o.get("providerData"), dict) else {}
                u = msg.get("usage") if isinstance(msg.get("usage"), dict) else (pd.get("rawUsage") if isinstance(pd.get("rawUsage"), dict) else None)
                inp = first_num(u, ("input_tokens", "prompt_tokens"))
                if inp is None or inp <= 0: continue
                scanned_usage += 1
                cr = first_num(u, ("cache_read_input_tokens", "prompt_cache_hit_tokens", "cache_read", "cached_tokens"))
                if cr is None and isinstance(u.get("prompt_tokens_details"), dict):
                    cr = first_num(u["prompt_tokens_details"], ("cached_tokens",))
                if cr is not None: cache_rows += 1
                cr_val = cr if cr is not None else 0
                ts_raw = o.get("timestamp")
                t = parse_ts(ts_raw if ts_raw is not None else o.get("ts"))
                if t is None: continue  # never overwrite prev with missing timestamp
                valid_ts += 1
                if prev and prev[1] >= 50000 and (prev[1] - cr_val) >= 50000 and (cr_val / inp) < 0.35:
                    dt, ratio = t - prev[2], inp / max(1, prev[0])
                    if ratio >= 1.0 and 0 <= dt < 300: b1 += 1; lost += (prev[1] - cr_val)
                    # 0.70–1.0 band excludes normal summary compactions (<0.70); primary A2 cases sit near 0.91–0.94
                    elif 0.70 <= ratio < 1.0 and 0 <= dt < 300: a2 += 1; lost += (prev[1] - cr_val)
                prev = (inp, cr_val, t)
if scanned_usage == 0 or valid_ts == 0 or cache_rows == 0:
    sys.exit(f"INCONCLUSIVE: usage={scanned_usage}, valid_ts={valid_ts}, cache_rows={cache_rows}")
print(f"Scanned usage rows={scanned_usage:,} | Hot-state (<5m): A2={a2}, B1={b1}, lost_cache={lost:,} tokens")
```

---

## Citation

Machine-readable citation metadata is available in [CITATION.cff](./CITATION.cff) (or via GitHub's **Cite this repository** button):

```bibtex
@techreport{fs123123999_2026_kvcache_postmortem,
  author = {fs123123999},
  title  = {WorkBuddy / CodeBuddy CLI: How a 1,000-Item JSONL Loader Busts 99.8\%-Hit LLM KV-Cache Prefixes},
  year   = {2026},
  month  = dec,
  url    = {https://github.com/fs123123999/kv-cache-head-slice-postmortem}
}
```
