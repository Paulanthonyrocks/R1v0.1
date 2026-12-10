"""Safety-surrogate rate math (capability-review play 5.4, VRU tier).

Near-miss and conflict counts mean nothing without an exposure
denominator; Vision-Zero-style reporting needs conflicts per unit of
exposed vulnerable road users. These helpers are the pure math shared by
the analytics endpoint: exposure normalization, TTC -> severity mapping,
and the empty/NaN-safe rate row. Pure stdlib so it loads standalone in
tests. Pixel-space honesty: TTC/dist inputs are pixel kinematics, so the
caller attaches the calibration provenance, not this module.
"""
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence


def mean(values: Iterable[Any]) -> Optional[float]:
    """NaN/None-safe mean over numeric samples (None when no samples)."""
    nums = [float(v) for v in values
            if isinstance(v, (int, float)) and not isinstance(v, bool)
            and v == v and math.isfinite(float(v))]
    if not nums:
        return None
    return sum(nums) / len(nums)


def conflicts_per_exposure(conflicts: int, exposure: Optional[float],
                           per: int = 1000) -> Optional[float]:
    """Conflicts per `per` units of exposure (None-safe: a zero/missing
    denominator returns None, never inf or a crash)."""
    if exposure is None or conflicts is None:
        return None
    try:
        e = float(exposure)
        c = float(conflicts)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(e) or e <= 0.0:
        return None
    return round(c * float(per) / e, 3)


def ttc_severity(ttc_sec: Optional[float],
                 critical_sec: float = 0.75,
                 high_sec: float = 1.5,
                 medium_sec: float = 3.0) -> str:
    """Map a near-miss time-to-collision to a severity band. Above the
    medium band returns "low" (recorded, not escalated); a missing TTC
    returns "unknown" so the record is honest about what it knows."""
    if ttc_sec is None:
        return "unknown"
    try:
        t = float(ttc_sec)
    except (TypeError, ValueError):
        return "unknown"
    if not math.isfinite(t):
        return "unknown"
    if t < 0:
        return "unknown"          # not-closing sentinel from estimate_ttc
    if t <= float(critical_sec):
        return "critical"
    if t <= float(high_sec):
        return "high"
    if t <= float(medium_sec):
        return "medium"
    return "low"


def exposure_from_metrics(extra_rows: Sequence[Dict[str, Any]]) -> Optional[float]:
    """Mean VRU exposure over feed_metrics `extra` blocks (the 'vru'
    planning key holds {"counts": {"person": n, "bicycle": n}, ...}).
    Rows without the key are skipped; all-missing -> None."""
    samples: List[float] = []
    for row in extra_rows or []:
        if not isinstance(row, dict):
            continue
        vru = row.get("vru")
        if not isinstance(vru, dict):
            continue
        counts = vru.get("counts")
        if not isinstance(counts, dict):
            continue
        total = 0.0
        for v in counts.values():
            if isinstance(v, (int, float)) and not isinstance(v, bool) \
                    and v == v and math.isfinite(float(v)):
                total += float(v)
        samples.append(total)
    return mean(samples)


def conflict_rate_row(conflicts: int,
                      exposure_extra_rows: Sequence[Dict[str, Any]],
                      per: int = 1000) -> Dict[str, Any]:
    """One rate row for the endpoint: conflicts, exposure (mean VRUs),
    normalized rate, and the sample counts backing it (so a planner sees
    how thin the evidence is)."""
    exp = exposure_from_metrics(exposure_extra_rows)
    return {
        "conflicts": int(conflicts or 0),
        "exposure_mean_vru": round(exp, 2) if exp is not None else None,
        "exposure_samples": len([
            r for r in (exposure_extra_rows or [])
            if isinstance(r, dict) and isinstance(r.get("vru"), dict)
        ]),
        "conflicts_per_1000_exposure": conflicts_per_exposure(conflicts, exp, per),
        "per": int(per),
    }