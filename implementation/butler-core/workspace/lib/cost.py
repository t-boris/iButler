"""Usage and Cost Tracker — appends per-call estimates to logs/cost.jsonl.

Reads budgets from policies/cost.yaml and flags overruns.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

try:
    import yaml
except ImportError:
    sys.stderr.write("ERROR: pyyaml not installed\n")
    raise

WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"
POLICY = WORKSPACE / "policies" / "cost.yaml"
LOG = WORKSPACE / "logs" / "cost.jsonl"


@dataclass
class Estimate:
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    estimated_usd: float


# Coarse USD-per-1M-token estimates. Tune as model pricing changes.
PRICING = {
    "anthropic/claude-haiku-4-5": (0.80, 4.00),
    "anthropic/claude-sonnet-4-6": (3.00, 15.00),
    "anthropic/claude-opus-4-7":   (15.00, 75.00),
    "openai/gpt-5.5":              (1.25, 10.00),
}


def estimate(provider: str, model: str, input_tokens: int, output_tokens: int) -> Estimate:
    key = f"{provider}/{model}" if "/" not in model else model
    in_rate, out_rate = PRICING.get(key, (0.0, 0.0))
    usd = (input_tokens / 1_000_000.0) * in_rate + (output_tokens / 1_000_000.0) * out_rate
    return Estimate(provider, model, input_tokens, output_tokens, round(usd, 6))


def log(est: Estimate, *, job_kind: str = "", project_id: str = "",
        source: str = "internal") -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": dt.datetime.utcnow().isoformat() + "Z",
        "job_kind": job_kind,
        "project_id": project_id,
        "source": source,
        **asdict(est),
    }
    with open(LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")


def totals(since: Optional[dt.datetime] = None) -> dict[str, float]:
    """Return USD spent today / this week / this month."""
    now = dt.datetime.utcnow()
    boundaries = {
        "today": now.replace(hour=0, minute=0, second=0, microsecond=0),
        "week":  now - dt.timedelta(days=7),
        "month": now - dt.timedelta(days=30),
    }
    sums = {k: 0.0 for k in boundaries}
    if not LOG.exists():
        return sums
    for line in LOG.read_text().splitlines():
        try:
            e = json.loads(line)
            t = dt.datetime.fromisoformat(e["ts"].rstrip("Z"))
            for bucket, edge in boundaries.items():
                if t >= edge:
                    sums[bucket] += float(e.get("estimated_usd", 0))
        except Exception:
            continue
    return sums


def check_breach() -> list[str]:
    """Return list of breached budget names ('daily'/'weekly'/'monthly')."""
    pol = yaml.safe_load(POLICY.read_text())["budgets"]
    s = totals()
    out = []
    if s["today"] > pol.get("daily_usd", 1e9):
        out.append("daily")
    if s["week"]  > pol.get("weekly_usd", 1e9):
        out.append("weekly")
    if s["month"] > pol.get("monthly_usd", 1e9):
        out.append("monthly")
    return out


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "totals"
    if cmd == "totals":
        s = totals()
        print(f"today:   ${s['today']:.4f}")
        print(f"week:    ${s['week']:.4f}")
        print(f"month:   ${s['month']:.4f}")
        breach = check_breach()
        if breach:
            print(f"\nBUDGET BREACHED: {', '.join(breach)}", file=sys.stderr)
            sys.exit(1)
    elif cmd == "log":
        # Manual entry: cost.py log <provider> <model> <in_tokens> <out_tokens> <kind> <project>
        e = estimate(sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]))
        log(e, job_kind=sys.argv[6] if len(sys.argv) > 6 else "",
            project_id=sys.argv[7] if len(sys.argv) > 7 else "")
        print(json.dumps(asdict(e), indent=2))
    elif cmd == "estimate":
        e = estimate(sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]))
        print(json.dumps(asdict(e), indent=2))
    else:
        sys.stderr.write(f"unknown command: {cmd}\n")
        sys.exit(2)
