"""Who used the Angel One API, per endpoint and per caller, from a paper trader log.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\api_usage_report.py logs\\paper_trader_2026-12-11.log

Logs from 14 Dec 2026 on contain exact counts ("Angel One API usage ..." lines,
written by the shared request budget every 15 minutes); the last one is shown.
Older logs (like 11 Dec) did not record every call, so the counts are worked out
from the lines they do have: warm-up downloads, background retries, gap fills,
options futures downloads and rate-limit answers. A retry that was refused
locally because of the rate-limit pause did NOT reach Angel One and is counted
separately.
"""

import argparse
import re
import sys
from collections import Counter
from pathlib import Path

USAGE_LINE = "Angel One API usage"


def infer_counts(lines: list[str]) -> tuple[Counter, Counter]:
    """(calls that reached Angel One, calls refused locally) per (endpoint, caller)."""
    sent: Counter = Counter()
    local: Counter = Counter()
    for line in lines:
        if "autotrade.engine.reporter: Logged in." in line:
            sent[("login", "start-up")] += 1
        elif "Warm-up done:" in line:
            match = re.search(r"in (\d+) request\(s\)", line)
            if match:
                sent[("candles", "start-up warm-up")] += int(match.group(1))
        elif "warmup_retry: Warm-up retry" in line and "failed" in line:
            target = local if "paused for another" in line else sent
            target[("candles", "warm-up retry (background)")] += 1
        elif "Warm-up recovered for" in line:
            sent[("candles", "warm-up retry (background)")] += 1
        elif "warmup_retry: Gap filled for" in line:
            sent[("candles", "gap fill (background)")] += 1
        elif "startup_wait: Options futures gap fill attempt" in line:
            target = local if "paused for another" in line else sent
            target[("candles", "options futures gap fill (3 tracks)")] += 1
        elif "index LTP fallback failed" in line:
            sent[("ltp", "options spot fallback")] += 1
    return sent, local


def report(path: Path) -> str:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    usage = [line for line in lines if USAGE_LINE in line]
    out = [f"Log: {path}"]
    if usage:
        out.append("Exact counts from the shared request budget (last line of the log):")
        counts = usage[-1].split(USAGE_LINE, 1)[1].strip()
        out.append("  " + counts.removeprefix("(since start):").strip())
        return "\n".join(out)
    sent, local = infer_counts(lines)
    rate_limited = sum(1 for line in lines if "history rate limit hit" in line)
    out.append("This log has no exact counts; worked out from its lines (a minimum):")
    out.append(f"  {'ENDPOINT':<9}{'CALLER':<40}{'REACHED ANGEL ONE':>18}{'REFUSED LOCALLY':>17}")
    keys = sorted(set(sent) | set(local), key=lambda k: -(sent[k] + local[k]))
    for key in keys:
        out.append(f"  {key[0]:<9}{key[1]:<40}{sent[key]:>18}{local[key]:>17}")
    out.append(f"  Total reaching Angel One: {sum(sent.values())}; refused locally (rate-limit pause): "
               f"{sum(local.values())}")
    out.append(f"  Answers 'Access denied because of exceeding access rate': {rate_limited}")
    out.append("  Not visible in this log: successful index-LTP fallback calls of the options tracks "
               "(they were not logged and had no limit).")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Angel One API usage from a paper trader log.")
    parser.add_argument("log", type=Path)
    args = parser.parse_args(argv)
    if not args.log.is_file():
        print(f"File not found: {args.log}")
        return 2
    print(report(args.log))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    raise SystemExit(main())
