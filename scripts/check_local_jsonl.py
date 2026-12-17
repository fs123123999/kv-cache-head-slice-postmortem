#!/usr/bin/env python3
"""Read-only self-check for hot-state (<5m) prefix-cache collapses (A2 / B1)
in local WorkBuddy / CodeBuddy JSONL session logs.

Classification thresholds:
  - B1 (monotonic input cache drop): input_ratio >= 1.0, 0 <= dt < 300s
  - A2 (head-slice minor dip):       0.70 <= input_ratio < 1.0, 0 <= dt < 300s
    (Note: the broad 0.70-1.0 band excludes normal summary compactions <0.70;
     primary case studies in README.md exhibit 6%-9% front trims, i.e. 0.91-0.94.)

Usage:
  python3 check_local_jsonl.py
  python3 check_local_jsonl.py /path/to/sessions --model deepseek
"""
import argparse
import datetime
import glob
import json
import math
import os
import re
import sys

ISO_FRAC_RE = re.compile(r"(\.\d+)")


def parse_ts(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v / 1000.0 if v > 1e12 else float(v)
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        if s.endswith("Z") or s.endswith("z"):
            s = s[:-1] + "+00:00"
        # Normalize fractional seconds to <=6 digits for Python 3.8-3.10 compatibility
        def _norm_frac(m):
            digits = m.group(1)[1:]
            return "." + digits[:6].ljust(6, "0")
        s = ISO_FRAC_RE.sub(_norm_frac, s, count=1)
        try:
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except Exception:
            return None
    return None


def first_num(d, keys):
    if not isinstance(d, dict):
        return None
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            return int(v)
    return None


def extract_usage(o):
    msg = o.get("message") if isinstance(o.get("message"), dict) else o
    pd = o.get("providerData") if isinstance(o.get("providerData"), dict) else {}
    u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
    if u is None and isinstance(pd.get("rawUsage"), dict):
        u = pd["rawUsage"]
    if not isinstance(u, dict):
        return None, None, None
    inp = first_num(u, ("input_tokens", "prompt_tokens"))
    if inp is None or inp <= 0:
        return None, None, None
    cr = first_num(
        u,
        ("cache_read_input_tokens", "prompt_cache_hit_tokens", "cache_read", "cached_tokens"),
    )
    if cr is None and isinstance(u.get("prompt_tokens_details"), dict):
        cr = first_num(u["prompt_tokens_details"], ("cached_tokens",))
    model = str(pd.get("model") or msg.get("model") or o.get("model") or "")
    return inp, cr, model


def collect_files(paths):
    found = []
    existing_roots = []
    for p in paths:
        ep = os.path.expanduser(p)
        if os.path.isfile(ep):
            existing_roots.append(ep)
            found.append(ep)
        elif os.path.isdir(ep):
            existing_roots.append(ep)
            found.extend(glob.glob(os.path.join(ep, "**", "*.jsonl"), recursive=True))
    return existing_roots, sorted(set(found))


def main():
    ap = argparse.ArgumentParser(description="Read-only WorkBuddy/CodeBuddy JSONL cache-cliff checker")
    ap.add_argument(
        "paths",
        nargs="*",
        default=["~/.workbuddy/projects", "~/.codebuddy/projects"],
        help="Directories or .jsonl files to scan (default: ~/.workbuddy/projects ~/.codebuddy/projects)",
    )
    ap.add_argument(
        "--model",
        default="",
        help="Optional case-insensitive substring filter on model field (e.g. deepseek)",
    )
    args = ap.parse_args()
    model_filter = args.model.strip().lower()

    existing_roots, files = collect_files(args.paths)
    if not existing_roots:
        print(
            "INCONCLUSIVE: none of the target session directories exist "
            f"({', '.join(args.paths)}). Pass a custom path explicitly."
        )
        sys.exit(2)

    scanned_files, unreadable_files = 0, 0
    scanned_usage_rows, valid_ts_rows, cache_field_rows = 0, 0, 0
    a2, b1, lost = 0, 0, 0

    for fp in files:
        prev = None
        try:
            f = open(fp, encoding="utf-8", errors="ignore")
        except OSError:
            unreadable_files += 1
            continue
        scanned_files += 1
        with f:
            for ln in f:
                try:
                    o = json.loads(ln)
                except Exception:
                    continue
                if not isinstance(o, dict):
                    continue
                inp, cr, model = extract_usage(o)
                if inp is None:
                    continue
                if model_filter and model_filter not in model.lower():
                    continue
                scanned_usage_rows += 1
                if cr is not None:
                    cache_field_rows += 1
                cr_val = cr if cr is not None else 0
                ts_raw = o.get("timestamp")
                if ts_raw is None:
                    ts_raw = o.get("ts")
                t = parse_ts(ts_raw)
                if t is None:
                    # Do not overwrite `prev` with a missing timestamp (avoids blinding next turn)
                    continue
                valid_ts_rows += 1
                if (
                    prev
                    and prev[1] >= 50000
                    and (prev[1] - cr_val) >= 50000
                    and (cr_val / inp) < 0.35
                ):
                    dt = t - prev[2]
                    ratio = inp / max(1, prev[0])
                    if ratio >= 1.0 and 0 <= dt < 300:
                        b1 += 1
                        lost += prev[1] - cr_val
                    elif 0.70 <= ratio < 1.0 and 0 <= dt < 300:
                        a2 += 1
                        lost += prev[1] - cr_val
                prev = (inp, cr_val, t)

    if unreadable_files:
        print(f"WARN: skipped {unreadable_files} locked/unreadable file(s).", file=sys.stderr)
    if scanned_usage_rows == 0 or valid_ts_rows == 0 or cache_field_rows == 0:
        print(
            f"INCONCLUSIVE: scanned_files={scanned_files}, usage_rows={scanned_usage_rows}, "
            f"valid_ts_rows={valid_ts_rows}, cache_field_rows={cache_field_rows} "
            "(schema/timestamp/cache fields missing or no matching logs)."
        )
        sys.exit(2)

    print(
        f"Scanned files={scanned_files:,} | usage_rows={scanned_usage_rows:,} "
        f"(cache_field_rows={cache_field_rows:,}) | "
        f"Hot-state (<5m): A2={a2}, B1={b1}, lost_cache={lost:,} tokens"
    )


if __name__ == "__main__":
    main()
