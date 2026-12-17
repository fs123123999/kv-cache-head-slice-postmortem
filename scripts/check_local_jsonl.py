#!/usr/bin/env python3
"""Read-only self-check for hot-state (<5m) prefix-cache collapses (A2 / B1)
in local WorkBuddy / CodeBuddy JSONL session logs.

Designed for single-model continuous sessions; filter by `model` if you
manually switched models mid-session.
"""
import datetime
import glob
import json
import os


def parse_ts(v):
    if isinstance(v, (int, float)):
        return v / 1000.0 if v > 1e12 else float(v)
    if isinstance(v, str):
        try:
            dt = datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except Exception:
            return None
    return None


def main():
    roots = [
        os.path.expanduser("~/.workbuddy/projects"),
        os.path.expanduser("~/.codebuddy/projects"),
    ]
    scanned_usage_rows, a2, b1, lost = 0, 0, 0, 0
    for r in roots:
        for fp in glob.glob(os.path.join(r, "**", "*.jsonl"), recursive=True):
            prev = None
            with open(fp, encoding="utf-8", errors="ignore") as f:
                for ln in f:
                    try:
                        o = json.loads(ln)
                    except Exception:
                        continue
                    if not isinstance(o, dict):
                        continue
                    msg = o.get("message") if isinstance(o.get("message"), dict) else o
                    u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
                    if not u:
                        continue
                    inp = u.get("input_tokens") or u.get("prompt_tokens") or 0
                    if inp <= 0:
                        continue
                    scanned_usage_rows += 1
                    cr = (
                        u.get("cache_read_input_tokens")
                        or u.get("cache_read")
                        or u.get("cached_tokens")
                        or 0
                    )
                    t = parse_ts(o.get("timestamp") or o.get("ts"))
                    if (
                        prev
                        and prev[1] >= 50000
                        and (prev[1] - cr) >= 50000
                        and (cr / inp) < 0.35
                    ):
                        dt = (t - prev[2]) if (t is not None and prev[2] is not None) else -1
                        ratio = inp / max(1, prev[0])
                        if ratio >= 1.0 and 0 <= dt < 300:
                            b1 += 1
                            lost += prev[1] - cr
                        elif 0.70 <= ratio < 1.0 and 0 <= dt < 300:
                            a2 += 1
                            lost += prev[1] - cr
                    prev = (inp, cr, t)
    print(
        f"Scanned usage rows={scanned_usage_rows:,} | "
        f"Hot-state (<5m): A2={a2}, B1={b1}, lost_cache={lost:,} tokens"
    )


if __name__ == "__main__":
    main()
