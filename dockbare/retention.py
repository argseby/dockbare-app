"""Which backups to keep. Pure functions, no I/O.

Two kinds of policy:

* ``simple``: delete what is older than ``keep_seconds`` and/or beyond the newest ``keep_max``.
* ``tiered``: keep the newest ``keep_last`` plus the newest backup of each of the last N days, weeks,
  months and years that have one. A backup stays as long as at least one rule wants it.

The newest backup is always kept, whatever the policy says.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

TIERS = ("keep_last", "keep_daily", "keep_weekly", "keep_monthly", "keep_yearly")
FIELDS = ("keep_seconds", "keep_max") + TIERS
TIERED_DEFAULTS = {"keep_last": 3, "keep_daily": 7, "keep_weekly": 4, "keep_monthly": 6, "keep_yearly": 0}


def normalize(cfg: dict | None) -> dict:
    cfg = cfg or {}
    out: dict[str, Any] = {"mode": "tiered" if cfg.get("mode") == "tiered" else "simple"}
    for k in FIELDS:
        out[k] = min(10 ** 9, max(0, int(cfg.get(k) or 0)))
    if out["mode"] == "tiered" and not any(out[k] for k in TIERS):
        raise ValueError("Tiered retention needs at least one rule greater than 0.")
    return out


def is_active(policy: dict) -> bool:
    """False when the policy keeps everything."""
    if policy["mode"] == "tiered":
        return any(policy.get(k) for k in TIERS)
    return bool(policy.get("keep_seconds") or policy.get("keep_max"))


def _zone(tz) -> Any:
    if isinstance(tz, str):
        try:
            return ZoneInfo(tz)
        except Exception:  # noqa: BLE001
            return ZoneInfo("UTC")
    return tz or ZoneInfo("UTC")


def _bucket(rule: str, ts: float, zone) -> tuple:
    d = datetime.fromtimestamp(ts, tz=zone)
    if rule == "keep_daily":
        return (d.year, d.month, d.day)
    if rule == "keep_weekly":
        return tuple(d.isocalendar()[:2])
    if rule == "keep_monthly":
        return (d.year, d.month)
    return (d.year,)


def select(stamps: list[float], policy: dict, *, now: float | None = None, tz=None, min_keep: int = 1) -> set[int]:
    """Indexes into ``stamps`` (creation times, any order) that may be deleted."""
    if not is_active(policy):
        return set()
    now = now if now is not None else time.time()
    order = sorted(range(len(stamps)), key=lambda i: stamps[i], reverse=True)
    keep = set(order[:max(1, min_keep)])
    if policy["mode"] == "tiered":
        zone = _zone(tz)
        keep |= set(order[:policy.get("keep_last") or 0])
        for rule in TIERS[1:]:
            want = policy.get(rule) or 0
            seen: set[tuple] = set()
            for i in order:
                if len(seen) >= want:
                    break
                b = _bucket(rule, stamps[i], zone)
                if b not in seen:
                    seen.add(b)
                    keep.add(i)
    else:
        secs, most = policy.get("keep_seconds") or 0, policy.get("keep_max") or 0
        for pos, i in enumerate(order):
            if not ((secs and now - stamps[i] > secs) or (most and pos >= most)):
                keep.add(i)
    return set(order) - keep


def expected_count(policy: dict, runs_per_day: float, days: float) -> float:
    """Roughly how many backups exist after ``days`` of running a schedule with this policy."""
    runs = runs_per_day * days
    if policy["mode"] == "tiered":
        n = (policy["keep_last"] + min(policy["keep_daily"], days) + min(policy["keep_weekly"], days / 7)
             + min(policy["keep_monthly"], days / 30) + min(policy["keep_yearly"], days / 365))
        return max(1.0, min(runs, n))
    keep = runs
    if policy["keep_max"]:
        keep = min(keep, policy["keep_max"])
    if policy["keep_seconds"]:
        keep = min(keep, policy["keep_seconds"] / 86400 * runs_per_day + 1)
    return max(1.0, keep)


def describe(policy: dict) -> str:
    if policy["mode"] == "tiered":
        names = {"keep_last": "last", "keep_daily": "daily", "keep_weekly": "weekly", "keep_monthly": "monthly", "keep_yearly": "yearly"}
        return ", ".join(f"{policy[k]} {names[k]}" for k in TIERS if policy.get(k))
    parts = []
    if policy.get("keep_seconds"):
        parts.append(f"{policy['keep_seconds'] / 86400:g} days")
    if policy.get("keep_max"):
        parts.append(f"max {policy['keep_max']}")
    return ", ".join(parts) or "keep all"
